from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from config_store import ConfigStore
from roots import MODE_RW, Zones
from roots_registry import RootsRegistry
from server.file_transaction import FileTransaction
from server.worker_registry import WorkerRegistry
from state import load_config
from tasks.approval import ApprovalService
from tasks.manager import TaskManager
from tasks.models import TaskStatus
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


@pytest.mark.parametrize('scenario', ['valid', 'invalid_token', 'other_root', 'disabled'])
def test_worker_create_file_waits_for_manual_approval(tmp_path, monkeypatch, scenario):
    from server.worker_mcp import attach_worker_mcp

    project, other, central = (tmp_path / name for name in ('project', 'other', 'central'))
    for folder in (project, other, central):
        folder.mkdir()
    config_path = tmp_path / 'config.json'
    config = ConfigStore(load_config(config_path), config_path)
    roots = RootsRegistry(config, zones=Zones(), central_dir=central)
    roots.add(project, MODE_RW, alias='project')
    roots.add(other, MODE_RW, alias='other')
    tx = FileTransaction(roots, config.lock)
    sessions = SessionStore(tmp_path / 'sessions.db')
    store = TaskStore(tmp_path / 'tasks.db')
    manager = None
    try:
        session = sessions.create(['project', 'other'])
        controller = SessionController(sessions)
        controller.bind(session.id, session.revision)
        registry = WorkerRegistry()
        integration = SimpleNamespace(enabled=True, registry=registry)
        manager = TaskManager(store, ApprovalService(), session_controller=controller,
                              worker_queue_start=integration)
        monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
        start = manager.submit({'kind': 'worker_start', 'sensitive': True}, Mock(),
                               needs_approval=True)
        with controller.worker_start_admission(start.id) as scope:
            issued = registry.issue(start_task_id=start.id, worker_label='DeepSeek Flash',
                                    scope=scope, ttl_seconds=60, root_alias='project')
        store.update(start.id, status=TaskStatus.DONE)

        main_mcp = FastMCP('normal-test')

        @main_mcp.tool
        def ping() -> str:
            return 'normal MCP'

        normal_app = main_mcp.http_app(path='/mcp', stateless_http=True, json_response=True)
        app = attach_worker_mcp(normal_app,
                                integration=None if scenario == 'disabled' else integration,
                                controller=controller, manager=manager, roots=roots, transaction=tx)
        if scenario == 'disabled':
            assert app is normal_app
        token = 'invalid' if scenario == 'invalid_token' else issued.token
        root = 'other' if scenario == 'other_root' else 'project'
        headers = {'Authorization': f'Bearer {token}',
                   'Accept': 'application/json, text/event-stream'}
        rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
               'params': {'name': 'create_file', 'arguments': {
                   'root': root, 'filepath': 'clock.html', 'content': '<p>Clock</p>'}}}
        with TestClient(app, base_url='http://127.0.0.1') as client:
            response = client.post('/worker/mcp', headers=headers, json=rpc)
            normal_response = client.post('/mcp', headers={'Accept': headers['Accept']}, json={
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'ping'}})
            assert normal_response.status_code == 200
            assert normal_response.json()['result']['content'][0]['text'] == 'normal MCP'

        tasks = [task for task in store.list() if task.id != start.id]
        if scenario == 'invalid_token':
            assert response.status_code == 401
        elif scenario == 'disabled':
            assert response.status_code == 404
        else:
            assert response.status_code == 200
        if scenario == 'valid':
            assert len(tasks) == 1
            task = tasks[0]
            assert task.status == TaskStatus.AWAITING_APPROVAL
            assert task.offer_trust is False
            assert task.origin == {'kind': 'worker', 'job_id': issued.job_id,
                                   'worker_label': 'DeepSeek Flash'}
        else:
            assert tasks == []
        assert not (project / 'clock.html').exists()
        assert not (other / 'clock.html').exists()
    finally:
        if manager is not None:
            manager.shutdown()
        store.close()
        sessions.close()
