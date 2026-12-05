"""M6 Approvals & Discovered Targets — behavior tests over real SQLite:

the Gate step-6 policy rules, the durable approval lifecycle (request → approve /
deny / expire / cancel), approve-dispatches-exactly-once, denial feedback,
expiry → failed/approval_expired, abort while pending, double-approve concurrency,
request_target → operator_approved_discovered (exact scope), and the invariant
that a merely-observed URL without approval is never actionable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app import approvals, audit, dispatch
from app.context import recent_action_history
from app.db import Database
from app.errors import ApprovalNotFound, ApprovalNotPending
from app.gate import evaluate_action
from app.migrations import run_migrations
from app.next_action import AnyNextAction, parse_next_action
from app.state import TaskState
from app.tasks import transition_task_tx

_TS = "2026-01-01T00:00:00.000Z"
_LATER = "2026-01-01T02:00:00.000Z"  # well past a 900s approval expiry
GH = "https://github.com"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "m6.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _a(**d: object) -> AnyNextAction:
    return parse_next_action(d)


def _auth(db: Database, aid: str, origin: str, prefix: str, kind: str, ordinal: int) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,ordinal,"
            "granted_at) VALUES(?,'t1',?,?,?,?,?,?)",
            (aid, kind, origin, prefix, f"label-{aid}", ordinal, _TS))


def _obs(db: Database, oid: str, url: str, seq: int, covering: str,
         elements: tuple[str, ...]) -> None:
    sanitized = json.dumps({"url": url, "elements": [
        {"ref": e, "tag": "input", "type": "text", "text": e} for e in elements]})
    with db.transaction() as c:
        c.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,title,covering_target_ref,"
            "sanitized_json,created_at,obs_seq) VALUES(?,'t1','rs1',?,'T',?,?,?,?)",
            (oid, url, covering, sanitized, _TS, seq))


def _seed(db: Database) -> None:
    """Running task t1 with an operator_provided GitHub auth and a latest
    observation on that page (elements e3), plus a model_call for FK."""
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at,started_at) "
                  "VALUES('t1','running',0,'t','i','api','k',?,?,?)", (_TS, _TS, _TS))
        c.execute("INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,"
                  "max_cost_micro_usd,max_actions,used_actions) VALUES('t1',600,40,1000000,60,0)")
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (_TS,))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1','t1','planner','default','anthropic','m','ok',1,'h',?)", (_TS,))
    _auth(db, "tgtA", GH, "/owner/repo", "operator_provided", 0)
    _obs(db, "obs1", f"{GH}/owner/repo/releases", 1, "tgtA", ("e3",))


def _commit(db: Database, action: AnyNextAction, *, always_require: frozenset[str] = frozenset(),
            timeout: int = 900) -> dispatch.GateCommit:
    return dispatch.gate_and_commit(
        db, task_id="t1", action=action, planner_call_id="mc1", now_iso=_TS,
        always_require=always_require, approval_timeout_sec=timeout)


def _state(db: Database) -> str:
    return db.query_one("SELECT state FROM tasks WHERE id='t1'")["state"]


def _used(db: Database) -> int:
    row = db.query_one("SELECT used_actions FROM task_budgets WHERE task_id='t1'")
    return int(row["used_actions"])


def _action(db: Database, aid: str) -> dict[str, object]:
    return dict(db.query_one("SELECT status, gate_decision, gate_reason FROM actions WHERE id=?",
                             (aid,)))


def _approval_id(db: Database) -> str:
    return str(db.query_one("SELECT id FROM approvals WHERE task_id='t1' ORDER BY requested_at "
                            "DESC LIMIT 1")["id"])


def _download(obs: str = "obs1", el: str = "e3") -> AnyNextAction:
    return _a(type="download", target_ref="tgtA", observation_id=obs, element=el)


# --- Gate step-6 policy rules --------------------------------------------------

def test_rule_download_requires_approval(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())
    assert commit.kind == "awaiting_approval"
    act = _action(db, commit.action_id or "")
    assert act == {"status": "awaiting_approval", "gate_decision": "approval_required",
                   "gate_reason": "download_requires_approval"}
    ap = db.query_one("SELECT kind, state, action_id FROM approvals WHERE task_id='t1'")
    assert ap["kind"] == "action" and ap["state"] == "pending"
    assert ap["action_id"] == commit.action_id
    assert _state(db) == "awaiting_approval"
    events = [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1' ORDER BY id")]
    assert "approval_requested" in events and events[-1] == "task_state_changed"
    assert db.readonly(audit.verify_chain).ok


def test_rule_submit_and_discovered_interaction(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    with db.transaction() as c:
        d = evaluate_action(c, "t1", _a(type="type", target_ref="tgtA", observation_id="obs1",
                                        element="e3", text="q", submit=True))
    assert d.gate_decision == "allowed"  # operator_provided submit: no approval
    # A discovered-target auth + its page: submit (and plain interaction) need approval.
    _auth(db, "tgtD", GH, "/discovered", "operator_approved_discovered", 1)
    _obs(db, "obs2", f"{GH}/discovered/page", 2, "tgtD", ("e1",))
    with db.transaction() as c:
        click = evaluate_action(c, "t1", _a(type="click", target_ref="tgtD",
                                            observation_id="obs2", element="e1"))
    assert click.gate_decision == "approval_required"
    assert click.reason == "discovered_target_requires_approval"


def test_rule_always_require_config(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    nav = _a(type="navigate", target_ref="tgtA", url=f"{GH}/owner/repo/tags")
    with db.transaction() as c:
        allowed = evaluate_action(c, "t1", nav)
    assert allowed.gate_decision == "allowed"
    with db.transaction() as c:
        held = evaluate_action(c, "t1", nav, always_require=frozenset({"navigate"}))
    assert held.gate_decision == "approval_required" and held.reason == "always_require"


# --- approve: dispatch exactly once --------------------------------------------

def test_approve_dispatches_action_exactly_once(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())
    apid = _approval_id(db)
    result = approvals.approve(db, approval_id=apid, now_iso=_TS, via="cli")
    assert result.kind == "action" and result.action_id == commit.action_id
    assert _action(db, commit.action_id or "")["status"] == "dispatched"
    assert _state(db) == "running"
    assert _used(db) == 1
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "approved"
    # A second approve is rejected (first decision wins) — no double dispatch.
    with pytest.raises(ApprovalNotPending):
        approvals.approve(db, approval_id=apid, now_iso=_TS, via="cli")
    assert _used(db) == 1
    assert db.readonly(audit.verify_chain).ok


def test_approve_unknown_id_raises(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    with pytest.raises(ApprovalNotFound):
        approvals.approve(db, approval_id="nope", now_iso=_TS)


# --- deny: feedback to the planner ---------------------------------------------

def test_deny_returns_to_running_with_feedback(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())
    apid = _approval_id(db)
    approvals.deny(db, approval_id=apid, now_iso=_TS, via="cli", note="not now")
    assert _state(db) == "running"
    assert _action(db, commit.action_id or "")["status"] == "denied"
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "denied"
    # The denied action is surfaced to the planner as action-history feedback.
    history = recent_action_history(db, "t1", limit=10)
    rendered = " ".join(
        f"{h.action_type} {h.gate_decision} {h.gate_reason} {h.status}" for h in history)
    assert "download" in rendered and "approval_required" in rendered and "denied" in rendered
    assert db.readonly(audit.verify_chain).ok


# --- expiry: fail the task -----------------------------------------------------

def test_expiry_fails_task_approval_expired(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download(), timeout=900)  # expires_at = _TS + 900s
    failed = approvals.sweep_expired(db, now_iso=_LATER)  # _LATER is well past expiry
    assert failed == ["t1"]
    assert _state(db) == "failed"
    reason = db.query_one("SELECT state_reason FROM tasks WHERE id='t1'")["state_reason"]
    assert reason == "approval_expired"
    assert _action(db, commit.action_id or "")["status"] == "expired"
    assert db.query_one("SELECT state FROM approvals WHERE task_id='t1'")["state"] == "expired"
    assert db.readonly(audit.verify_chain).ok


def test_not_yet_expired_is_untouched(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    _commit(db, _download(), timeout=900)
    assert approvals.sweep_expired(db, now_iso=_TS) == []  # now == requested_at, not past expiry
    assert _state(db) == "awaiting_approval"
    assert db.query_one("SELECT state FROM approvals WHERE task_id='t1'")["state"] == "pending"


# --- abort while pending -------------------------------------------------------

def test_abort_while_awaiting_cancels_approval(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())
    apid = _approval_id(db)
    with db.transaction() as c:  # real operator abort of the suspended task
        transition_task_tx(c, task_id="t1", to=TaskState.ABORTED, reason="operator_abort",
                           actor="operator")
    assert _state(db) == "aborted"
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "cancelled"
    assert _action(db, commit.action_id or "")["status"] == "cancelled"
    events = [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1' ORDER BY id")]
    assert "approval_cancelled" in events
    assert db.readonly(audit.verify_chain).ok


# --- request_target → operator_approved_discovered -----------------------------

def test_request_target_approve_creates_exact_scope(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _a(type="request_target", url=f"{GH}/other/repo/releases",
                            reason="need it"))
    assert commit.kind == "awaiting_approval"
    ap = db.query_one("SELECT id, kind, requested_origin, requested_prefix, state "
                      "FROM approvals WHERE task_id='t1'")
    assert ap["kind"] == "target" and ap["state"] == "pending"
    assert ap["requested_origin"] == GH and ap["requested_prefix"] == "/other/repo/releases"
    result = approvals.approve(db, approval_id=ap["id"], now_iso=_TS, via="cli")
    assert result.kind == "target" and result.authorization_id is not None
    assert _state(db) == "running"
    # Exactly the requested scope, linked to the approval, kind discovered.
    auth = db.query_one("SELECT kind, origin, path_prefix, approval_id, revoked_at "
                        "FROM target_authorizations WHERE id=?", (result.authorization_id,))
    assert auth["kind"] == "operator_approved_discovered"
    assert auth["origin"] == GH and auth["path_prefix"] == "/other/repo/releases"
    assert auth["approval_id"] == ap["id"] and auth["revoked_at"] is None
    assert _action(db, commit.action_id or "")["status"] == "accepted"  # request_target acted upon
    assert db.readonly(audit.verify_chain).ok


def test_request_target_deny_grants_no_authority(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    _commit(db, _a(type="request_target", url=f"{GH}/other/repo", reason="r"))
    apid = _approval_id(db)
    approvals.deny(db, approval_id=apid, now_iso=_TS, via="cli")
    assert _state(db) == "running"
    # No discovered authorization was created.
    assert db.query_one("SELECT COUNT(*) n FROM target_authorizations "
                        "WHERE kind='operator_approved_discovered'")["n"] == 0


# --- a seen URL without approval is never actionable ---------------------------

def test_seen_url_without_approval_is_not_actionable(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    # The planner "discovered" another domain (an observation on it exists) but it
    # is covered by NO active authorization — any browser action there is rejected,
    # and it cannot cite the operator_provided ref (which does not cover it).
    _obs(db, "obs2", "https://evil.example/x", 2, covering=None, elements=("e1",))
    with db.transaction() as c:
        nav = evaluate_action(c, "t1", _a(type="navigate", target_ref="tgtA",
                                          url="https://evil.example/x"))
    assert nav.gate_decision == "rejected" and nav.reason == "navigate_out_of_scope"
    with db.transaction() as c:
        click = evaluate_action(c, "t1", _a(type="click", target_ref="tgtA",
                                            observation_id="obs2", element="e1"))
    # latest observation (obs2) is covered by no auth that tgtA covers -> page_unauthorized
    assert click.gate_decision == "rejected" and click.reason == "page_unauthorized"


# --- listing / status ----------------------------------------------------------

def test_list_and_pending_count(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    assert approvals.pending_count(db) == 0
    _commit(db, _download())
    assert approvals.pending_count(db) == 1
    listed = approvals.list_approvals(db, state="pending")
    assert len(listed) == 1
    row = listed[0]
    assert row["kind"] == "action" and row["action_type"] == "download"
    assert row["reason"] == "download_requires_approval" and row["state"] == "pending"
    # After a decision it is no longer pending.
    approvals.deny(db, approval_id=row["approval_id"], now_iso=_TS)
    assert approvals.pending_count(db) == 0
    assert len(approvals.list_approvals(db, state="denied")) == 1


# --- M6 TARGETED CORRECTION 1: the deadline is enforced at decision time -------
# approve() must not grant a pending approval whose expires_at has passed, even if
# the periodic sweep has not yet run; it expires it (same approval_expired path).
#
# The task is seeded with max_wall_sec=600 and started_at=_TS. To exercise the TRUE
# defect (approve() dispatching a deadline-expired action), these tests use
# timeout < max_wall_sec and decide at a `now` that is PAST expires_at but BEFORE the
# wall-budget deadline — so the wall-budget check would NOT block the dispatch, and
# only the new decision-time deadline guard prevents it. (On the unfixed code this
# exact scenario dispatches the expired approval.)

_IN_WINDOW = "2026-01-01T00:06:40.000Z"  # _TS + 400s: past a 300s expiry, under 600s wall


def _revoke(db: Database, auth_id: str, at: str = _TS) -> None:
    with db.transaction() as c:
        c.execute("UPDATE target_authorizations SET revoked_at = ? WHERE id = ?", (at, auth_id))


def _events(db: Database) -> list[str]:
    return [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1' ORDER BY id")]


def test_approve_after_deadline_expires_instead_of_granting(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download(), timeout=300)  # expires_at = _TS + 300s
    apid = _approval_id(db)
    # The sweep has NOT run; the operator approves AFTER the deadline but WITHIN the
    # wall budget. The deadline guard (not the wall budget) must expire it: task fails
    # approval_expired, the API surfaces 409, and the action must NOT dispatch.
    with pytest.raises(ApprovalNotPending):
        approvals.approve(db, approval_id=apid, now_iso=_IN_WINDOW, via="cli")
    assert _state(db) == "failed"
    assert db.query_one("SELECT state_reason FROM tasks WHERE id='t1'")["state_reason"] \
        == "approval_expired"
    assert _action(db, commit.action_id or "")["status"] == "expired"  # not dispatched
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "expired"
    assert _used(db) == 0  # no budget consumed; nothing was dispatched
    # Proof it was never granted/dispatched (the defect) — only requested then expired.
    events = _events(db)
    assert "approval_granted" not in events and "action_dispatched" not in events
    assert db.readonly(audit.verify_chain).ok


def test_approve_at_exact_deadline_expires(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download(), timeout=300)  # within the wall budget
    expires_at = db.query_one("SELECT expires_at FROM approvals WHERE task_id='t1'")["expires_at"]
    apid = _approval_id(db)
    # now == expires_at is treated as past the deadline (matches the sweep's `<=`),
    # locking the boundary so a grant can never slip through exactly at expiry.
    with pytest.raises(ApprovalNotPending):
        approvals.approve(db, approval_id=apid, now_iso=expires_at)
    assert _state(db) == "failed"
    assert _action(db, commit.action_id or "")["status"] == "expired"
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "expired"
    events = _events(db)
    assert "approval_granted" not in events and "action_dispatched" not in events
    assert db.readonly(audit.verify_chain).ok


def test_approve_target_kind_past_deadline_expires(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    # A request_target (kind='target') approval also expires at the deadline — the
    # guard runs BEFORE the kind split — and no discovered authorization is materialized.
    commit = _commit(db, _a(type="request_target", url=f"{GH}/other/repo", reason="r"), timeout=300)
    apid = _approval_id(db)
    with pytest.raises(ApprovalNotPending):
        approvals.approve(db, approval_id=apid, now_iso=_IN_WINDOW)
    assert _state(db) == "failed"
    assert db.query_one("SELECT state_reason FROM tasks WHERE id='t1'")["state_reason"] \
        == "approval_expired"
    assert _action(db, commit.action_id or "")["status"] == "expired"
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "expired"
    assert db.query_one("SELECT COUNT(*) n FROM target_authorizations "
                        "WHERE kind='operator_approved_discovered'")["n"] == 0
    assert db.readonly(audit.verify_chain).ok


# --- M6 TARGETED CORRECTION 2: authority/freshness revalidated at approve ------
# approve(kind='action') must re-run the Gate's authority/freshness checks before
# the write-ahead dispatch, so a target revoked (or observation superseded) while
# the approval was pending blocks the dispatch and feeds the planner a rejection —
# without creating a second approval. A blocked action is settled exactly like a
# fresh Gate rejection (status/gate_decision 'rejected', FK refs NULLed).

def test_approve_revalidates_revoked_target_blocks_dispatch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())
    apid = _approval_id(db)
    _revoke(db, "tgtA")  # operator revokes the cited target while the approval pends
    result = approvals.approve(db, approval_id=apid, now_iso=_TS, via="cli")
    assert result.kind == "action"
    # Grant is recorded (the operator did approve), but the stale action does NOT
    # dispatch: it is rejected on re-derived authority and the task resumes running.
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "approved"
    act = _action(db, commit.action_id or "")
    assert act == {"status": "rejected", "gate_decision": "rejected",
                   "gate_reason": "target_revoked"}
    # FK refs NULLed, exactly like a fresh Gate rejection.
    fk = db.query_one("SELECT observation_id, target_authorization_id FROM actions WHERE id=?",
                      (commit.action_id,))
    assert fk["observation_id"] is None and fk["target_authorization_id"] is None
    assert _state(db) == "running"
    assert _used(db) == 0  # never dispatched, no budget consumed
    # No second approval was created by revalidation.
    assert db.query_one("SELECT COUNT(*) n FROM approvals WHERE task_id='t1'")["n"] == 1
    # The rejection is visible to the planner as feedback so it can replan.
    history = recent_action_history(db, "t1", limit=10)
    rendered = " ".join(
        f"{h.action_type} {h.gate_decision} {h.gate_reason} {h.status}" for h in history)
    assert "download" in rendered and "target_revoked" in rendered and "rejected" in rendered
    assert db.readonly(audit.verify_chain).ok


def test_approve_revalidates_superseded_observation_blocks_dispatch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())  # cites obs1 (the latest at gate time)
    apid = _approval_id(db)
    # A newer observation supersedes obs1 before the operator decides.
    _obs(db, "obs2", f"{GH}/owner/repo/releases", 2, "tgtA", ("e3",))
    approvals.approve(db, approval_id=apid, now_iso=_TS)
    assert _state(db) == "running"
    assert _action(db, commit.action_id or "") == {
        "status": "rejected", "gate_decision": "rejected", "gate_reason": "stale_observation"}
    assert _used(db) == 0
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "approved"
    assert db.readonly(audit.verify_chain).ok


def test_approve_still_dispatches_when_authority_holds(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db)
    commit = _commit(db, _download())  # download always re-evaluates to approval_required
    apid = _approval_id(db)
    # Revalidation returns approval_required (the same step-6 policy still holds the
    # action) — treated as "authority holds", so it dispatches exactly once and never
    # spawns a second approval.
    approvals.approve(db, approval_id=apid, now_iso=_TS)
    assert _action(db, commit.action_id or "")["status"] == "dispatched"
    assert _state(db) == "running" and _used(db) == 1
    assert db.query_one("SELECT COUNT(*) n FROM approvals WHERE task_id='t1'")["n"] == 1
