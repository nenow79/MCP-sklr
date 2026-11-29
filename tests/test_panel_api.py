"""Testy panel/app.py: API panelu zatwierdzeń (TestClient, bez uruchamiania serwera)."""
import json
import threading

import pytest
from starlette.testclient import TestClient

from panel.app import create_panel_app
from panel.auth import COOKIE_NAME, PanelAuth
from tasks.approval import ApprovalService
from tasks.manager import TaskManager
from tasks.models import TaskStatus
from tasks.store import TaskStore

ORIGIN = "http://127.0.0.1:8102"


@pytest.fixture
def env(tmp_path):
    store = TaskStore(str(tmp_path / "panel.db"))
    approval = ApprovalService()
    manager = TaskManager(store, approval, max_parallel=2, max_queued=50, max_wait_s=8)
    auth = PanelAuth(port=8102)
    app = create_panel_app(manager, approval, auth, static_dir=tmp_path / "brak-static")
    client = TestClient(app, base_url=ORIGIN)
    session = auth.exchange_token(auth.token)

    class Env:
        pass

    e = Env()
    e.store, e.manager, e.approval, e.auth, e.client, e.session = (
        store, manager, approval, auth, client, session)
    e.headers = {"Origin": ORIGIN, "Cookie": f"{COOKIE_NAME}={session}"}
    e.read_headers = {"Cookie": f"{COOKIE_NAME}={session}"}

    def submit(needs_approval=True, offer_trust=False, executor=None):
        def default_executor(cancel_event):
            return {"exit_code": 0, "stdout": "ok", "stderr": "", "duration_s": 0.01}

        fields = dict(skill="demo", source="central", script="scripts/run.py", args=["a"],
                      timeout=30, offer_trust=offer_trust, script_preview="print('x')")
        return manager.submit(fields, executor or default_executor, needs_approval=needs_approval)

    e.submit = submit
    yield e
    manager.shutdown()
    store.close()


def test_panel_reads_delegate_status_without_inventing_origin(env, tmp_path):
    task = env.submit()
    jobs = tmp_path / "jobs"
    job_id = "20261127_140000_abc123"
    job = jobs / job_id
    job.mkdir(parents=True)
    (job / "job.json").write_text(json.dumps({
        "job_id": job_id, "status": "running", "phase": "approval",
        "model": "flash", "workdir": "fixture-project", "waiting_task_id": task.id,
        "brief": "not-for-panel", "reason": "not-for-panel",
    }), encoding="utf-8")
    app = create_panel_app(env.manager, env.approval, env.auth, delegation_jobs_dir=jobs)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/tasks").status_code == 401
        response = client.get("/api/tasks", headers=env.read_headers)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["delegations"] == [{
        "job_id": job_id, "title": job_id, "worker_label": "flash", "status": "running",
        "phase": "approval", "workdir": "fixture-project", "pending_task_ids": [task.id],
    }]
    assert not data["tasks"][0].get("origin")
    assert "not-for-panel" not in response.text


def test_delegation_cancel_requires_panel_session_origin_and_confirmation(env, tmp_path, monkeypatch):
    calls = []
    jobs = tmp_path / 'jobs'
    job_id = '20261127_140000_abc123'

    def stop(path, target):
        calls.append((path, target))
        return {'status': 'cancelled'}

    monkeypatch.setattr('panel.app.cancel_delegation', stop, raising=False)
    app = create_panel_app(env.manager, env.approval, env.auth, delegation_jobs_dir=jobs)
    url = f'/api/delegations/{job_id}/cancel'
    pending = env.submit()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post(url, headers={'Origin': ORIGIN}, json={'confirmed': True}).status_code == 401
        assert client.post(url, headers=env.read_headers, json={'confirmed': True}).status_code == 403
        assert client.post(url, headers=env.headers, json={'confirmed': False}).status_code == 400
        assert client.post(url, headers=env.headers, json={'confirmed': True, 'pid': 123}).status_code == 400
        assert client.post('/api/delegations/not-a-job/cancel', headers=env.headers,
                           json={'confirmed': True}).status_code == 400
        assert calls == []
        result = client.post(url, headers=env.headers, json={'confirmed': True})
    assert result.status_code == 200
    assert result.json()['data']['status'] == 'cancelled'
    assert calls == [(jobs, job_id)]
    assert env.manager.get(pending.id).status.value == 'awaiting_approval'


