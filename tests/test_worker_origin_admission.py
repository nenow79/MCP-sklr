from server.worker_registry import WorkerRegistry


def test_origin_admission_rejects_revoked_token_before_submission():
    registry = WorkerRegistry()
    worker = registry.issue(start_task_id=1, worker_label='fixture', scope='session', ttl_seconds=30)
    accepted = []
    registry.submit_authenticated(worker.token, scope='session', submit=accepted.append)
    assert [origin.job_id for origin in accepted] == [worker.job_id]
    registry.revoke(worker.job_id)
    registry.submit_authenticated(worker.token, scope='session', submit=accepted.append)
    assert len(accepted) == 1
