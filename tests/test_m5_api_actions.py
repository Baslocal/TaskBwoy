"""M5 task-detail API: the actions section and the obs_seq/action_id fields on
observations are surfaced on GET /v1/tasks/{id}."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import register_api
from app.clock import utcnow_iso
from app.config import BudgetConfig
from app.health import AppState
from app.observations import ObservationStore
from app.runners import RunnerService
from app.state import TaskState
from app.tasks import TaskService, TaskSubmission, transition_task_tx
from app.ulid import new_ulid


def _client(state: AppState) -> TestClient:
    app = FastAPI()
    register_api(app, state, TaskService(state.db, BudgetConfig(), []))
    return TestClient(app)


def test_task_detail_exposes_actions_and_obs_seq(bootstrapped_state: AppState) -> None:
    state = bootstrapped_state
    state.observations = ObservationStore(state.db)
    svc = TaskService(state.db, BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=new_ulid(),
                                        targets=["https://github.com/o/r"]))
    session = RunnerService(state.db).provision_intent(task.id)  # queued -> starting
    now = utcnow_iso()
    sj = '{"url":"https://github.com/o/r","elements":[]}'
    with state.db.transaction() as c:
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,covering_target_ref,"
                  "sanitized_json,created_at,obs_seq) VALUES('obs1',?,?,?, "
                  "(SELECT id FROM target_authorizations WHERE task_id=? LIMIT 1),?,?,1)",
                  (task.id, session.id, "https://github.com/o/r", task.id, sj, now))
        transition_task_tx(c, task_id=task.id, to=TaskState.RUNNING,
                           reason="initial_observation")
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1',?,'planner','d','p','m','ok',1,'h',?)", (task.id, now))
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,observation_id,action_type,"
                  "params_json,target_authorization_id,gate_decision,status,proposed_at,"
                  "finished_at) VALUES('a1',?,1,'mc1','obs1','navigate','{\"type\":\"navigate\"}',"
                  "NULL,'allowed','succeeded',?,?)", (task.id, now, now))

    body = _client(state).get(f"/v1/tasks/{task.id}").json()
    assert "actions" in body and len(body["actions"]) == 1
    action = body["actions"][0]
    assert action["action_type"] == "navigate" and action["status"] == "succeeded"
    assert action["gate_decision"] == "allowed" and action["observation_id"] == "obs1"
    assert body["observations"][0]["obs_seq"] == 1
    assert body["observations"][0]["action_id"] is None  # initial observation