def test_panel_shows_persisted_worker_origin(env, tmp_path):
    path = tmp_path / "origins.db"
    store = TaskStore(path)
    try:
        worker = store.create(origin={"job_id": "worker-fixture", "worker_label": "DeepSeek Flash"},
                              kind="file_edit")
        unmarked = store.create(kind="file_edit")
    finally:
        store.close()

    reopened = TaskStore(path)
    manager = TaskManager(reopened, env.approval)
    try:
        app = create_panel_app(manager, env.approval, env.auth)
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.get("/api/tasks", headers=env.read_headers)
            details = client.get(f"/api/tasks/{worker.id}", headers=env.read_headers)
        assert response.status_code == details.status_code == 200
        tasks = {task["id"]: task for task in response.json()["data"]["tasks"]}
        expected = {"kind": "worker", "job_id": "worker-fixture", "worker_label": "DeepSeek Flash"}
        assert tasks[worker.id]["origin"] == expected
        assert details.json()["data"]["origin"] == expected
        assert not tasks[unmarked.id].get("origin")
    finally:
        manager.shutdown()
        reopened.close()


# --- Host / Origin / sesja ---

def test_bad_host_rejected(env):
    r = env.client.get("/api/tasks", headers={**env.read_headers, "Host": "evil.com"})
    assert r.status_code == 403


def test_bad_origin_rejected_on_get(env):
    r = env.client.get("/api/tasks", headers={**env.read_headers, "Origin": "http://evil.com"})
    assert r.status_code == 403


def test_post_without_origin_rejected(env):
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "allow"},
                        headers=env.read_headers)
    assert r.status_code == 403
    assert env.manager.get(t.id).status.value == "awaiting_approval"


def test_post_bad_origin_rejected(env):
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "allow"},
                        headers={**env.read_headers, "Origin": "http://evil.com"})
    assert r.status_code == 403
    assert env.manager.get(t.id).status.value == "awaiting_approval"


def test_api_without_cookie_unauthorized(env):
    assert env.client.get("/api/tasks").status_code == 401
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "allow"},
                        headers={"Origin": ORIGIN})
    assert r.status_code == 401
    assert env.manager.get(t.id).status.value == "awaiting_approval"


def test_api_with_invalid_session_unauthorized(env):
    r = env.client.get("/api/tasks", headers={"Cookie": f"{COOKIE_NAME}=zla-sesja"})
    assert r.status_code == 401


def test_session_exchange_sets_secure_cookie(env):
    r = env.client.post("/api/session", json={"token": env.auth.token},
                        headers={"Origin": ORIGIN})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE_NAME}=")
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    session_id = cookie.split(";")[0].split("=", 1)[1]
    assert env.auth.is_valid_session(session_id)


def test_session_exchange_wrong_token(env):
    r = env.client.post("/api/session", json={"token": "zly"}, headers={"Origin": ORIGIN})
    assert r.status_code == 401
    assert "set-cookie" not in r.headers


def test_session_exchange_bad_body(env):
    r = env.client.post("/api/session", content="nie-json", headers={"Origin": ORIGIN})
    assert r.status_code == 401


def test_session_exchange_requires_origin(env):
    r = env.client.post("/api/session", json={"token": env.auth.token})
    assert r.status_code == 403


# --- lista i szczegóły ---

@pytest.mark.parametrize("setting, other", [
    ("auto_approve_edits", "auto_approve_worker_starts"),
    ("auto_approve_worker_starts", "auto_approve_edits"),
])
def test_auto_approve_setting_requires_panel_session_and_origin(env, setting, other):
    url = f"/api/tasks/{setting.replace('_', '-')}"

    def current():
        response = env.client.get("/api/tasks", headers=env.read_headers)
        data = response.json()["data"]
        assert data[other] is False
        return data[setting]

    assert current() is False
    assert env.client.post(url, headers={"Origin": ORIGIN}, json={"enabled": True}).status_code == 401
    assert env.client.post(url, headers=env.read_headers, json={"enabled": True}).status_code == 403
    assert env.client.post(url, headers=env.headers, json={"enabled": "true"}).status_code == 400
    assert current() is False
    for enabled in (True, False):
        response = env.client.post(url, headers=env.headers, json={"enabled": enabled})
        assert response.status_code == 200
        assert response.json()["data"][setting] is enabled
        assert current() is enabled


