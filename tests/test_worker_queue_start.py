from contextlib import nullcontext
from hashlib import sha256
from unittest.mock import Mock

import pytest

from server.worker_registry import IssuedWorker
from server.worker_start_gate import WORKER_START_KIND
from tasks.approval import ApprovalService
from tasks.manager import TaskManager
from tasks.models import TaskStatus
from tasks.session_controller import SessionBlocked, StaleSessionTask
from tasks.store import TaskStore


@pytest.mark.parametrize('scenario', ['allow', 'disabled', 'trust', 'paused', 'stale', 'hash-mismatch',
                                      'pause-after-issue', 'cancel-after-issue'])
def test_queued_worker_start_requires_live_manual_approval_and_pinned_source(tmp_path, monkeypatch, scenario):
    from server.worker_queue_start import WorkerQueueStart

    source = b'# fixture launcher\n'
    path = tmp_path / 'start.py'
    path.write_bytes(source)
    pin = sha256(source).hexdigest()
    registry = Mock()
    registry.issue.return_value = IssuedWorker(job_id='test-job', token='fixture-only')
    launch = Mock()
    settings = dict(registry=registry, launcher_path=path, pinned_sha256=pin,
                    launch=launch, ttl_seconds=10)
    if scenario != 'disabled':
        settings['enabled'] = True
    integration = WorkerQueueStart(**settings)
    sessions = Mock(_autopilot=None)
    sessions.task_submission.return_value = nullcontext(None)
    sessions.admit_dispatch.return_value = 'session-a'
    if scenario == 'paused':
        sessions.admit_dispatch.side_effect = SessionBlocked('paused')
    if scenario == 'stale':
        sessions.admit_dispatch.side_effect = StaleSessionTask('old revision')
    from contextlib import contextmanager

    @contextmanager
    def admission(task_id):
        yield sessions.admit_dispatch(task_id)
        if registry.issue.called:
            if scenario == 'pause-after-issue':
                sessions.admit_dispatch.side_effect = SessionBlocked('paused after issue')
            elif scenario == 'cancel-after-issue':
                manager._ctx[task_id].cancel_event.set()

    sessions.worker_start_admission.side_effect = admission
    manager = TaskManager(TaskStore(tmp_path / 'tasks-test.db'), ApprovalService(),
                          session_controller=sessions, worker_queue_start=integration)
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    executor = Mock(side_effect=AssertionError('no generic executor for worker start'))
    task = manager.submit({'kind': WORKER_START_KIND, 'sensitive': True, 'offer_trust': False},
                          executor, needs_approval=True)
    manager.resolve_approval(task.id, 'trust' if scenario == 'trust' else 'allow')
    if scenario == 'hash-mismatch':
        path.write_bytes(b'# changed after approval\n')
    manager._run(task.id)
    executor.assert_not_called()
    if scenario == 'allow':
        registry.issue.assert_called_once_with(start_task_id=task.id, worker_label='DeepSeek Flash',
                                             scope='session-a', ttl_seconds=10, root_alias=None)
        launch.assert_called_once_with(source=source, extra_env={'SKLR_WORKER_TOKEN': 'fixture-only'})
        assert manager.get(task.id).status == TaskStatus.DONE
        assert 'fixture-only' not in repr(manager.get(task.id).to_dict())
    elif scenario in {'pause-after-issue', 'cancel-after-issue'}:
        registry.issue.assert_called_once()
        launch.assert_not_called()
        registry.revoke.assert_called_once_with('test-job')
        assert manager.get(task.id).status in {TaskStatus.FAILED, TaskStatus.CANCELLED}
    else:
        registry.issue.assert_not_called()
        launch.assert_not_called()
        assert manager.get(task.id).status in {TaskStatus.FAILED, TaskStatus.CANCELLED}


@pytest.mark.parametrize('scenario', ['manual', 'automatic', 'auto-paused', 'auto-hash-mismatch'])
def test_worker_start_preview_matches_dispatch(tmp_path, monkeypatch, scenario):
    from types import SimpleNamespace
    from server.worker_queue_start import WorkerQueueStart
    from server.worker_start_request import prepare_worker_start_request

    path = tmp_path / 'start.py'
    source = b'# fixture'
    path.write_bytes(source)
    roots = Mock()
    roots.resolve.return_value = SimpleNamespace(alias='project', mode='rw', path=tmp_path)
    brief = 'Odczytaj README.\nNie zmieniaj plików.'
    request = prepare_worker_start_request(roots, root_alias='project', brief=brief)
    registry = Mock()
    registry.issue.return_value = IssuedWorker(job_id='test-job', token='fixture-only')
    launch = Mock()
    integration = WorkerQueueStart(registry, path, sha256(source).hexdigest(), launch,
                                   10, enabled=True)
    sessions = Mock(_autopilot=None)
    sessions.task_submission.return_value = nullcontext(None)
    sessions.worker_start_admission.side_effect = lambda _: nullcontext('session-a')
    manager = TaskManager(TaskStore(tmp_path / 'tasks-test.db'), ApprovalService(),
                          session_controller=sessions, worker_queue_start=integration)
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    manager.set_auto_approve_edits(True)
    old = manager.submit_worker_start(request, roots=roots)
    automatic = scenario != 'manual'
    if automatic:
        manager.set_auto_approve_worker_starts(True)
    task = manager.submit_worker_start(request, roots=roots)
    pending = manager.get(task.id)
    assert manager.get(old.id).status == TaskStatus.AWAITING_APPROVAL
    assert pending.payload['brief'] == brief
    assert pending.payload['workdir'] == str(tmp_path.resolve())
    if automatic:
        assert pending.status == TaskStatus.QUEUED
        assert pending.decision == 'auto_allow'
        assert pending.decided_at
        manager.set_auto_approve_worker_starts(False)
        assert manager.submit_worker_start(request, roots=roots).status == TaskStatus.AWAITING_APPROVAL
    else:
        assert pending.status == TaskStatus.AWAITING_APPROVAL
        manager.resolve_approval(task.id, 'allow')
    if scenario == 'auto-paused':
        sessions.worker_start_admission.side_effect = SessionBlocked('paused')
    elif scenario == 'auto-hash-mismatch':
        path.write_bytes(b'# changed after auto-approval\n')
    manager._run(task.id)
    if scenario in {'auto-paused', 'auto-hash-mismatch'}:
        registry.issue.assert_not_called()
        launch.assert_not_called()
        assert manager.get(task.id).status == TaskStatus.FAILED
        return
    assert manager.get(task.id).status == TaskStatus.DONE
    launch.assert_called_once()
    assert launch.call_args.kwargs['brief'] == pending.payload['brief']
    assert str(launch.call_args.kwargs['workdir']) == pending.payload['workdir']


def test_regular_queued_task_retains_generic_executor(tmp_path, monkeypatch):
    manager = TaskManager(TaskStore(tmp_path / 'tasks-test.db'), ApprovalService())
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    executor = Mock(return_value={'exit_code': 0})
    task = manager.submit({'kind': 'skill_script'}, executor, needs_approval=True)
    manager.resolve_approval(task.id, 'allow')
    manager._run(task.id)
    executor.assert_called_once()
    assert manager.get(task.id).status == TaskStatus.DONE
