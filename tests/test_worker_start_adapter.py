"""Kontrakt adaptera startowego; dane wejściowe pochodzą z serwera, nie z MCP."""
from unittest.mock import Mock

import pytest

from server.worker_registry import IssuedWorker, WorkerRegistry


@pytest.fixture
def start_worker():
    # Opóźniony import: brak adaptera w fazie RED nie blokuje zbierania
    # innych plików testowych.
    from server.worker_start_adapter import start_worker

    return start_worker


@pytest.fixture
def rig():
    calls = Mock()
    registry = Mock(spec=WorkerRegistry)
    calls.attach_mock(registry, "registry")
    launch = Mock(return_value=None)
    calls.attach_mock(launch, "launch")
    registry.issue.return_value = IssuedWorker(job_id="server-job-1", token="fixture-only")
    args = {
        "registry": registry,
        "start_task_id": 41,
        "decision": "allow",
        "approved_scope": "session-a",
        "current_scope": "session-a",
        "pinned_launcher": "verified-launcher-v1",
        "verified_launcher": "verified-launcher-v1",
        "worker_label": "DeepSeek Flash",
        "ttl_seconds": 10,
        "launch": launch,
    }
    return calls, args


def test_start_issues_once_then_passes_credential_in_private_launcher_env(start_worker, rig):
    calls, args = rig
    result = start_worker(**args)

    assert [entry[0] for entry in calls.mock_calls] == ["registry.issue", "launch"]
    calls.registry.issue.assert_called_once_with(
        start_task_id=41, worker_label="DeepSeek Flash", scope="session-a", ttl_seconds=10,
    )
    # Jedynym argumentem wywołania atrapy procesu jest nakładka na jego env.
    calls.launch.assert_called_once_with(extra_env={"SKLR_WORKER_TOKEN": "fixture-only"})
    assert result == "server-job-1"


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"decision": None}, id="no-decision"),
        pytest.param({"decision": "deny"}, id="denied"),
        pytest.param({"decision": "trust"}, id="remembered-trust-is-not-manual-allow"),
        pytest.param({"current_scope": None}, id="paused"),
        pytest.param({"current_scope": "session-b"}, id="scope-changed"),
        pytest.param({"pinned_launcher": None}, id="adapter-not-enabled"),
        pytest.param({"verified_launcher": None}, id="launcher-not-verified"),
        pytest.param({"verified_launcher": "other-version"}, id="launcher-version-changed"),
    ],
)
def test_denied_start_does_not_issue_or_launch(start_worker, rig, changes):
    calls, args = rig
    args.update(changes)

    assert start_worker(**args) is None
    assert calls.mock_calls == []


def test_launcher_exception_revokes_credential_and_hides_original_error(start_worker, rig):
    calls, args = rig
    issued = calls.registry.issue.return_value
    calls.launch.side_effect = OSError(f"Błąd z danymi procesu: {issued.token}")

    with pytest.raises(RuntimeError) as caught:
        start_worker(**args)

    assert [entry[0] for entry in calls.mock_calls] == ["registry.issue", "launch", "registry.revoke"]
    calls.registry.revoke.assert_called_once_with(issued.job_id)
    assert str(caught.value) == "Nie udało się uruchomić launchera workera."
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