def test_list_tasks_summary_without_output(env):
    t = env.submit()
    r = env.client.get("/api/tasks", headers=env.read_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["count"] == 1
    item = data["tasks"][0]
    assert item["id"] == t.id and item["status"] == "awaiting_approval"
    assert "stdout" not in item and "stderr" not in item


def test_pending_research_summary_shows_scope_without_brief(env):
    task = env.store.create(kind="worker_start", status=TaskStatus.AWAITING_APPROVAL,
                            payload={"mode": "research", "workdir": "project/docs/plan",
                                     "brief": "private fixture brief"})
    response = env.client.get("/api/tasks", headers=env.read_headers)
    assert response.status_code == 200
    item, = response.json()["data"]["tasks"]
    assert item["id"] == task.id and item["research_scope"] == "project/docs/plan"
    assert "private fixture brief" not in response.text


def test_list_tasks_status_filter(env):
    env.submit()
    t2 = env.submit()
    env.manager.cancel(t2.id)
    r = env.client.get("/api/tasks?status=cancelled", headers=env.read_headers)
    tasks = r.json()["data"]["tasks"]
    assert [x["id"] for x in tasks] == [t2.id]


def test_list_tasks_bad_status_and_limit(env):
    assert env.client.get("/api/tasks?status=xyz", headers=env.read_headers).status_code == 400
    assert env.client.get("/api/tasks?limit=abc", headers=env.read_headers).status_code == 400


def test_list_tasks_limit_clamped(env):
    for _ in range(3):
        env.submit()
    r = env.client.get("/api/tasks?limit=2", headers=env.read_headers)
    assert r.json()["data"]["count"] == 2
    r = env.client.get("/api/tasks?limit=0", headers=env.read_headers)
    assert r.json()["data"]["count"] == 1


def test_get_task_full_details(env):
    t = env.submit()
    r = env.client.get(f"/api/tasks/{t.id}", headers=env.read_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["script_preview"] == "print('x')"
    assert data["args"] == ["a"]
    assert "stdout" in data and "stderr" in data


def test_get_task_not_found(env):
    assert env.client.get("/api/tasks/999", headers=env.read_headers).status_code == 404
    assert env.client.get("/api/tasks/abc", headers=env.read_headers).status_code == 404
    assert env.client.get("/api/tasks/0", headers=env.read_headers).status_code == 404


# --- decyzje ---

def test_decision_allow_runs_task(env):
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "allow"},
                        headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["decision"] == "allow"
    done = env.manager.wait(t.id, 5)
    assert done.status.value == "done"
    assert done.stdout == "ok"


def test_decision_deny_rejects(env):
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "deny"},
                        headers=env.headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["status"] == "rejected" and data["decision"] == "deny"


def test_decision_trust_when_offered(env):
    t = env.submit(offer_trust=True)
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "trust"},
                        headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["decision"] == "trust"


def test_decision_trust_without_offer_degrades_to_allow(env):
    t = env.submit(offer_trust=False)
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "trust"},
                        headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["decision"] == "allow"


def test_decision_invalid_values(env):
    t = env.submit()
    for body in ({"decision": "timeout"}, {"decision": "xyz"}, {"decision": 1}, {}, []):
        r = env.client.post(f"/api/tasks/{t.id}/decision", json=body, headers=env.headers)
        assert r.status_code == 400, body
    r = env.client.post(f"/api/tasks/{t.id}/decision", content="nie-json", headers=env.headers)
    assert r.status_code == 400
    assert env.manager.get(t.id).status.value == "awaiting_approval"


def test_decision_not_found(env):
    r = env.client.post("/api/tasks/999/decision", json={"decision": "allow"},
                        headers=env.headers)
    assert r.status_code == 404
    r = env.client.post("/api/tasks/abc/decision", json={"decision": "allow"},
                        headers=env.headers)
    assert r.status_code == 404


def test_decision_on_non_waiting_task_conflict(env):
    t = env.submit()
    env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "deny"}, headers=env.headers)
    r = env.client.post(f"/api/tasks/{t.id}/decision", json={"decision": "allow"},
                        headers=env.headers)
    assert r.status_code == 409


# --- anulowanie ---

