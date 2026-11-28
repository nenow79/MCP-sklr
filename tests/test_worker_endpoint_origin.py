import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.worker_endpoint import WorkerEndpointRouter
from server.worker_registry import WorkerRegistry
from tasks.approval import ApprovalService
from tasks.manager import TaskManager, TaskStateError
from tasks.models import TaskStatus
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


@pytest.mark.parametrize('scenario', ['valid', 'invalid', 'revoked_before_submit', 'revoked_during_submit'])
def test_worker_endpoint_persists_authenticated_origin(tmp_path, monkeypatch, scenario):
    valid = scenario in ('valid', 'revoked_during_submit')
    sessions = SessionStore(tmp_path / 'sessions.db')
    path = tmp_path / 'tasks.db'
    store = TaskStore(path)
    try:
        session = sessions.create(['project'])
        controller = SessionController(sessions)
        controller.bind(session.id, session.revision)
        registry = WorkerRegistry()
        manager = TaskManager(store, ApprovalService(), session_controller=controller,
                              worker_queue_start=SimpleNamespace(enabled=True, registry=registry))
        monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
        start = manager.submit({'kind': 'worker_start', 'sensitive': True},
                               Mock(), needs_approval=True)
        with controller.worker_start_admission(start.id) as admission:
            worker = registry.issue(start_task_id=start.id, worker_label='fixture',
                                    scope=admission, ttl_seconds=60)
        store.update(start.id, status=TaskStatus.DONE)

        executor = Mock()
        created = []
        normal = AsyncMock()
        send = AsyncMock()

        async def submit(scope, receive, send):
            if scenario == 'revoked_before_submit':
                registry.revoke(worker.job_id)
            task = manager.submit_worker_task(scope['sklr.worker_token'], start_task_id=start.id,
                                              fields={'kind': 'file_edit'}, executor=executor)
            created.append(task)
            await send({'type': 'http.response.start', 'status': 202, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

        app = WorkerEndpointRouter(normal, submit, authenticate=lambda token: token == worker.token)
        token = 'invalid' if scenario == 'invalid' else worker.token
        scope = {'type': 'http', 'method': 'POST', 'path': '/worker/mcp',
                 'client': ('127.0.0.1', 12345),
                 'headers': [(b'authorization', b'Bearer ' + token.encode('ascii'))]}
        if scenario == 'revoked_before_submit':
            with pytest.raises(TaskStateError):
                asyncio.run(app(scope, AsyncMock(), send))
        elif scenario == 'revoked_during_submit':
            entered = Event()
            release = Event()
            original_create = store.create

            def gated_create(*args, **kwargs):
                entered.set()
                assert release.wait(5), 'Test nie zwolnił zapisu'
                return original_create(*args, **kwargs)

            def revoke():
                # Sprawdź z innego wątku, czy zapis trzyma blokadę rejestru.
                acquired = registry._lock.acquire(blocking=False)
                if acquired:
                    registry._lock.release()
                release.set()
                registry.revoke(worker.job_id)
                return acquired

            monkeypatch.setattr(store, 'create', gated_create)
            with ThreadPoolExecutor(max_workers=2) as pool:
                request = pool.submit(asyncio.run, app(scope, AsyncMock(), send))
                try:
                    assert entered.wait(5), 'Żądanie nie dotarło do zapisu'
                    revoked = pool.submit(revoke)
                    request.result(timeout=5)
                    assert revoked.result(timeout=5) is False
                finally:
                    release.set()
            with pytest.raises(TaskStateError):
                manager.submit_worker_task(worker.token, start_task_id=start.id,
                                           fields={'kind': 'file_edit'}, executor=executor)
        else:
            asyncio.run(app(scope, AsyncMock(), send))

        statuses = [call.args[0]['status'] for call in send.await_args_list
                    if call.args[0]['type'] == 'http.response.start']
        assert statuses == ([202] if valid else [401] if scenario == 'invalid' else [])
        normal.assert_not_awaited()
        executor.assert_not_called()
        assert len(created) == int(valid)
        if valid:
            assert created[0].status == TaskStatus.AWAITING_APPROVAL
        conn = sqlite3.connect(path)
        try:
            assert conn.execute('SELECT id FROM tasks ORDER BY id').fetchall() == (
                [(start.id,), (created[0].id,)] if valid else [(start.id,)])
            assert conn.execute('SELECT task_id, job_id FROM task_origins').fetchall() == (
                [(created[0].id, worker.job_id)] if valid else [])
        finally:
            conn.close()
    finally:
        store.close()
        sessions.close()


def test_mounted_worker_app_lifespan_and_authentication_routing():
    from contextlib import asynccontextmanager
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    from server.worker_endpoint import mount_worker_endpoint

    events = []

    @asynccontextmanager
    async def lifespan(app):
        events.append('worker startup')
        try:
            yield
        finally:
            events.append('worker shutdown')

    async def worker(request):
        assert request.scope['sklr.worker_token'] == 'fixture'
        return PlainTextResponse('worker')

    async def normal(request):
        return PlainTextResponse('normal')

    worker_app = Starlette(routes=[Route('/worker/mcp', worker)], lifespan=lifespan)
    normal_app = Starlette(routes=[Route('/mcp', normal)])
    app = mount_worker_endpoint(normal_app, worker_app, authenticate=lambda token: token == 'fixture')

    async def request(path, token=None):
        frames = []

        async def send(frame):
            frames.append(frame)

        scope = {'type': 'http', 'method': 'GET', 'path': path, 'root_path': '',
                 'headers': [] if token is None else [(b'authorization', b'Bearer ' + token.encode())]}
        await app(scope, AsyncMock(), send)
        return frames[0]['status'], frames[-1]['body']

    async def scenario():
        receive = AsyncMock(side_effect=[{'type': 'lifespan.startup'}, {'type': 'lifespan.shutdown'}])

        async def send(frame):
            if frame['type'] == 'lifespan.startup.failed':
                raise AssertionError(frame['message'])
            if frame['type'] == 'lifespan.startup.complete':
                assert events == ['worker startup']
                assert await request('/mcp') == (200, b'normal')
                assert await request('/worker/mcp') == (401, b'')
                assert await request('/worker/mcp', 'invalid') == (401, b'')
                assert await request('/worker/mcp', 'fixture') == (200, b'worker')

        await app({'type': 'lifespan', 'app': normal_app}, receive, send)

    asyncio.run(scenario())
    assert events == ['worker startup', 'worker shutdown']
