"""M5 action persistence — the durable transactions behind the planner loop.

The Gate re-check and the write-ahead dispatch commit are ONE transaction
(:func:`gate_and_commit`): authority is re-derived against the live
authorizations at the instant the ``dispatched`` row is written, so a revoke that
lands first wins. Dispatch is write-ahead — the ``allowed`` action with
``status='dispatched'`` and its audit events commit BEFORE the executor is
contacted, so a crash after commit recovers the action as ``outcome_unknown`` and
never re-dispatches it (invariant 11 / A6). Every function couples its row writes
with their audit events (and, where a task ends, its state transition).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from . import approvals, audit
from .clock import utcnow_iso
from .db import Database
from .gate import GateDecision, SkillRaise, check_dispatch_budget, evaluate_action
from .next_action import AnyNextAction, FinishAction, GiveUpAction
from .observations import SanitizedObservation, insert_observation_tx
from .state import TaskState, is_terminal
from .tasks import transition_task_tx
from .ulid import new_ulid

if TYPE_CHECKING:
    from .broker_client import BrokerClient

# Bounded completion-verification rejections before the task fails (02 § Completion
# Verifier: "default 2").
MAX_VERIFICATION_REJECTIONS = 2


@dataclass(frozen=True)
class GateCommit:
    """Result of the atomic gate+commit. ``kind`` tells the loop what to do next:
    'rejected' (feedback, keep running), 'give_up'/'budget_failed' (terminal),
    'finish' (run verification on action_id), 'dispatched' (execute action_id)."""

    kind: str
    action_id: str | None
    decision: GateDecision | None
    reason: str | None = None


def _next_seq(conn: Connection, task_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM actions WHERE task_id = ?", (task_id,)
    ).fetchone()
    return int(row["n"])


def _params_json(action: AnyNextAction) -> str:
    return json.dumps(action.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False)


def executor_action(action: AnyNextAction) -> dict[str, object]:
    """The dict sent over the UDS: the action type plus its executor-relevant
    fields, with Coordinator-only fields stripped. The executor resolves
    ``element`` to its own locator."""
    data: dict[str, object] = action.model_dump(mode="json", exclude_none=True)
    for coordinator_only in ("note", "target_ref", "observation_id"):
        data.pop(coordinator_only, None)
    return data


def _audit_gated(conn: Connection, task_id: str, action_id: str, action_type: str,
                 decision: str, reason: str | None, target_ref: str | None) -> None:
    audit.append(conn, event_type="action_gated", actor="gate", task_id=task_id,
                 payload={"action_id": action_id, "type": action_type, "target_ref": target_ref,
                          "decision": decision, "reason": reason})


def _plus_seconds(now_iso: str, seconds: int) -> str:
    cleaned = now_iso[:-1] + "+00:00" if now_iso.endswith("Z") else now_iso
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    out = (dt + timedelta(seconds=seconds)).astimezone(UTC)
    return out.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def gate_and_commit(
    db: Database, *, task_id: str, action: AnyNextAction, planner_call_id: str, now_iso: str,
    always_require: frozenset[str] = frozenset(), approval_timeout_sec: int = 900,
    skill_raise: SkillRaise | None = None,
    credentials_enabled: bool = False, broker_available: bool = False,
) -> GateCommit:
    """Evaluate the Gate and commit the resulting action row(s) in ONE transaction.

    M6: when the Gate holds an action for approval (step 6, A4) or the planner emits
    ``request_target``, this writes the ``awaiting_approval`` action row, the pending
    ``approvals`` row, and the ``running → awaiting_approval`` task transition in the
    same transaction, and returns ``kind='awaiting_approval'``."""
    action_id = new_ulid()
    with db.transaction() as conn:
        # Step 2, enforced authoritatively INSIDE the writer transaction that also
        # writes the dispatch intent: the task must still be 'running' and have no
        # in-flight action. The single serialized writer means an abort that
        # committed before this txn is already visible here, so an action proposed
        # before an abort can never dispatch after the abort commits.
        state_row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if state_row is None or state_row["state"] != TaskState.RUNNING.value:
            return GateCommit("task_not_running", None, None,
                              reason=(state_row["state"] if state_row else "missing"))
        inflight = conn.execute(
            "SELECT 1 FROM actions WHERE task_id = ? AND status IN "
            "('dispatched','awaiting_approval') LIMIT 1", (task_id,)).fetchone()
        if inflight is not None:
            return GateCommit("in_flight", None, None, reason="in_flight_action")
        decision = evaluate_action(conn, task_id, action, always_require=always_require,
                                   skill_raise=skill_raise,
                                   credentials_enabled=credentials_enabled,
                                   broker_available=broker_available)
        seq = _next_seq(conn, task_id)

        if decision.approval_required:
            # Gate step 6 / request_target: suspend the task on a durable approval.
            # The awaiting_approval action holds the single in-flight slot; the
            # approval row + the task transition commit in this same transaction.
            approval_id = new_ulid()
            expires_at = _plus_seconds(now_iso, approval_timeout_sec)
            conn.execute(
                "INSERT INTO actions(id, task_id, seq, planner_call_id, observation_id, "
                "action_type, params_json, target_authorization_id, credential_ref_id, "
                "gate_decision, gate_reason, status, proposed_at) VALUES(?,?,?,?,?,?,?,?,?,"
                "'approval_required',?,'awaiting_approval',?)",
                (action_id, task_id, seq, planner_call_id, decision.observation_id, action.type,
                 _params_json(action), decision.target_authorization_id,
                 decision.credential_ref_id, decision.reason, now_iso),
            )
            approvals.create_approval_tx(
                conn, approval_id=approval_id, task_id=task_id, action_id=action_id,
                kind=decision.approval_kind or "action",
                reason=decision.reason or "approval_required",
                requested_origin=decision.requested_origin,
                requested_prefix=decision.requested_prefix,
                requested_at=now_iso, expires_at=expires_at)
            _audit_gated(conn, task_id, action_id, action.type, "approval_required",
                         decision.reason, decision.target_authorization_id)
            transition_task_tx(conn, task_id=task_id, to=TaskState.AWAITING_APPROVAL,
                               reason="approval_required", actor="gate")
            return GateCommit("awaiting_approval", action_id, decision, reason=decision.reason)

        if not decision.allowed:
            # Rejection feedback: no dispatch, no budget consumption. Cited refs may
            # be foreign/stale, so FK columns are NULL; the proposal is in params_json.
            conn.execute(
                "INSERT INTO actions(id, task_id, seq, planner_call_id, observation_id, "
                "action_type, params_json, target_authorization_id, gate_decision, gate_reason, "
                "status, proposed_at) VALUES(?,?,?,?,NULL,?,?,NULL,'rejected',?,'rejected',?)",
                (action_id, task_id, seq, planner_call_id, action.type, _params_json(action),
                 decision.reason, now_iso),
            )
            _audit_gated(conn, task_id, action_id, action.type, "rejected", decision.reason, None)
            return GateCommit("rejected", action_id, decision)

        if isinstance(action, GiveUpAction):
            conn.execute(
                "INSERT INTO actions(id, task_id, seq, planner_call_id, observation_id, "
                "action_type, params_json, target_authorization_id, gate_decision, gate_reason, "
                "status, proposed_at, finished_at) VALUES(?,?,?,?,NULL,'give_up',?,NULL,'allowed',"
                "NULL,'accepted',?,?)",
                (action_id, task_id, seq, planner_call_id, _params_json(action), now_iso, now_iso),
            )
            _audit_gated(conn, task_id, action_id, "give_up", "allowed", None, None)
            transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED, reason="give_up",
                               actor="planner", extra_payload={"detail": action.reason[:200]})
            return GateCommit("give_up", action_id, decision)

        if isinstance(action, FinishAction):
            # finish occupies the single in-flight slot while verification runs.
            conn.execute(
                "INSERT INTO actions(id, task_id, seq, planner_call_id, observation_id, "
                "action_type, params_json, target_authorization_id, gate_decision, gate_reason, "
                "status, proposed_at, dispatched_at) VALUES(?,?,?,?,NULL,'finish',?,NULL,'allowed',"
                "NULL,'dispatched',?,?)",
                (action_id, task_id, seq, planner_call_id, _params_json(action), now_iso, now_iso),
            )
            _audit_gated(conn, task_id, action_id, "finish", "allowed", None, None)
            return GateCommit("finish", action_id, decision)

        # Browser action: apply the terminal step-5 budget check on the allowed path.
        budget_reason = check_dispatch_budget(conn, task_id, now_iso=now_iso)
        if budget_reason is not None:
            transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED, reason=budget_reason,
                               actor="gate")
            return GateCommit("budget_failed", None, decision, reason=budget_reason)

        # Write-ahead dispatch: commit before the executor is contacted.
        conn.execute(
            "INSERT INTO actions(id, task_id, seq, planner_call_id, observation_id, action_type, "
            "params_json, target_authorization_id, credential_ref_id, gate_decision, gate_reason, "
            "status, proposed_at, dispatched_at) VALUES(?,?,?,?,?,?,?,?,?,'allowed',NULL,"
            "'dispatched',?,?)",
            (action_id, task_id, seq, planner_call_id, decision.observation_id, action.type,
             _params_json(action), decision.target_authorization_id, decision.credential_ref_id,
             now_iso, now_iso),
        )
        conn.execute("UPDATE task_budgets SET used_actions = used_actions + 1 WHERE task_id = ?",
                     (task_id,))
        _audit_gated(conn, task_id, action_id, action.type, "allowed", None,
                     decision.target_authorization_id)
        audit.append(conn, event_type="action_dispatched", actor="gate", task_id=task_id,
                     payload={"action_id": action_id})
        return GateCommit("dispatched", action_id, decision)


def record_action_result(
    db: Database, *, obs_id: str | None = None, action_id: str, task_id: str,
    runner_session_id: str, status: str, sanitized: SanitizedObservation,
    element_href_urls: list[str | None] | None, cited_target_ref: str | None,
    screenshot_path: str | None, final_url: str | None,
) -> str | None:
    """Settle a dispatched action AND store its resulting observation (action_id +
    obs_seq, authority re-derived) in ONE transaction. Returns the observation id,
    or ``None`` if the result was NOT applied (late-result race).

    Guards (late-result race): the settlement is dropped if the action is no longer
    ``dispatched`` (already reconciled to outcome_unknown / settled), and no fresh
    observation is stored nor a successful status applied if the task is no longer
    ``running`` (a concurrent abort / runner-loss). In the terminal-task case the
    action is settled ``outcome_unknown`` (its result is moot), never a late success."""
    obs_id = obs_id or new_ulid()
    now = utcnow_iso()
    with db.transaction() as conn:
        act = conn.execute("SELECT status FROM actions WHERE id = ?", (action_id,)).fetchone()
        if act is None or act["status"] != "dispatched":
            return None  # late result for an already-settled / outcome_unknown action: drop it
        task = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None or task["state"] != TaskState.RUNNING.value:
            # Task went terminal while this action was in flight: the result is moot.
            # Settle outcome_unknown, store NO fresh observation on a terminal task.
            conn.execute("UPDATE actions SET status = 'outcome_unknown', finished_at = ? "
                         "WHERE id = ? AND status = 'dispatched'", (now, action_id))
            audit.append(conn, event_type="action_finished", actor="executor", task_id=task_id,
                         payload={"action_id": action_id, "status": "outcome_unknown",
                                  "final_url": None})
            return None
        insert_observation_tx(
            conn, obs_id=obs_id, task_id=task_id, runner_session_id=runner_session_id,
            sanitized=sanitized, element_href_urls=element_href_urls,
            cited_target_ref=cited_target_ref, screenshot_path=screenshot_path,
            action_id=action_id,
        )
        conn.execute(
            "UPDATE actions SET status = ?, finished_at = ?, result_json = ? "
            "WHERE id = ? AND status = 'dispatched'",
            (status, now, json.dumps({"final_url": final_url, "observation_id": obs_id},
                                     separators=(",", ":")), action_id),
        )
        audit.append(conn, event_type="action_finished", actor="executor", task_id=task_id,
                     payload={"action_id": action_id, "status": status, "final_url": final_url})
    return obs_id


def settle_action_and_fail_task(
    db: Database, *, action_id: str, task_id: str, running_action_status: str,
    fail_reason: str, final_url: str | None = None, error_code: str | None = None,
) -> str:
    """Atomically settle a dispatched action as terminal AND, while the task is still
    ``running``, fail it closed — the action-status change, the running → failed task
    transition, and both audit events commit in ONE transaction. This closes the
    window in which a crash between two separate transactions could leave the action
    settled but the task still ``running`` (a stale-observation replan / a silently
    stranded running task) or the task failed while its action was still ``dispatched``.

    Returns:
      ``'dropped'``          — the action is no longer ``dispatched`` (a late-result
                               race); nothing is written.
      ``'task_failed'``      — the task was ``running``: the action is settled to
                               ``running_action_status`` and the task transitions
                               running → failed (``fail_reason``).
      ``'outcome_unknown'``  — the task was already terminal: the action is settled
                               ``outcome_unknown`` (its result is moot); no transition.

    Never swallows a persistence error: if the writer cannot commit the whole unit,
    the exception propagates (nothing commits) and the caller decides the fail-closed
    response. The caller must not treat a raised error as a completed reconciliation."""
    now = utcnow_iso()
    result_json = (
        json.dumps({"final_url": final_url, "error_code": error_code}, separators=(",", ":"))
        if (final_url is not None or error_code is not None) else None
    )
    with db.transaction() as conn:
        act = conn.execute("SELECT status FROM actions WHERE id = ?", (action_id,)).fetchone()
        if act is None or act["status"] != "dispatched":
            return "dropped"
        task = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        running = task is not None and task["state"] == TaskState.RUNNING.value
        status = running_action_status if running else "outcome_unknown"
        conn.execute(
            "UPDATE actions SET status = ?, finished_at = ?, result_json = ? "
            "WHERE id = ? AND status = 'dispatched'",
            (status, now, result_json, action_id),
        )
        audit.append(conn, event_type="action_finished", actor="executor", task_id=task_id,
                     payload={"action_id": action_id, "status": status, "final_url": final_url})
        if not running:
            return "outcome_unknown"
        # Same transaction: fail the task closed (its own task_state_changed audit).
        transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED, reason=fail_reason,
                           actor="system")
        return "task_failed"


def _settle_finish_if_task_terminal(
    conn: Connection, task_id: str, finish_action_id: str, now: str
) -> bool:
    """If the owning task is no longer ``running`` (e.g. an operator abort committed
    while the verifier model call was in flight), the verification result is moot:
    settle the in-flight finish action to ``outcome_unknown`` (no task transition, no
    completion_checks row) and return True. Returns False when the task is still
    ``running`` so the caller records the verdict normally.

    This gives the finish action an in-process path to terminal under a concurrent
    abort, mirroring the terminal-task branch of the browser-action settlement paths;
    without it the caller's ``transition_task_tx`` would raise ``IllegalTransition`` on
    the already-terminal task and roll the whole unit back, leaving the finish action
    permanently ``dispatched`` until next-boot recovery."""
    task = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is not None and task["state"] == TaskState.RUNNING.value:
        return False
    conn.execute(
        "UPDATE actions SET status = 'outcome_unknown', finished_at = ? "
        "WHERE id = ? AND status = 'dispatched'",
        (now, finish_action_id),
    )
    audit.append(conn, event_type="action_finished", actor="verifier", task_id=task_id,
                 payload={"action_id": finish_action_id, "status": "outcome_unknown",
                          "final_url": None})
    return True


def record_completion_accepted(
    db: Database, *, task_id: str, finish_action_id: str, verifier_call_id: str | None,
    result_json: str, reason: str,
) -> None:
    """Accept completion in ONE transaction: completion_checks + finish → accepted +
    task result + running → completed, with audit. If the task went terminal while the
    verifier call was in flight (concurrent abort), the verdict is moot — the finish is
    settled outcome_unknown and nothing is completed."""
    now = utcnow_iso()
    with db.transaction() as conn:
        if _settle_finish_if_task_terminal(conn, task_id, finish_action_id, now):
            return
        conn.execute(
            "INSERT INTO completion_checks(id, task_id, finish_action_id, verifier_call_id, "
            "verdict, reason, created_at) VALUES(?,?,?,?,'accepted',?,?)",
            (new_ulid(), task_id, finish_action_id, verifier_call_id, reason, now),
        )
        conn.execute("UPDATE actions SET status = 'accepted', finished_at = ? WHERE id = ?",
                     (now, finish_action_id))
        conn.execute("UPDATE tasks SET result_json = ? WHERE id = ?", (result_json, task_id))
        audit.append(conn, event_type="completion_checked", actor="verifier", task_id=task_id,
                     payload={"verdict": "accepted", "reason": reason})
        transition_task_tx(conn, task_id=task_id, to=TaskState.COMPLETED, reason="completed",
                           actor="verifier")


def record_completion_rejected(
    db: Database, *, task_id: str, finish_action_id: str, verifier_call_id: str | None,
    reason: str,
) -> int:
    """Record a rejected completion; return the task's total rejected count. The
    finish action is marked accepted (acted upon); the task stays running for
    bounded re-planning unless the caller then fails it. If the task went terminal
    while the verifier call was in flight (concurrent abort), the verdict is moot:
    the finish is settled outcome_unknown, no completion_checks/audit verdict is
    written, and 0 is returned so the caller does not then fail an already-terminal
    task (mirrors record_completion_accepted / fail_during_verification)."""
    now = utcnow_iso()
    with db.transaction() as conn:
        if _settle_finish_if_task_terminal(conn, task_id, finish_action_id, now):
            return 0
        conn.execute(
            "INSERT INTO completion_checks(id, task_id, finish_action_id, verifier_call_id, "
            "verdict, reason, created_at) VALUES(?,?,?,?,'rejected',?,?)",
            (new_ulid(), task_id, finish_action_id, verifier_call_id, reason, now),
        )
        conn.execute("UPDATE actions SET status = 'accepted', finished_at = ? WHERE id = ?",
                     (now, finish_action_id))
        audit.append(conn, event_type="completion_checked", actor="verifier", task_id=task_id,
                     payload={"verdict": "rejected", "reason": reason})
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM completion_checks "
            "WHERE task_id = ? AND verdict = 'rejected'",
            (task_id,),
        ).fetchone()["n"]
    return int(count)


def fail_during_verification(
    db: Database, *, task_id: str, finish_action_id: str, reason: str,
) -> None:
    """Verification could not complete (verifier model budget/unavailable): free the
    in-flight finish (→ accepted) and fail the task, in ONE transaction. Never marks
    the task completed without an accepted verdict. If the task went terminal while the
    verifier call was in flight (concurrent abort), the finish is settled
    outcome_unknown and no transition is forced."""
    now = utcnow_iso()
    with db.transaction() as conn:
        if _settle_finish_if_task_terminal(conn, task_id, finish_action_id, now):
            return
        conn.execute(
            "UPDATE actions SET status = 'accepted', finished_at = ? "
            "WHERE id = ? AND status = 'dispatched'",
            (now, finish_action_id),
        )
        transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED, reason=reason,
                           actor="verifier")


def mark_outcome_unknown(db: Database, *, task_id: str, action_id: str) -> bool:
    """A dispatched action whose outcome is unknown becomes ``outcome_unknown`` and
    is never retried. Idempotent (only flips a still-dispatched row)."""
    now = utcnow_iso()
    with db.transaction() as conn:
        cur = conn.execute(
            "UPDATE actions SET status = 'outcome_unknown', finished_at = ? "
            "WHERE id = ? AND status = 'dispatched'",
            (now, action_id),
        )
        if cur.rowcount == 1:
            audit.append(conn, event_type="action_finished", actor="executor", task_id=task_id,
                         payload={"action_id": action_id, "status": "outcome_unknown",
                                  "final_url": None})
        return cur.rowcount == 1


def recover_interrupted(db: Database) -> tuple[int, int]:
    """Startup (A6) reconciliation of M5 durable state: every ``dispatched`` action
    → ``outcome_unknown`` (never re-dispatched) and every unsettled ``reserved``
    model call → ``outcome_unknown``. Idempotent — a clean stop leaves neither, so
    this matches nothing. The task-abort of the owning tasks is handled separately
    by the runner reconciliation (A6). Returns (actions, model_calls) reconciled."""
    now = utcnow_iso()
    with db.transaction() as conn:
        dispatched = conn.execute(
            "SELECT id, task_id FROM actions WHERE status = 'dispatched'").fetchall()
        for row in dispatched:
            conn.execute(
                "UPDATE actions SET status = 'outcome_unknown', finished_at = ? WHERE id = ?",
                (now, row["id"]))
            audit.append(conn, event_type="action_finished", actor="executor",
                         task_id=row["task_id"],
                         payload={"action_id": row["id"], "status": "outcome_unknown",
                                  "final_url": None})
        calls = conn.execute(
            "UPDATE model_calls SET outcome = 'outcome_unknown', settled_at = ? "
            "WHERE outcome = 'reserved'",
            (now,)).rowcount
    return len(dispatched), int(calls)


def recover_open_grants(db: Database, broker: BrokerClient | None = None) -> tuple[int, int]:
    """Startup (A6) reconciliation of M8 credential grants. Every open
    ``credential_grants`` row (outcome NULL) is stale after a restart and must become
    non-redeemable. Because the Broker is a SEPARATE process that may still be running
    when only the Coordinator restarts, marking the durable row ``revoked`` is NOT
    enough — the Broker's in-memory grant could still be redeemed until expiry. So we
    ask the Broker to revoke each affected session's grants, and only settle the
    durable rows for sessions the Broker CONFIRMS (a successful control call — whether
    it revoked live grants or found none because the Broker itself restarted, both of
    which make the grant unredeemable). A session whose Broker call FAILS is left open
    (not falsely reported revoked); credential use already fails closed while the
    Broker is unreachable (Gate step 4). With no Broker configured the grant cannot be
    redeemed anywhere, so it is settled directly. Broker I/O happens OUTSIDE the SQLite
    writer transaction. Idempotent. Returns ``(settled, unresolved)``; a pre-M8
    database (no table) is ``(0, 0)``."""
    import sqlite3

    from .broker_client import BrokerError, BrokerUnavailableError
    try:
        rows = db.query_all(
            "SELECT g.id, g.target_origin, g.runner_session_id, c.name, a.task_id "
            "FROM credential_grants g JOIN credential_refs c ON c.id = g.credential_ref_id "
            "JOIN actions a ON a.id = g.action_id WHERE g.outcome IS NULL")
    except sqlite3.OperationalError:
        return (0, 0)  # tables absent (pre-M8 schema)
    if not rows:
        return (0, 0)
    by_session: dict[str, list[Any]] = {}
    for r in rows:
        by_session.setdefault(str(r["runner_session_id"]), []).append(r)
    settled = unresolved = 0
    now = utcnow_iso()
    for session_id, grants in by_session.items():
        if broker is None:
            confirmed = True  # no Broker exists -> grant is redeemable nowhere
        else:
            try:
                broker.revoke_grants(session_id)  # idempotent; outside any writer txn
                confirmed = True
            except (BrokerUnavailableError, BrokerError):
                confirmed = False
        if not confirmed:
            unresolved += len(grants)
            continue
        with db.transaction() as conn:
            for r in grants:
                if conn.execute(
                    "UPDATE credential_grants SET outcome = 'revoked', finished_at = ? "
                    "WHERE id = ? AND outcome IS NULL", (now, r["id"])).rowcount:
                    audit.append(conn, event_type="credential_grant_finished", actor="system",
                                 task_id=r["task_id"],
                                 payload={"grant_id": r["id"], "credential": r["name"],
                                          "origin": r["target_origin"], "outcome": "revoked"})
                    settled += 1
    return (settled, unresolved)


def fail_task(db: Database, *, task_id: str, reason: str, actor: str = "system") -> bool:
    """Terminally fail a task, tolerating a concurrent terminal transition (e.g. the
    runner monitor already failed it). Returns True if this call transitioned."""
    with db.transaction() as conn:
        row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None or is_terminal(TaskState(row["state"])):
            return False
        transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED, reason=reason, actor=actor)
    return True