def test_cancel_awaiting_approval(env):
    t = env.submit()
    r = env.client.post(f"/api/tasks/{t.id}/cancel", headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "cancelled"


def test_cancel_running_task(env):
    started = threading.Event()

    def blocking(cancel_event):
        started.set()
        cancel_event.wait(10)
        return {"cancelled": True, "exit_code": None, "stdout": "czesc"}

    t = env.submit(needs_approval=False, executor=blocking)
    assert started.wait(5)
    r = env.client.post(f"/api/tasks/{t.id}/cancel", headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "cancelled"


def test_cancel_finished_task_unchanged(env):
    t = env.submit(needs_approval=False)
    env.manager.wait(t.id, 5)
    r = env.client.post(f"/api/tasks/{t.id}/cancel", headers=env.headers)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "done"


def test_cancel_not_found(env):
    r = env.client.post("/api/tasks/999/cancel", headers=env.headers)
    assert r.status_code == 404


def test_cancel_requires_origin_and_session(env):
    t = env.submit()
    assert env.client.post(f"/api/tasks/{t.id}/cancel",
                           headers=env.read_headers).status_code == 403
    assert env.client.post(f"/api/tasks/{t.id}/cancel",
                           headers={"Origin": ORIGIN}).status_code == 401
    assert env.manager.get(t.id).status.value == "awaiting_approval"


# --- nagłówki i statyka ---

def test_security_headers_present(env):
    r = env.client.get("/api/tasks", headers=env.read_headers)
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_security_headers_also_on_errors(env):
    r = env.client.get("/api/tasks")
    assert r.status_code == 401
    assert "content-security-policy" in r.headers


def test_index_missing_returns_404(env):
    assert env.client.get("/").status_code == 404


def test_index_served_and_host_checked(tmp_path, env):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>panel</html>", encoding="utf-8")
    app = create_panel_app(env.manager, env.approval, env.auth, static_dir=static)
    client = TestClient(app, base_url=ORIGIN)
    r = client.get("/")
    assert r.status_code == 200 and "panel" in r.text
    assert client.get("/", headers={"Host": "evil.com"}).status_code == 403


# C3c: panel nigdy nie ujawnia wyniku RAM secret_reveal (wyłącznie atrapa).
from tasks.volatile_results import VolatileResult

PANEL_PRIVATE = "SENTINEL-PANEL-API-PRIVATE"


def _panel_dump(env, task_id):
    paths = ("/api/tasks", "/api/tasks?status=awaiting_approval", "/api/tasks?status=done",
             f"/api/tasks/{task_id}")
    parts = []
    for path in paths:
        response = env.client.get(path, headers=env.read_headers)
        assert response.status_code == 200
        parts.append(response.text)
    return "\n".join(parts)


def test_secret_reveal_panel_api_never_exposes_volatile_result(env):
    fields = dict(kind="secret_reveal", sensitive=True, offer_trust=False,
                  title="Ujawnij wskazany sekret",
                  payload={"root": "app", "filepath": ".env", "selector": {"key": "TOKEN"},
                           "max_chars": 12000, "description": ""})
    task = env.manager.submit(
        fields, lambda event: VolatileResult({"content": PANEL_PRIVATE, "key": "TOKEN"}), True)
    before = _panel_dump(env, task.id)
    assert PANEL_PRIVATE not in before and "secret_result" not in before
    detail = env.client.get(f"/api/tasks/{task.id}", headers=env.read_headers).json()["data"]
    assert detail["kind"] == "secret_reveal" and detail["sensitive"] is True
    assert detail["offer_trust"] is False
    response = env.client.post(f"/api/tasks/{task.id}/decision", json={"decision": "trust"},
                               headers=env.headers)
    assert response.status_code == 200 and response.json()["data"]["decision"] == "allow"
    assert env.manager.wait(task.id, 5).status.value == "done"
    # Wynik istnieje w magazynie RAM, ale kanał panelu go nie czyta.
    assert env.manager.get_volatile_result(task.id)["data"]["content"] == PANEL_PRIVATE
    after = _panel_dump(env, task.id)
    assert PANEL_PRIVATE not in after and "secret_result" not in after
    cancel = env.client.post(f"/api/tasks/{task.id}/cancel", headers=env.headers)
    assert cancel.status_code == 200 and cancel.json()["data"]["status"] == "done"
    assert PANEL_PRIVATE not in cancel.text and "secret_result" not in cancel.text
    assert env.manager.get_volatile_result(task.id)["state"] == "available"
