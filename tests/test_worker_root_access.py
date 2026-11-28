import pytest

from server.worker_registry import WorkerRegistry


def test_worker_root_grant_requires_live_token_and_matching_root():
    clock = [0.0]
    registry = WorkerRegistry(clock=lambda: clock[0])
    issued = registry.issue(start_task_id=1, worker_label='fixture', scope='session',
                            ttl_seconds=10, root_alias='approved')
    assert registry.authenticate_root(issued.token, scope='session', root_alias='approved') is not None
    for token, scope, root in [(None, 'session', 'approved'),
                               ('invalid', 'session', 'approved'),
                               (issued.token, 'other', 'approved'),
                               (issued.token, 'session', 'other')]:
        assert registry.authenticate_root(token, scope=scope, root_alias=root) is None
    clock[0] = 10.0
    assert registry.authenticate_root(issued.token, scope='session', root_alias='approved') is None


def test_worker_root_grant_rejects_revoked_token():
    registry = WorkerRegistry()
    issued = registry.issue(start_task_id=1, worker_label='fixture', scope='session',
                            ttl_seconds=10, root_alias='approved')
    registry.revoke(issued.job_id)
    assert registry.authenticate_root(issued.token, scope='session', root_alias='approved') is None
