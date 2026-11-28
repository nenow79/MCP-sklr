import sqlite3
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server.worker_registry import WorkerRegistry
from tasks.approval import ApprovalService
from tasks.manager import TaskManager, TaskStateError
from tasks.models import TaskStatus
from tasks.store import TaskStore


def test_worker_submission_records_origin_and_rejects_revoked_token(tmp_path, monkeypatch):
    path = tmp_path / 'tasks.db'
    store = TaskStore(path)
    registry = WorkerRegistry()
    sessions = Mock(_autopilot=None)
    sessions.task_submission.return_value = nullcontext(None)
    sessions.worker_start_admission.return_value = nullcontext('session-a')
    integration = SimpleNamespace(enabled=True, registry=registry)
    manager = TaskManager(store, ApprovalService(), session_controller=sessions,
                          worker_queue_start=integration)
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    issued = registry.issue(start_task_id=1, worker_label='fixture', scope='session-a', ttl_seconds=30)
    fields = {'kind': 'file_edit', 'title': 'fixture', 'offer_trust': False}
    try:
        task = manager.submit_worker_task(issued.token, start_task_id=1, fields=fields, executor=Mock())
        assert task.status == TaskStatus.AWAITING_APPROVAL
        registry.revoke(issued.job_id)
        with pytest.raises(TaskStateError):
            manager.submit_worker_task(issued.token, start_task_id=1, fields=fields, executor=Mock())
        connection = sqlite3.connect(path)
        try:
            assert connection.execute('SELECT id FROM tasks').fetchall() == [(task.id,)]
            assert connection.execute('SELECT task_id, job_id, worker_label FROM task_origins').fetchall() == [
                (task.id, issued.job_id, 'fixture')]
        finally:
            connection.close()
    finally:
        store.close()
