"""M5 crash-recovery + concurrency + secrecy acceptance.

- Restart via the real bootstrap() path reconciles an interrupted dispatched
  action and an unsettled model-call reservation to outcome_unknown (never
  re-dispatched), idempotently.
- The planner loop never claims a task that already has an in-flight action.
- A Gate-rejected action never reaches the executor.
- No prompt/page text or API key appears in the audit chain.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import REAL_MIGRATIONS, make_config
from test_m5_planner_loop import (
    GH,
    FakeManager,
    ScriptTransport,
    _db,
    _drain,
    _exec_ok,
    _loop,
    _seed_running,
    _state,
)

from app.db import Database
from app.lifecycle import bootstrap
from app.migrations import run_migrations

_TS = "2026-01-01T00:00:00.000Z"


def _seed_crash_window(db: Database) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,started_at) VALUES('t1','running',0,'t','i',"
            "'api','k',?,?,?)", (_TS, _TS, _TS))
        c.execute("INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,"
                  "max_cost_micro_usd,max_actions) VALUES('t1',600,40,1000000,60)")
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (_TS,))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc_ok','t1','planner','d','p','m','ok',1,'h',?)", (_TS,))
        # the crash window: a dispatched action + an unsettled reservation
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                  "gate_decision,status,proposed_at,dispatched_at) "
                  "VALUES('a1','t1',1,'mc_ok','click','{}','allowed','dispatched',?,?)", (_TS, _TS))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc_res','t1','planner','d','p','m','reserved',200000,'h',?)", (_TS,))


def test_restart_recovery_via_bootstrap(tmp_path: Path) -> None:
    config = make_config(tmp_path, port=8099)  # bootstrap does not bind; any valid port
    seeded = Database(config.database.path, busy_timeout_ms=5000)
    seeded.open()
    run_migrations(seeded, REAL_MIGRATIONS)
    _seed_crash_window(seeded)
    seeded.close()

    state = bootstrap(config)  # the real startup path runs recover_interrupted
    try:
        act = state.db.query_one("SELECT status FROM actions WHERE id='a1'")
        call = state.db.query_one("SELECT outcome FROM model_calls WHERE id='mc_res'")
        assert act["status"] == "outcome_unknown"  # never re-dispatched
        assert call["outcome"] == "outcome_unknown"
        # an action_finished(outcome_unknown) audit event was recorded
        ev = state.db.query_one(
            "SELECT payload_json FROM audit_events WHERE event_type='action_finished'")
        assert "outcome_unknown" in ev["payload_json"]
    finally:
        state.db.close()

    # Idempotent: a second boot reconciles nothing further.
    state2 = bootstrap(config)
    try:
        n = state2.db.query_one(
            "SELECT COUNT(*) n FROM actions WHERE status='outcome_unknown'")["n"]
        assert n == 1
    finally:
        state2.db.close()


async def test_loop_does_not_claim_awaiting_approval_task(tmp_path: Path) -> None:
    # M6: a task suspended on a pending approval (awaiting_approval state + its
    # awaiting_approval action) is not claimed by the planner — it resumes only on
    # an operator decision. (A 'dispatched' action, by contrast, is an approved
    # action the planner deliberately resumes; see the M6 approval tests.)
    db = _db(tmp_path)
    _seed_running(db)
    with db.transaction() as c:
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1','t1','planner','d','p','m','ok',1,'h',?)", (_TS,))
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                  "gate_decision,status,proposed_at) "
                  "VALUES('a1','t1',1,'mc1','download','{}','approval_required',"
                  "'awaiting_approval',?)", (_TS,))
        c.execute("UPDATE tasks SET state='awaiting_approval', state_version=state_version+1 "
                  "WHERE id='t1'")
    loop = _loop(db, tmp_path, ScriptTransport([]), FakeManager([]))
    assert await loop.run_once() is False  # suspended on approval -> not claimed


async def test_rejected_action_never_reaches_executor(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    bad = json.dumps({"type": "navigate", "target_ref": "ZZZ", "url": f"{GH}/o/r/x"})
    give_up = json.dumps({"type": "give_up", "reason": "done"})
    manager = FakeManager([_exec_ok(f"{GH}/o/r/x")])  # a response is available but must be unused
    await _drain(_loop(db, tmp_path, ScriptTransport([bad, give_up]), manager))
    rej = db.query_one("SELECT gate_reason FROM actions WHERE gate_decision='rejected'")
    assert rej["gate_reason"] == "foreign_target"
    assert manager.exec_calls == []  # the rejected action never reached the executor


async def test_no_prompt_or_key_in_audit_chain(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/releases"})
    finish = json.dumps({"type": "finish", "result": {"summary": "two changes"}})
    transport = ScriptTransport([navigate, finish])
    # The executor returns a page whose text contains a sentinel that must never
    # land in the audit chain.
    page = {"status": "succeeded", "final_url": f"{GH}/o/r/releases",
            "observation": {"url": f"{GH}/o/r/releases", "title": "Releases",
                            "text": "SENTINEL_PAGE_TEXT", "elements": []}}
    await _drain(_loop(db, tmp_path, transport, FakeManager([page])))
    assert _state(db) == "completed"
    audit_text = " ".join(
        r["payload_json"] for r in db.query_all("SELECT payload_json FROM audit_events"))
    assert "SENTINEL_PAGE_TEXT" not in audit_text
    assert "anthropic/plan" not in audit_text  # no provider prompt material
    # model_calls never store prompt/completion text — only the hash.
    assert db.query_one("SELECT COUNT(*) n FROM model_calls")["n"] >= 1
    mc_text = " ".join(str(r["prompt_sha256"]) for r in db.query_all(
        "SELECT prompt_sha256 FROM model_calls"))
    assert "SENTINEL_PAGE_TEXT" not in mc_text
