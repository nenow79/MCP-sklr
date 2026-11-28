import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server.worker_registry import WorkerRegistry
from tasks.approval import ApprovalService
from tasks.manager import TaskManager, TaskStateError
from tasks.models import TaskStatus
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


@pytest.mark.parametrize('scenario', ['active', 'paused', 'revoked', 'stale'])
def test_worker_submission_after_start_finished(tmp_path, monkeypatch, scenario):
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
        start = manager.submit({'kind': 'worker_start', 'sensitive': True, 'offer_trust': False},
                               Mock(), needs_approval=True)
        with controller.worker_start_admission(start.id) as scope:
            worker = registry.issue(start_task_id=start.id, worker_label='fixture', scope=scope, ttl_seconds=30)
        store.update(start.id, status=TaskStatus.DONE)
        if scenario == 'paused':
            controller.request_pause(session.revision)
        if scenario == 'stale':
            controller.request_pause(session.revision)
            paused = sessions.get(session.id)
            resumed = sessions.confirm_resume(session.id, paused.revision)
            assert resumed.revision > session.revision
            controller = SessionController(sessions)
            controller.bind(resumed.id, resumed.revision)
            manager = TaskManager(store, ApprovalService(), session_controller=controller,
                                  worker_queue_start=SimpleNamespace(enabled=True, registry=registry))
            monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
        if scenario == 'revoked':
            registry.revoke(worker.job_id)
        def submit():
            return manager.submit_worker_task(worker.token, start_task_id=start.id,
                                              fields={'kind': 'file_edit'}, executor=Mock())
        if scenario == 'active':
            assert submit().status == TaskStatus.AWAITING_APPROVAL
        else:
            with pytest.raises(TaskStateError):
                submit()
        conn = sqlite3.connect(path)
        try:
            assert conn.execute('SELECT COUNT(*) FROM tasks').fetchone() == (2 if scenario == 'active' else 1,)
            assert conn.execute('SELECT job_id FROM task_origins').fetchall() == ([(worker.job_id,)] if scenario == 'active' else [])
        finally:
            conn.close()
    finally:
        store.close()
        sessions.close()


@pytest.mark.parametrize('pause_first', [True, False])
def test_pause_and_worker_submission_are_ordered(tmp_path, monkeypatch, pause_first):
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
        start = manager.submit({'kind': 'worker_start', 'sensitive': True}, Mock(), needs_approval=True)
        with controller.worker_start_admission(start.id) as scope:
            worker = registry.issue(start_task_id=start.id, worker_label='fixture', scope=scope, ttl_seconds=60)
        store.update(start.id, status=TaskStatus.DONE)
        executor = Mock()
        entered, second_started, release = Event(), Event(), Event()
        if pause_first:
            target, name = sessions, 'request_pause'
        else:
            target, name = store, 'create'
        original = getattr(target, name)

        def gated(*args, **kwargs):
            entered.set()
            assert release.wait(5), 'Nie zwolniono pierwszej operacji'
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, gated)

        def pause():
            return controller.request_pause(session.revision)

        def submit():
            return manager.submit_worker_task(worker.token, start_task_id=start.id,
                                              fields={'kind': 'file_edit'}, executor=executor)

        first, second = (pause, submit) if pause_first else (submit, pause)

        def run_second():
            second_started.set()
            return second()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(first)
            try:
                assert entered.wait(5), 'Pierwsza operacja nie dotarła do bramki'
                second_result = pool.submit(run_second)
                assert second_started.wait(5)
            finally:
                release.set()
            created = first_result.result(timeout=5)
            if pause_first:
                with pytest.raises(TaskStateError):
                    second_result.result(timeout=5)
            else:
                second_result.result(timeout=5)
                assert created.status == TaskStatus.AWAITING_APPROVAL
                try:
                    manager.resolve_approval(created.id, 'allow')
                except TaskStateError:
                    pass  # Odmowa już na etapie zatwierdzania też jest poprawna.
                if manager.get(created.id).status == TaskStatus.QUEUED:
                    manager._run(created.id)
                assert manager.get(created.id).status != TaskStatus.DONE
        executor.assert_not_called()
        conn = sqlite3.connect(path)
        try:
            assert conn.execute('SELECT id FROM tasks ORDER BY id').fetchall() == (
                [(start.id,)] if pause_first else [(start.id,), (created.id,)])
            assert conn.execute('SELECT task_id, job_id FROM task_origins').fetchall() == (
                [] if pause_first else [(created.id, worker.job_id)])
        finally:
            conn.close()
    finally:
        store.close()
        sessions.close()
