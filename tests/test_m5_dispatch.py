"""M5 dispatch persistence: atomic gate+commit (dispatched/rejected/give_up/
finish/budget_failed), action-result + observation in one transaction, completion
accept/reject, outcome_unknown, and startup recovery of interrupted state."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app import audit, dispatch
from app.db import Database
from app.migrations import run_migrations
from app.next_action import AnyNextAction, parse_next_action
from app.observations import SanitizedObservation
from app.state import TaskState
from app.tasks import transition_task_tx


def _abort(db: Database, tid: str = "t1") -> None:
    """A real operator abort: running -> aborted (not a generic fail_task)."""
    with db.transaction() as c:
        transition_task_tx(c, task_id=tid, to=TaskState.ABORTED, reason="operator_abort",
                           actor="operator")

_TS = "2026-01-01T00:00:00.000Z"
GH = "https://github.com"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "d.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _seed(db: Database, tid: str = "t1", *, max_actions: int = 60, used_actions: int = 0,
          state: str = "running") -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,started_at) VALUES(?,?,0,'t','i','api',?,?,?,?)",
            (tid, state, f"k-{tid}", _TS, _TS, _TS))
        c.execute(
            "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
            "max_actions,used_actions) VALUES(?,600,40,1000000,?,?)",
            (tid, max_actions, used_actions))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1',?,'pod1',?)", (tid, _TS))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1',?,'planner','d','p','m','ok',1,'h',?)", (tid, _TS))
        c.execute("INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                  "ordinal,granted_at) VALUES('tgtA',?,'operator_provided',?,'/o/r','L',0,?)",
                  (tid, GH, _TS))
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,covering_target_ref,"
                  "sanitized_json,created_at,obs_seq) VALUES('obs1',?,'rs1',?,'tgtA',?,?,1)",
                  (tid, f"{GH}/o/r/x", '{"url":"' + GH + '/o/r/x","elements":[{"ref":"e1"}]}', _TS))


def _a(**d: object) -> AnyNextAction:
    return parse_next_action(d)


def _state(db: Database, tid: str = "t1") -> str:
    return db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"]


def _used_actions(db: Database, tid: str = "t1") -> int:
    return db.query_one(
        "SELECT used_actions FROM task_budgets WHERE task_id=?", (tid,))["used_actions"]


def test_dispatched_write_ahead(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/releases"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "dispatched" and c.action_id is not None
    row = db.query_one("SELECT status, gate_decision FROM actions WHERE id=?", (c.action_id,))
    assert row["status"] == "dispatched" and row["gate_decision"] == "allowed"
    assert _used_actions(db) == 1
    events = {r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1'")}
    assert {"action_gated", "action_dispatched"} <= events


def test_rejected_feedback_no_budget(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="click", target_ref="ZZZ",
                                 observation_id="obs1", element="e1"), planner_call_id="mc1",
                                 now_iso=_TS)
    assert c.kind == "rejected"
    row = db.query_one("SELECT status, gate_reason FROM actions WHERE id=?", (c.action_id,))
    assert row["status"] == "rejected" and row["gate_reason"] == "foreign_target"
    assert _used_actions(db) == 0 and _state(db) == "running"


def test_give_up_fails_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="give_up", reason="stuck"),
                                 planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "give_up"
    assert _state(db) == "failed"
    assert db.query_one("SELECT state_reason FROM tasks WHERE id='t1'")["state_reason"] == "give_up"


def test_finish_occupies_in_flight(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1",
                                 action=_a(type="finish", result={"summary": "done"}),
                                 planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "finish"
    row = db.query_one("SELECT status FROM actions WHERE id=?", (c.action_id,))
    assert row["status"] == "dispatched"  # in-flight during verification


def test_budget_actions_exceeded_terminal(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, max_actions=1, used_actions=1)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/x"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "budget_failed" and c.reason == "budget_actions_exceeded"
    assert _state(db) == "failed"
    assert db.query_all("SELECT id FROM actions") == []  # no action row for the blocked action


def test_record_action_result_stores_observation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/releases"), planner_call_id="mc1", now_iso=_TS)
    sanitized = SanitizedObservation(url=f"{GH}/o/r/releases", title="Releases",
                                     elements=[], element_count=0)
    obs_id = dispatch.record_action_result(
        db, action_id=c.action_id or "", task_id="t1", runner_session_id="rs1", status="succeeded",
        sanitized=sanitized, element_href_urls=[], cited_target_ref="tgtA", screenshot_path=None,
        final_url=f"{GH}/o/r/releases")
    row = db.query_one("SELECT status FROM actions WHERE id=?", (c.action_id,))
    assert row["status"] == "succeeded"
    obs = db.query_one(
        "SELECT action_id, obs_seq, covering_target_ref FROM observations WHERE id=?",
                       (obs_id,))
    assert obs["action_id"] == c.action_id and obs["obs_seq"] == 2
    assert obs["covering_target_ref"] == "tgtA"


def test_completion_accepted_completes_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1",
                                 action=_a(type="finish", result={"summary": "ok"}),
                                 planner_call_id="mc1", now_iso=_TS)
    dispatch.record_completion_accepted(db, task_id="t1", finish_action_id=c.action_id or "",
                                        verifier_call_id="mc1", result_json='{"summary":"ok"}',
                                        reason="verified")
    assert _state(db) == "completed"
    rj = db.query_one("SELECT result_json FROM tasks WHERE id='t1'")["result_json"]
    assert rj == '{"summary":"ok"}'
    cc = db.query_one("SELECT verdict FROM completion_checks WHERE task_id='t1'")
    assert cc["verdict"] == "accepted"


def test_completion_rejected_counts(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    for i in range(1, 3):
        c = dispatch.gate_and_commit(db, task_id="t1",
                                     action=_a(type="finish", result={"summary": f"try{i}"}),
                                     planner_call_id="mc1", now_iso=_TS)
        count = dispatch.record_completion_rejected(db, task_id="t1",
                                                    finish_action_id=c.action_id or "",
                                                    verifier_call_id="mc1", reason="nope")
        assert count == i
        assert _state(db) == "running"  # not failed by this helper
    assert dispatch.fail_task(db, task_id="t1", reason="verification_failed", actor="verifier")
    assert _state(db) == "failed"


def test_mark_outcome_unknown_idempotent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/x"), planner_call_id="mc1", now_iso=_TS)
    assert dispatch.mark_outcome_unknown(db, task_id="t1", action_id=c.action_id or "") is True
    st = db.query_one("SELECT status FROM actions WHERE id=?", (c.action_id,))["status"]
    assert st == "outcome_unknown"
    assert dispatch.mark_outcome_unknown(db, task_id="t1", action_id=c.action_id or "") is False


def test_recover_interrupted(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    # A dispatched action and an unsettled reserved model call (a crash window).
    with db.transaction() as conn:
        conn.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                     "gate_decision,status,proposed_at,dispatched_at) "
                     "VALUES('a1','t1',1,'mc1','click','{}','allowed','dispatched',?,?)",
                     (_TS, _TS))
        conn.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                     "reserved_cost_micro_usd,prompt_sha256,created_at) "
                     "VALUES('mc2','t1','planner','d','p','m','reserved',200000,'h',?)", (_TS,))
    actions_n, calls_n = dispatch.recover_interrupted(db)
    assert actions_n == 1 and calls_n == 1
    assert db.query_one("SELECT status FROM actions WHERE id='a1'")["status"] == "outcome_unknown"
    oc = db.query_one("SELECT outcome FROM model_calls WHERE id='mc2'")["outcome"]
    assert oc == "outcome_unknown"
    # Idempotent: a second pass reconciles nothing.
    assert dispatch.recover_interrupted(db) == (0, 0)


def test_fail_task_tolerates_terminal(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    assert dispatch.fail_task(db, task_id="t1", reason="runner_lost") is True
    assert dispatch.fail_task(db, task_id="t1", reason="runner_lost") is False  # already terminal
    assert _state(db) == "failed"


# --- Fix #1: gate state integrity (state + in-flight checks inside the txn) -----

def test_gate_refuses_terminal_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="aborted")
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/x"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "task_not_running"
    assert db.query_all("SELECT id FROM actions") == []  # nothing written on a terminal task


def test_action_proposed_before_abort_cannot_dispatch(tmp_path: Path) -> None:
    # The BLOCKER proof against a REAL operator abort (running -> aborted, not a
    # generic fail): the abort commits first; a Gate decision proposed before it must
    # not dispatch after it. (Single serialized writer -> the abort is visible in the
    # gate txn.)
    db = _db(tmp_path)
    _seed(db, state="running")
    _abort(db)  # real operator abort commits
    assert _state(db) == "aborted"
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/x"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "task_not_running" and c.reason == "aborted"
    assert db.query_all("SELECT id FROM actions WHERE status='dispatched'") == []


def test_gate_refuses_when_in_flight_action_exists(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    with db.transaction() as conn:
        conn.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                     "gate_decision,status,proposed_at,dispatched_at) "
                     "VALUES('a1','t1',1,'mc1','click','{}','allowed','dispatched',?,?)",
                     (_TS, _TS))
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/x"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "in_flight"
    assert db.query_one("SELECT COUNT(*) n FROM actions")["n"] == 1  # no 2nd action


# --- Fix #3: late-result settlement race ----------------------------------------

def _dispatch_nav(db: Database) -> str:
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="navigate", target_ref="tgtA",
                                 url=f"{GH}/o/r/releases"), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "dispatched" and c.action_id is not None
    return c.action_id


def _late_result(db: Database, action_id: str) -> str | None:
    sanitized = SanitizedObservation(url=f"{GH}/o/r/releases", elements=[], element_count=0)
    return dispatch.record_action_result(
        db, action_id=action_id, task_id="t1", runner_session_id="rs1", status="succeeded",
        sanitized=sanitized, element_href_urls=[], cited_target_ref="tgtA", screenshot_path=None,
        final_url=f"{GH}/o/r/releases")


def test_late_result_on_terminal_task_not_settled_successful(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    _abort(db)  # real operator abort (running -> aborted) commits FIRST
    assert _late_result(db, aid) is None  # late success dropped
    st = db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"]
    assert st == "outcome_unknown"
    assert db.query_one("SELECT COUNT(*) n FROM observations")["n"] == 1  # no fresh obs


def test_late_result_on_already_outcome_unknown_action_dropped(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    assert dispatch.mark_outcome_unknown(db, task_id="t1", action_id=aid) is True  # loss FIRST
    assert _late_result(db, aid) is None  # dropped (no longer 'dispatched')
    st = db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"]
    assert st == "outcome_unknown"
    assert db.query_one("SELECT COUNT(*) n FROM observations")["n"] == 1


def test_result_first_ordering_settles_normally(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    obs_id = _late_result(db, aid)  # result arrives while running -> normal
    assert obs_id is not None
    assert db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"] == "succeeded"
    assert db.query_one("SELECT COUNT(*) n FROM observations")["n"] == 2  # fresh obs stored


# --- Atomic terminal failure: settle_action_and_fail_task -----------------------

def _reason_of(db: Database, tid: str = "t1") -> str:
    return db.query_one("SELECT state_reason FROM tasks WHERE id=?", (tid,))["state_reason"]


def test_settle_and_fail_no_observation_is_atomic(tmp_path: Path) -> None:
    # Running task + no usable observation: ONE transaction sets action='failed' AND
    # fails the task observation_lost, with BOTH coupled audit events; the chain stays
    # intact (no half-applied state, no stale-observation replan window).
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    applied = dispatch.settle_action_and_fail_task(
        db, action_id=aid, task_id="t1", running_action_status="failed",
        fail_reason="observation_lost", final_url=None, error_code="crash")
    assert applied == "task_failed"
    assert db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"] == "failed"
    assert _state(db) == "failed" and _reason_of(db) == "observation_lost"
    events = [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1' ORDER BY id")]
    assert "action_finished" in events and "task_state_changed" in events
    assert db.readonly(audit.verify_chain).ok  # hash chain intact


def test_settle_and_fail_runner_lost_outcome_unknown(tmp_path: Path) -> None:
    # Running task + unknown outcome (runner lost): action settled outcome_unknown and
    # the task failed runner_lost atomically.
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    applied = dispatch.settle_action_and_fail_task(
        db, action_id=aid, task_id="t1", running_action_status="outcome_unknown",
        fail_reason="runner_lost")
    assert applied == "task_failed"
    assert db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"] \
        == "outcome_unknown"
    assert _state(db) == "failed" and _reason_of(db) == "runner_lost"


def test_settle_on_terminal_task_no_transition(tmp_path: Path) -> None:
    # Task already terminal (real abort first): the action is settled outcome_unknown
    # (its result is moot) and NO task transition is forced.
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    _abort(db)  # running -> aborted FIRST
    applied = dispatch.settle_action_and_fail_task(
        db, action_id=aid, task_id="t1", running_action_status="failed",
        fail_reason="observation_lost")
    assert applied == "outcome_unknown"
    assert db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"] \
        == "outcome_unknown"
    assert _state(db) == "aborted"  # unchanged by the settle


def test_settle_dropped_when_not_dispatched(tmp_path: Path) -> None:
    # Late-result race: the action was already reconciled -> settle does nothing.
    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    assert dispatch.mark_outcome_unknown(db, task_id="t1", action_id=aid) is True
    applied = dispatch.settle_action_and_fail_task(
        db, action_id=aid, task_id="t1", running_action_status="failed",
        fail_reason="observation_lost")
    assert applied == "dropped"
    assert _state(db) == "running"  # task untouched by a dropped settle


def test_settle_injected_txn_failure_rolls_back_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Injected failure in the coupled task transition: the WHOLE unit rolls back. The
    # action is NOT left half-settled and the task is NOT left half-failed; the audit
    # chain has no orphaned event. (The planner then escalates fail-closed.)
    import app.dispatch as dmod

    db = _db(tmp_path)
    _seed(db, state="running")
    aid = _dispatch_nav(db)
    head_before = db.query_one("SELECT COUNT(*) n FROM audit_events")["n"]

    def _boom(*a: object, **k: object) -> None:
        raise RuntimeError("transition failed")

    monkeypatch.setattr(dmod, "transition_task_tx", _boom)
    with pytest.raises(RuntimeError):
        dispatch.settle_action_and_fail_task(
            db, action_id=aid, task_id="t1", running_action_status="outcome_unknown",
            fail_reason="result_persist_failed")
    # Atomic rollback: action still 'dispatched', task still 'running', no new audit.
    assert db.query_one("SELECT status FROM actions WHERE id=?", (aid,))["status"] == "dispatched"
    assert _state(db) == "running"
    assert db.query_one("SELECT COUNT(*) n FROM audit_events")["n"] == head_before
    assert db.readonly(audit.verify_chain).ok


# --- Completion settlement tolerates a concurrent abort (finding #1/#3) ----------

def _dispatch_finish(db: Database) -> str:
    c = dispatch.gate_and_commit(db, task_id="t1", action=_a(type="finish",
                                 result={"summary": "ok"}), planner_call_id="mc1", now_iso=_TS)
    assert c.kind == "finish" and c.action_id is not None
    return c.action_id


def test_completion_accepted_on_aborted_task_settles_finish_unknown(tmp_path: Path) -> None:
    # A finish is in-flight; an operator abort commits while the verifier call is out;
    # the accepted verdict is then MOOT. The finish must be settled outcome_unknown
    # (in-process, not stranded 'dispatched'), the task must stay aborted (NOT falsely
    # completed), and no completion_checks/result are recorded. Audit chain intact.
    db = _db(tmp_path)
    _seed(db, state="running")
    fid = _dispatch_finish(db)
    _abort(db)  # running -> aborted while finish is in-flight
    dispatch.record_completion_accepted(db, task_id="t1", finish_action_id=fid,
                                        verifier_call_id=None, result_json='{"summary":"ok"}',
                                        reason="verified")
    assert db.query_one("SELECT status FROM actions WHERE id=?", (fid,))["status"] \
        == "outcome_unknown"
    assert _state(db) == "aborted"  # abort wins; never completed on a terminal task
    assert db.query_one("SELECT COUNT(*) n FROM completion_checks")["n"] == 0
    assert db.query_one("SELECT result_json FROM tasks WHERE id='t1'")["result_json"] is None
    assert db.readonly(audit.verify_chain).ok


def test_fail_during_verification_on_aborted_task_settles_finish_unknown(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, state="running")
    fid = _dispatch_finish(db)
    _abort(db)  # running -> aborted while finish is in-flight
    dispatch.fail_during_verification(db, task_id="t1", finish_action_id=fid,
                                      reason="model_unavailable")
    assert db.query_one("SELECT status FROM actions WHERE id=?", (fid,))["status"] \
        == "outcome_unknown"
    assert _state(db) == "aborted"  # not re-failed on an already-terminal task
    assert db.readonly(audit.verify_chain).ok


def test_completion_rejected_on_aborted_task_settles_finish_unknown(tmp_path: Path) -> None:
    # A finish is in-flight; an operator abort commits while the verifier call is out;
    # the rejected verdict is then MOOT. The finish must be settled outcome_unknown
    # (NOT flipped to 'accepted'), no completion_checks row or 'completion_checked'
    # audit verdict may be written against the terminal task, the task stays aborted,
    # the returned count is 0 (so the caller does not then fail a terminal task), and
    # the audit chain stays intact.
    db = _db(tmp_path)
    _seed(db, state="running")
    fid = _dispatch_finish(db)
    _abort(db)  # running -> aborted while finish is in-flight
    count = dispatch.record_completion_rejected(db, task_id="t1", finish_action_id=fid,
                                                verifier_call_id=None, reason="nope")
    assert count == 0
    assert db.query_one("SELECT status FROM actions WHERE id=?", (fid,))["status"] \
        == "outcome_unknown"
    assert _state(db) == "aborted"  # abort wins; action not marked 'accepted'
    assert db.query_one("SELECT COUNT(*) n FROM completion_checks")["n"] == 0
    assert db.query_one(
        "SELECT COUNT(*) n FROM audit_events WHERE event_type='completion_checked'")["n"] == 0
    assert db.query_one(
        "SELECT COUNT(*) n FROM audit_events WHERE event_type='action_finished' "
        "AND json_extract(payload_json,'$.status')='outcome_unknown' "
        "AND json_extract(payload_json,'$.action_id')=?", (fid,))["n"] == 1
    assert db.readonly(audit.verify_chain).ok


def test_completion_rejected_running_counts_and_settles(tmp_path: Path) -> None:
    # Positive control: while the task is still running, the rejected verdict is
    # recorded, the finish is marked 'accepted', and the count is returned.
    db = _db(tmp_path)
    _seed(db, state="running")
    fid = _dispatch_finish(db)
    count = dispatch.record_completion_rejected(db, task_id="t1", finish_action_id=fid,
                                                verifier_call_id=None, reason="nope")
    assert count == 1
    assert db.query_one("SELECT status FROM actions WHERE id=?", (fid,))["status"] == "accepted"
    assert _state(db) == "running"
    assert db.query_one("SELECT verdict FROM completion_checks WHERE task_id='t1'")["verdict"] \
        == "rejected"
    assert db.readonly(audit.verify_chain).ok


def test_fail_during_verification_running_fails_task(tmp_path: Path) -> None:
    # Positive control: while the task is still running, fail_during_verification frees
    # the finish (-> accepted) and fails the task with the given reason, atomically.
    db = _db(tmp_path)
    _seed(db, state="running")
    fid = _dispatch_finish(db)
    dispatch.fail_during_verification(db, task_id="t1", finish_action_id=fid,
                                      reason="model_unavailable")
    assert db.query_one("SELECT status FROM actions WHERE id=?", (fid,))["status"] == "accepted"
    assert _state(db) == "failed" and _reason_of(db) == "model_unavailable"
    assert db.readonly(audit.verify_chain).ok
