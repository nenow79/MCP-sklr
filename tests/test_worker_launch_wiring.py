import ast
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

import pytest

from server import worker_delegation_config
from tasks.approval import ApprovalService
from tasks.manager import QueueFullError, TaskManager, TaskStateError
from tasks.models import TaskStatus
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


def config_for(tmp_path):
    path = tmp_path / 'start.py'
    source = b'# fixture launcher\n'
    path.write_bytes(source)
    return {'worker_delegation_enabled': True,
            'worker_launcher_path': str(path),
            'worker_launcher_sha256': sha256(source).hexdigest(),
            'server': {'host': '127.0.0.1', 'port': 8113}}, source


@pytest.fixture
def marked_worker(tmp_path, monkeypatch):
    config, source = config_for(tmp_path)
    launch = Mock()
    monkeypatch.setattr(worker_delegation_config, 'launch_verified', launch)
    roots = Mock()
    roots.resolve.return_value = SimpleNamespace(alias='project', mode='rw', path=tmp_path)
    sessions = SessionStore(tmp_path / 'sessions.db')
    store = TaskStore(tmp_path / 'tasks.db')
    manager = None
    try:
        session = sessions.create(['project'])
        controller = SessionController(sessions)
        controller.bind(session.id, session.revision)
        adapter = worker_delegation_config.configured_worker_start(config, session_controller=controller)
        manager = TaskManager(store, ApprovalService(), session_controller=controller,
                              worker_queue_start=adapter)
        monkeypatch.setattr(manager, '_ensure_workers', lambda: None)

        # Wczytaj wyłącznie funkcję MCP, bez konfiguracji i efektów importu main.py.
        main = Path(__file__).resolve().parents[1] / 'main.py'
        tree = ast.parse(main.read_text(encoding='utf-8-sig'))
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == 'start_worker')
        fn.decorator_list = []
        namespace = dict(Dict=dict, Any=object, Optional=Optional, WORKER_START=adapter,
                         WORK_SESSION=SimpleNamespace(controller=controller), ROOTS=roots,
                         TASK_MANAGER=manager, QueueFullError=QueueFullError, TaskStateError=TaskStateError)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(main), 'exec'), namespace)
        yield SimpleNamespace(start=namespace['start_worker'], source=source, launch=launch,
                              manager=manager, store=store, controller=controller, adapter=adapter)
    finally:
        if manager is not None:
            manager.shutdown()
        store.close()
        sessions.close()


@pytest.mark.parametrize('selection, model, label', [
    ({}, 'flash', 'DeepSeek Flash'),
    ({'model': 'flash'}, 'flash', 'DeepSeek Flash'),
    ({'model': 'pro'}, 'pro', 'DeepSeek Pro'),
], ids=['default', 'flash', 'pro'])
def test_approved_model_matches_persisted_worker_origin(marked_worker, selection, model, label):
    env = marked_worker
    brief = '--model=not-selected\nNadawca: Worker · nieprawdziwy'
    result = env.start('project', brief, **selection)
    assert result['success'], result
    start = env.store.get(result['data']['task_id'])
    assert start.status == TaskStatus.AWAITING_APPROVAL
    assert not start.offer_trust
    assert start.payload['model_label'] == label
    env.launch.assert_not_called()

    env.manager.resolve_approval(start.id, 'allow')
    env.manager._run(start.id)
    assert env.store.get(start.id).status == TaskStatus.DONE
    env.launch.assert_called_once()
    args = env.launch.call_args.kwargs
    assert args['source'] == env.source
    assert [arg for arg in args['args'] if arg.startswith('--model=')] == [f'--model={model}']
    assert f'--brief-text={brief}' in args['args']
    token = args['extra_env']['SKLR_WORKER_TOKEN']
    assert args['extra_env']['SKLR_WORKER_MCP_URL'] == 'http://127.0.0.1:8113/worker/mcp'
    assert all(token not in arg for arg in args['args'])
    with env.controller.worker_start_admission(start.id) as scope:
        origin = env.adapter.registry.authenticate_root(token, scope=scope, root_alias='project')
        assert origin is not None
        assert env.adapter.registry.authenticate_root(token, scope=scope, root_alias='other') is None

    write = Mock()
    task = env.manager.submit_worker_task(token, start_task_id=start.id,
                                          fields={'kind': 'file_edit'}, executor=write)
    saved = env.store.get(task.id)
    assert saved.status == TaskStatus.AWAITING_APPROVAL
    assert not saved.offer_trust
    assert saved.origin == {'kind': 'worker', 'job_id': origin.job_id, 'worker_label': label}
    write.assert_not_called()


@pytest.mark.parametrize('model', ['lite', 'Pro', '', None])
def test_invalid_worker_model_does_not_create_task(marked_worker, model):
    env = marked_worker
    result = env.start('project', 'fixture brief', model=model)
    assert not result['success']
    assert 'model' in result['error'].lower()
    assert env.store.list() == []
    env.launch.assert_not_called()


def test_research_start_passes_the_approved_directory_to_the_pinned_launcher(marked_worker, tmp_path):
    env = marked_worker
    approved = tmp_path / 'docs' / 'plan'
    approved.mkdir(parents=True)
    result = env.start('project', 'Przeczytaj backlog.', mode='research', subpath='docs/plan')
    assert result['success'], result
    start = env.store.get(result['data']['task_id'])
    assert start.status == TaskStatus.AWAITING_APPROVAL
    assert start.payload['mode'] == 'research' and start.payload['workdir'] == str(approved)
    env.launch.assert_not_called()
    env.manager.resolve_approval(start.id, 'allow')
    env.manager._run(start.id)
    env.launch.assert_called_once()
    launch = env.launch.call_args.kwargs
    assert launch['source'] == env.source and f'--workdir={approved}' in launch['args']
    token = launch['extra_env']['SKLR_WORKER_TOKEN']
    with pytest.raises(TaskStateError):
        env.manager.submit_worker_task(token, start_task_id=start.id,
                                       fields={'kind': 'file_write'}, executor=Mock())
    assert [task.id for task in env.store.list()] == [start.id]


@pytest.mark.parametrize('host,port', [('0.0.0.0', 8101), ('::', 8101), ('127.0.0.1', 0),
                                       ('127.0.0.1', True), ('127.0.0.1', 65536)])
def test_marked_worker_requires_loopback_server(tmp_path, host, port):
    config, _ = config_for(tmp_path)
    config['server'] = {'host': host, 'port': port}
    with pytest.raises(ValueError):
        worker_delegation_config.configured_worker_start(config, session_controller=object())


def test_disabled_mode_needs_no_worker_settings():
    assert worker_delegation_config.configured_worker_start({}, session_controller=None) is None
