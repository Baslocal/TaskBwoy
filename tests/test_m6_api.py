"""M6 approval API: GET /v1/approvals, POST approve/deny (404 / 409), the
/v1/status pending count, and the task-detail approvals section."""

from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import dispatch
from app.api import register_api
from app.clock import utcnow_iso
from app.config import BudgetConfig
from app.health import AppState, status_payload
from app.next_action import parse_next_action
from app.tasks import TaskService

_TS = "2026-01-01T00:00:00.000Z"
GH = "https://github.com"


def _app(state: AppState) -> TestClient:
    app = FastAPI()
    register_api(app, state, TaskService(state.db, BudgetConfig(), []))
    return TestClient(app)


def _seed_pending_download(state: AppState) -> tuple[str, str]:
    """Seed a running task with an operator_provided auth + observation, then gate a
    download so a pending action-approval exists. Returns (approval_id, action_id)."""
    db = state.db
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at,started_at) "
                  "VALUES('t1','running',0,'t','i','api','k',?,?,NULL)", (_TS, _TS))
        c.execute("INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,"
                  "max_cost_micro_usd,max_actions,used_actions) VALUES('t1',600,40,1000000,60,0)")
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (_TS,))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1','t1','planner','default','anthropic','m','ok',1,'h',?)", (_TS,))
        c.execute("INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                  "ordinal,granted_at) VALUES('tgtA','t1','operator_provided',?,?,'L',0,?)",
                  (GH, "/owner/repo", _TS))
        sanitized = json.dumps({"url": f"{GH}/owner/repo/releases",
                                "elements": [{"ref": "e3", "tag": "a", "text": "e3"}]})
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,title,"
                  "covering_target_ref,sanitized_json,created_at,obs_seq) "
                  "VALUES('obs1','t1','rs1',?,'T','tgtA',?,?,1)",
                  (f"{GH}/owner/repo/releases", sanitized, _TS))
    # Gate at a live `now` so the approval's deadline is open when the route decides
    # it (the API approve/deny routes use the real wall clock; a fixed past gate time
    # would leave the approval already past expires_at — see the decision-time deadline
    # guard in approvals.approve). started_at is NULL above, so no wall-budget trip.
    commit = dispatch.gate_and_commit(
        db, task_id="t1", planner_call_id="mc1", now_iso=utcnow_iso(),
        action=parse_next_action({"type": "download", "target_ref": "tgtA",
                                  "observation_id": "obs1", "element": "e3"}))
    ap = db.query_one("SELECT id FROM approvals WHERE task_id='t1'")
    return str(ap["id"]), str(commit.action_id)


def test_list_pending_approvals(bootstrapped_state: AppState) -> None:
    approval_id, _ = _seed_pending_download(bootstrapped_state)
    client = _app(bootstrapped_state)
    r = client.get("/v1/approvals")
    assert r.status_code == 200
    body = r.json()
    assert len(body["approvals"]) == 1
    ap = body["approvals"][0]
    assert ap["approval_id"] == approval_id and ap["kind"] == "action"
    assert ap["action_type"] == "download" and ap["reason"] == "download_requires_approval"


def test_approve_route(bootstrapped_state: AppState) -> None:
    approval_id, action_id = _seed_pending_download(bootstrapped_state)
    client = _app(bootstrapped_state)
    r = client.post(f"/v1/approvals/{approval_id}/approve", json={"note": "ok"})
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "approved" and body["action_id"] == action_id
    db = bootstrapped_state.db
    status = db.query_one("SELECT status FROM actions WHERE id=?", (action_id,))["status"]
    assert status == "dispatched"
    assert db.query_one("SELECT state FROM tasks WHERE id='t1'")["state"] == "running"


def test_deny_route(bootstrapped_state: AppState) -> None:
    approval_id, action_id = _seed_pending_download(bootstrapped_state)
    client = _app(bootstrapped_state)
    r = client.post(f"/v1/approvals/{approval_id}/deny", json={"note": "no"})
    assert r.status_code == 200 and r.json()["state"] == "denied"
    db = bootstrapped_state.db
    assert db.query_one("SELECT status FROM actions WHERE id=?", (action_id,))["status"] == "denied"


def test_approve_unknown_is_404(bootstrapped_state: AppState) -> None:
    client = _app(bootstrapped_state)
    r = client.post("/v1/approvals/nope/approve")
    assert r.status_code == 404 and r.json()["error"]["code"] == "approval_not_found"


def test_approve_already_decided_is_409(bootstrapped_state: AppState) -> None:
    approval_id, _ = _seed_pending_download(bootstrapped_state)
    client = _app(bootstrapped_state)
    assert client.post(f"/v1/approvals/{approval_id}/approve").status_code == 200
    r = client.post(f"/v1/approvals/{approval_id}/approve")  # second decision
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval_not_pending"


def test_status_pending_count(bootstrapped_state: AppState) -> None:
    assert status_payload(bootstrapped_state)["approvals"]["pending"] == 0
    _seed_pending_download(bootstrapped_state)
    assert status_payload(bootstrapped_state)["approvals"]["pending"] == 1


def test_task_detail_includes_approvals(bootstrapped_state: AppState) -> None:
    approval_id, _ = _seed_pending_download(bootstrapped_state)
    client = _app(bootstrapped_state)
    body = client.get("/v1/tasks/t1").json()
    assert "approvals" in body and body["approvals"][0]["approval_id"] == approval_id
    assert body["approvals"][0]["state"] == "pending"
