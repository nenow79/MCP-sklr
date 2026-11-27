"""Kontrakt izolowanego rejestru workerów; bez serwera i SQLite."""
import pytest

from server.worker_registry import WorkerRegistry


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def registry(clock):
    return WorkerRegistry(clock=clock)


def issue(registry, start_task_id=41, worker_label="DeepSeek Flash", scope="session-a"):
    # Odpowiada wywołaniu wewnętrznemu po zatwierdzonym starcie. Zgoda
    # i dostarczanie poświadczenia należą do adaptera, nie do rejestru.
    return registry.issue(start_task_id=start_task_id, worker_label=worker_label,
                          scope=scope, ttl_seconds=10)


def test_two_workers_resolve_to_different_server_origins(registry):
    first = issue(registry)
    second = issue(registry, start_task_id=42, worker_label="DeepSeek Pro")
    assert first.token != second.token
    assert first.job_id != second.job_id

    a = registry.authenticate(first.token, scope="session-a")
    b = registry.authenticate(second.token, scope="session-a")
    assert (a.job_id, a.start_task_id, a.worker_label) == (first.job_id, 41, "DeepSeek Flash")
    assert (b.job_id, b.start_task_id, b.worker_label) == (second.job_id, 42, "DeepSeek Pro")
    assert not hasattr(a, "token")
    assert first.token not in repr(first)
    assert first.token not in repr(a)


def test_missing_and_unknown_tokens_do_not_resolve(registry):
    issued = issue(registry)
    for token in (None, "", issued.job_id, issued.token + "x"):
        assert registry.authenticate(token, scope="session-a") is None
    assert registry.authenticate(issued.token, scope="session-a") is not None


def test_valid_token_does_not_resolve_outside_its_scope(registry):
    issued = issue(registry)
    assert registry.authenticate(issued.token, scope="session-b") is None
    assert registry.authenticate(issued.token, scope="session-a") is not None


def test_token_expires_at_ttl_boundary(registry, clock):
    issued = issue(registry)
    clock.now = 109.999
    assert registry.authenticate(issued.token, scope="session-a") is not None
    clock.now = 110.0
    assert registry.authenticate(issued.token, scope="session-a") is None


def test_revocation_only_invalidates_the_selected_job(registry):
    first = issue(registry)
    second = issue(registry, start_task_id=42)
    registry.revoke(first.job_id)
    registry.revoke(first.job_id)  # ponowne cofnięcie jest bezpieczne
    assert registry.authenticate(first.token, scope="session-a") is None
    assert registry.authenticate(second.token, scope="session-a").job_id == second.job_id


def test_new_registry_does_not_restore_previous_tokens(registry, clock):
    issued = issue(registry)
    after_restart = WorkerRegistry(clock=clock)
    assert after_restart.authenticate(issued.token, scope="session-a") is None
    replacement = issue(after_restart)
    assert replacement.job_id != issued.job_id
    assert after_restart.authenticate(replacement.token, scope="session-a") is not None
    assert after_restart.authenticate(issued.token, scope="session-a") is None
