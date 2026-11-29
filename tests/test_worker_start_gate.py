"""Bramka startu workera wymaga potwierdzonej decyzji serwera.

Fakty pochodzą z zaufanego kodu serwera (Task, kontekst kolejki, sesja).
TaskManager zamienia trust na allow, gdy zadanie jest sensitive lub bez
offer_trust, więc samo decision == "allow" nie wystarcza.
"""
import pytest


@pytest.fixture
def gate():
    # Opóźniony import: brak modułu w fazie RED nie blokuje zbierania testów.
    from server import worker_start_gate

    return worker_start_gate


@pytest.fixture
def facts(gate):
    return {
        "enabled": True,
        "kind": gate.WORKER_START_KIND,
        "sensitive": True,
        "offer_trust": False,
        "task_decision": "allow",
        "ctx_decision": "allow",
        "original_decision": "allow",
        "autopilot": False,
        "approved_scope": "session-a",
        "current_scope": "session-a",
        "session_blocked": False,
        "pinned_launcher": "sha256:aaa",
        "verified_launcher": "sha256:aaa",
    }


def test_manual_allow_with_all_conditions_is_permitted(gate, facts):
    assert gate.start_denial(**facts) is None


@pytest.mark.parametrize('original', ['auto_allow', 'trust', None])
def test_auto_allow_requires_matching_server_decision(gate, facts, original):
    facts.update(task_decision='auto_allow', ctx_decision='auto_allow', original_decision=original)
    assert gate.start_denial(**facts) == (None if original == 'auto_allow' else 'decision')


@pytest.mark.parametrize(
    'submitted_decision, expected_denial', [('allow', None), ('trust', 'decision')],
)
def test_gate_distinguishes_manager_decision_before_normalization(
    gate, facts, tmp_path, monkeypatch, submitted_decision, expected_denial,
):
    from tasks.approval import ApprovalService
    from tasks.manager import TaskManager
    from tasks.store import TaskStore

    store = TaskStore(tmp_path / 'test-tasks.db')
    manager = TaskManager(store, ApprovalService())
    # Ćwiczymy rejestrację i decyzję, bez wykonania ani wyścigu o kontekst.
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    task = manager.submit(
        {'kind': gate.WORKER_START_KIND, 'sensitive': True, 'offer_trust': False},
        executor=lambda _: pytest.fail('Kolejka nie ma wykonywać zadania'),
        needs_approval=True,
    )
    resolved = manager.resolve_approval(task.id, submitted_decision)
    ctx = manager._ctx[task.id]
    assert resolved.decision == store.get(task.id).decision == ctx.decision == 'allow'
    assert ctx.original_decision == submitted_decision
    facts.update(task_decision=resolved.decision, ctx_decision=ctx.decision,
                 original_decision=ctx.original_decision)
    assert gate.start_denial(**facts) == expected_denial


def test_missing_original_decision_is_denied(gate, facts):
    facts.pop('original_decision')
    assert gate.start_denial(**facts) == 'decision'


def test_option_is_off_by_default(gate):
    assert gate.DEFAULT_ENABLED is False


@pytest.mark.parametrize(
    "changes,reason",
    [
        pytest.param({"enabled": False}, "disabled", id="option-off"),
        pytest.param({"kind": "write_file"}, "kind", id="other-kind"),
        # trust skonwertowany na allow przez TaskManager.resolve_approval:
        pytest.param({"sensitive": False, "offer_trust": True}, "not-confidential",
                     id="trust-downgraded-to-allow"),
        pytest.param({"offer_trust": True}, "not-confidential", id="trust-offered"),
        pytest.param({"sensitive": False}, "not-confidential", id="not-sensitive"),
        pytest.param({"task_decision": "trust"}, "decision", id="task-trust"),
        pytest.param({"task_decision": None}, "decision", id="no-task-decision"),
        pytest.param({"ctx_decision": "trust"}, "decision", id="ctx-trust"),
        pytest.param({"ctx_decision": ""}, "decision", id="ctx-without-decision"),
        pytest.param({"autopilot": True}, "autopilot", id="autopilot-ticket"),
        pytest.param({"approved_scope": None}, "scope", id="no-approved-scope"),
        pytest.param({"current_scope": None}, "scope", id="no-current-scope"),
        pytest.param({"current_scope": "session-b"}, "scope", id="scope-changed"),
        pytest.param({"session_blocked": True}, "session", id="paused-or-blocked"),
        pytest.param({"pinned_launcher": None}, "launcher", id="launcher-not-pinned"),
        pytest.param({"verified_launcher": None}, "launcher", id="launcher-not-verified"),
        pytest.param({"verified_launcher": "sha256:bbb"}, "launcher", id="launcher-changed"),
    ],
)
def test_denial_gives_short_reason(gate, facts, changes, reason):
    facts.update(changes)
    assert gate.start_denial(**facts) == reason


def test_denial_reason_never_echoes_input_values(gate, facts):
    facts.update(verified_launcher="sha256:SECRET-ENV-VALUE", ctx_decision="trust")
    reason = gate.start_denial(**facts)
    assert reason in gate.REASONS
    assert "SECRET" not in reason and "sha256" not in reason


def test_malformed_facts_deny_instead_of_raising(gate, facts):
    facts.update(enabled="yes", sensitive=1)  # nie-bool: nie ufamy
    assert gate.start_denial(**facts) is not None
