"""Kontrakt wewnętrznego dispatchu startu workera; bez procesów i sieci."""
from threading import Event
from unittest.mock import Mock

import pytest

from tasks.models import TaskStatus
from test_tasks_sessions import env  # noqa: F401 — współdzielona fixture kolejki i sesji


def submit_start(env, launch, *, verify=None):
    # Wewnętrzna ścieżka kolejki, nie nowe narzędzie MCP. Callback jest
    # granicą efektu: dopiero tutaj adapter może wydać poświadczenie.
    return env.manager.submit_worker_start({}, launch, verify=verify or (lambda: None))


def test_worker_start_dispatches_once_after_explicit_allow(env):
    launch = Mock(return_value={"exit_code": 0})
    verify = Mock(return_value=None)
    task = submit_start(env, launch, verify=verify)
    assert task.status == TaskStatus.AWAITING_APPROVAL
    assert not task.offer_trust
    verify.assert_not_called()
    launch.assert_not_called()

    env.approval.resolve(task.id, "allow")
    finished = env.manager.wait(task.id, 5)
    assert finished.status == TaskStatus.DONE
    assert finished.decision == "allow"
    verify.assert_called_once_with()
    launch.assert_called_once()


@pytest.mark.parametrize("decision", ["deny", "timeout", "trust"])
def test_worker_start_requires_real_allow_not_normalized_trust(env, decision):
    launch = Mock(return_value={"exit_code": 0})
    task = submit_start(env, launch)

    env.approval.resolve(task.id, decision)
    finished = env.manager.wait(task.id, 5)
    assert finished.status == TaskStatus.REJECTED
    assert finished.started_at is None
    launch.assert_not_called()


def test_worker_start_rechecks_launcher_after_approval(env):
    launch = Mock(return_value={"exit_code": 0})
    verify = Mock(return_value=None)
    task = submit_start(env, launch, verify=verify)
    verify.return_value = "Niezgodna wersja launchera."

    env.approval.resolve(task.id, "allow")
    finished = env.manager.wait(task.id, 5)
    assert finished.status == TaskStatus.FAILED
    verify.assert_called_once_with()
    launch.assert_not_called()


def test_worker_start_does_not_dispatch_while_session_paused(env, monkeypatch):
    launch = Mock(return_value={"exit_code": 0})
    attempted = Event()
    begin_task = env.controller.begin_task

    def observe(task_id):
        try:
            return begin_task(task_id)
        finally:
            attempted.set()

    monkeypatch.setattr(env.controller, "begin_task", observe)
    task = submit_start(env, launch)
    env.controller.request_pause(1)
    env.approval.resolve(task.id, "allow")

    assert attempted.wait(5)
    current = env.manager.get(task.id)
    assert current.status == TaskStatus.QUEUED
    assert current.started_at is None
    launch.assert_not_called()
