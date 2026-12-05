"""M9 backend UI support: audit NDJSON export, SSE change notifications, Task
Detail model-call/completion/result projections, and the Health/Integrations +
lockdown fields on /v1/status. Also checks model-call projections expose no
prompt content (credential/prompt opacity on the new surfaces).
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import TEST_UI_SESSION_KEY, auth_headers
from fastapi.testclient import TestClient

from app import audit, lockdown
from app.api_ui import _events_since, _sse_hint
from app.clock import utcnow_iso
from app.config import Config
from app.health import AppState, status_payload
from app.lifecycle import create_app
from app.ulid import new_ulid


def _config(tmp_path: Path) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "shutdown": {"http_drain_sec": 1},
        "audit": {"verify_interval_sec": 0},
    })


def _client(state: AppState, tmp_path: Path) -> TestClient:
    app = create_app(state, _config(tmp_path), ui_session_key=TEST_UI_SESSION_KEY)
    return TestClient(app, headers=auth_headers())


def _submit(client: TestClient, key: str = "k1") -> str:
    r = client.post("/v1/tasks", json={
        "title": "t", "instructions": "i", "source_channel": "api",
        "submission_key": key, "targets": ["https://example.com/"]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_audit_export_ndjson(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    tid = _submit(client, "a")
    r = client.get("/v1/audit/export")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ndjson")
    lines = [ln for ln in r.text.splitlines() if ln.strip()]
    recs = [json.loads(ln) for ln in lines]
    assert recs, "export produced no records"
    for rec in recs:
        assert {"id", "created_at", "event_type", "actor", "payload", "hash"} <= set(rec)
    assert any(rec["event_type"] == "task_created" for rec in recs)
    # Filter by task_id narrows the export.
    only = [json.loads(ln) for ln in client.get(f"/v1/audit/export?task_id={tid}").text.splitlines()
            if ln.strip()]
    assert only and all(rec["task_id"] == tid for rec in only)


def test_task_detail_model_calls_and_result(bootstrapped_state: AppState, tmp_path: Path) -> None:
    db = bootstrapped_state.db
    client = _client(bootstrapped_state, tmp_path)
    tid = _submit(client, "b")
    # Insert a settled model_call and a verified result directly.
    mc_id = new_ulid()
    db.execute(
        "INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
        "reserved_cost_micro_usd,input_tokens,output_tokens,cost_micro_usd,latency_ms,"
        "prompt_sha256,created_at,settled_at) "
        "VALUES(?,?,'planner','default','anthropic','claude','ok',1000,10,20,900,42,"
        "'deadbeef',?,?)", (mc_id, tid, utcnow_iso(), utcnow_iso()))
    db.execute("UPDATE tasks SET result_json=? WHERE id=?",
               (json.dumps({"summary": "done"}), tid))
    body = client.get(f"/v1/tasks/{tid}").json()
    assert "model_calls" in body and len(body["model_calls"]) == 1
    mc = body["model_calls"][0]
    assert mc["purpose"] == "planner" and mc["provider"] == "anthropic"
    assert mc["cost_micro_usd"] == 900 and mc["latency_ms"] == 42
    # Opacity: the projection carries no prompt/completion content (only a hash in DB).
    assert "prompt_sha256" not in mc and "prompt" not in mc and "completion" not in mc
    assert body["result"] == {"summary": "done"}


def test_status_has_lockdown_and_integrations(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    st = client.get("/v1/status").json()
    assert st["lockdown"]["active"] is False
    integ = st["integrations"]
    assert "model_routes" in integ
    assert integ["telegram"]["status"] == "unconfigured"
    assert integ["webhook"]["status"] == "unconfigured"
    # After locking, status reflects it (for the board banner / Lockdown screen).
    lockdown.set_lockdown(bootstrapped_state.db, locked=True, reason="z", actor="operator")
    st2 = client.get("/v1/status").json()
    assert st2["lockdown"]["active"] is True and st2["lockdown"]["reason"] == "z"


def test_status_payload_unit_defensive_pre_v9(bootstrapped_state: AppState) -> None:
    # status_payload must not raise and reports unlocked by default.
    payload = status_payload(bootstrapped_state)
    assert payload["lockdown"]["active"] is False
    assert "integrations" in payload


def test_events_since_cursor(bootstrapped_state: AppState, tmp_path: Path) -> None:
    db = bootstrapped_state.db
    with db.transaction() as conn:
        audit.append(conn, event_type="lockdown_entered", actor="operator",
                     payload={"reason": "x"}, task_id=None)
    head = db.query_one("SELECT last_event_id FROM audit_chain_head WHERE id=1")["last_event_id"]
    rows = _events_since(db, head - 1)
    assert rows and int(rows[-1]["id"]) == head
    assert _events_since(db, head) == []  # nothing newer than the head


def test_sse_hint_wire_format() -> None:
    # The SSE change-hint wire format: id line (cursor), change event, compact JSON
    # data with only id/event_type/task_id — never state itself.
    raw = _sse_hint(7, "task_state_changed", "t1").decode()
    assert raw.startswith("id: 7\n")
    assert "event: change\n" in raw and raw.endswith("\n\n")
    data = json.loads(raw.split("data: ", 1)[1].strip())
    assert data == {"id": 7, "event_type": "task_state_changed", "task_id": "t1"}
    # Null task_id (system event) is carried as JSON null.
    assert json.loads(_sse_hint(8, "lockdown_entered", None).decode()
                      .split("data: ", 1)[1].strip())["task_id"] is None


def test_sse_requires_auth(bootstrapped_state: AppState, tmp_path: Path) -> None:
    app = create_app(bootstrapped_state, _config(tmp_path), ui_session_key=TEST_UI_SESSION_KEY)
    with TestClient(app) as c:  # no auth header
        assert c.get("/v1/events").status_code == 401


def test_task_board_filters_and_current_origin(
    bootstrapped_state: AppState, tmp_path: Path,
) -> None:
    """The list route honors the Task Board facets (docs/05 § Task Board): a channel
    filter applied server-side, and a current page origin for a live task derived
    from its latest observation (scheme://host only — never the full URL/path)."""
    state = bootstrapped_state
    client = _client(state, tmp_path)
    api_tid = _submit(client, "api-key")
    # A second task on the 'web' channel.
    r = client.post("/v1/tasks", json={
        "title": "w", "instructions": "i", "source_channel": "web",
        "submission_key": "web-key", "targets": ["https://example.com/"]})
    assert r.status_code == 201, r.text
    web_tid = r.json()["id"]

    # Channel filter is applied server-side.
    web_only = client.get("/v1/tasks?channel=web").json()["tasks"]
    assert [t["id"] for t in web_only] == [web_tid]
    assert client.get("/v1/tasks?channel=bogus").status_code == 400

    # A third task that is terminal (completed) but HAS an observation: current_origin
    # must be gated on LIVE state, not merely on the presence of an observation.
    r = client.post("/v1/tasks", json={
        "title": "done", "instructions": "i", "source_channel": "api",
        "submission_key": "done-key", "targets": ["https://example.com/"]})
    done_tid = r.json()["id"]

    # Make the api task "live" with an observation on a reports page (whose URL carries
    # a path + query token, both of which must be stripped to a bare origin), then
    # assert the board surfaces only its origin for the running task — never a path or
    # query — and that neither the queued nor the terminal task carries one.
    now = utcnow_iso()
    with state.db.transaction() as c:
        c.execute("UPDATE tasks SET state='running', started_at=? WHERE id=?", (now, api_tid))
        c.execute("UPDATE tasks SET state='completed', finished_at=? WHERE id=?", (now, done_tid))
        c.execute(
            "INSERT INTO runner_sessions(id,task_id,pod_name,started_at,ended_at,exit_reason) "
            "VALUES('rsB',?,'podB',?,NULL,NULL)", (api_tid, now))
        c.execute(
            "INSERT INTO runner_sessions(id,task_id,pod_name,started_at,ended_at,exit_reason) "
            "VALUES('rsD',?,'podD',?,?,'shutdown')", (done_tid, now, now))
        c.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,title,covering_target_ref,"
            "sanitized_json,created_at,obs_seq) VALUES('obsB',?,'rsB',"
            "'https://example.com/reports/q3?token=abc','Reports',NULL,"
            "'{\"url\":\"x\",\"elements\":[]}',?,1)", (api_tid, now))
        c.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,title,covering_target_ref,"
            "sanitized_json,created_at,obs_seq) VALUES('obsD',?,'rsD',"
            "'https://example.com/done','Done',NULL,'{\"url\":\"x\",\"elements\":[]}',?,1)",
            (done_tid, now))

    tasks = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
    # Origin only — no path, no query (credential/token opacity on the board).
    assert tasks[api_tid]["current_origin"] == "https://example.com"
    assert "current_origin" not in tasks[web_tid]  # queued task: no live page
    assert "current_origin" not in tasks[done_tid]  # terminal task: gated by state, not obs


def test_origin_of_strips_path_query_userinfo_and_rejects_non_http() -> None:
    from app.api import _origin_of
    # Path + query are stripped to a bare origin.
    assert _origin_of("https://Example.com/reports/q3?token=abc") == "https://example.com"
    assert _origin_of("https://example.com:8443/x") == "https://example.com:8443"
    # Userinfo-bearing (would carry a basic-auth secret) and non-http(s)/malformed
    # URLs are never surfaced as an origin (returns None), matching normalize_url.
    assert _origin_of("https://user:pw@example.com/x") is None
    assert _origin_of("about:blank") is None
    assert _origin_of("data:text/html,hi") is None
    assert _origin_of(None) is None
    assert _origin_of("") is None
