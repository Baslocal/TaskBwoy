"""M6 approval lifecycle — durable operator approvals for gated actions and
discovered targets, with deterministic state transitions.

A pending approval blocks its task (``tasks.state='awaiting_approval'``); at most
one pending per task (``uq_approval_pending``). An operator decides via the
API/CLI:

  * **approve (kind='action')** — the gated action dispatches (write-ahead) and the
    task resumes ``running``; the planner executes it exactly once (invariant 10).
  * **approve (kind='target')** — a task-scoped ``operator_approved_discovered``
    authorization is materialized for *exactly* the requested origin/prefix, linked
    to the approval, and the task resumes ``running``; the planner then continues
    through the normal Gate.
  * **deny** — the action/target is denied, the task resumes ``running``, and the
    denied action is surfaced in the planner's action-history feedback.
  * **expire (sweep)** — a pending approval past ``expires_at`` fails the task
    ``approval_expired`` (terminal; the runner is released by the caller).

Abort / shutdown cancel a pending approval *inside* the terminal transition
(``transition_task_tx``), so this module never races a terminal task. Every change
is one SQLite transaction through the single writer and is audited. No second
lifecycle framework — only ``transition_task_tx`` and the ``actions``/``approvals``
rows, exactly as the frozen contract describes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Any

from . import audit
from .clock import utcnow_iso
from .db import Database
from .errors import ApprovalNotFound, ApprovalNotPending
from .gate import GateDecision, check_dispatch_budget, evaluate_action
from .next_action import parse_next_action
from .state import TaskState
from .tasks import transition_task_tx
from .ulid import new_ulid

# -- creation (runs inside the caller's gate-commit transaction) ----------------

def create_approval_tx(
    conn: Connection, *, approval_id: str, task_id: str, action_id: str, kind: str,
    reason: str, requested_origin: str | None, requested_prefix: str | None,
    requested_at: str, expires_at: str,
) -> None:
    """Insert a pending approval and its ``approval_requested`` audit event, inside
    the caller's transaction. The ``awaiting_approval`` action row and the task
    transition to ``awaiting_approval`` are written by the caller (gate_and_commit),
    so the whole suspension commits atomically."""
    conn.execute(
        "INSERT INTO approvals(id, task_id, action_id, kind, requested_origin, "
        "requested_prefix, reason, state, requested_at, expires_at) "
        "VALUES(?,?,?,?,?,?,?,'pending',?,?)",
        (approval_id, task_id, action_id, kind, requested_origin, requested_prefix,
         reason, requested_at, expires_at),
    )
    audit.append(conn, event_type="approval_requested", actor="gate", task_id=task_id,
                 payload={"approval_id": approval_id, "action_id": action_id, "kind": kind,
                          "reason": reason, "requested_origin": requested_origin,
                          "requested_prefix": requested_prefix, "expires_at": expires_at})


# -- views / listing ------------------------------------------------------------

@dataclass(frozen=True)
class ApprovalView:
    id: str
    task_id: str
    action_id: str
    kind: str
    reason: str
    state: str
    requested_origin: str | None
    requested_prefix: str | None
    requested_at: str
    expires_at: str
    decided_at: str | None
    decided_via: str | None
    action_type: str | None  # joined from actions for operator context

    def as_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.id, "task_id": self.task_id, "action_id": self.action_id,
            "kind": self.kind, "action_type": self.action_type, "reason": self.reason,
            "state": self.state, "requested_origin": self.requested_origin,
            "requested_prefix": self.requested_prefix, "requested_at": self.requested_at,
            "expires_at": self.expires_at, "decided_at": self.decided_at,
            "decided_via": self.decided_via,
        }


def _row_to_view(row: Any) -> ApprovalView:
    return ApprovalView(
        id=row["id"], task_id=row["task_id"], action_id=row["action_id"], kind=row["kind"],
        reason=row["reason"], state=row["state"], requested_origin=row["requested_origin"],
        requested_prefix=row["requested_prefix"], requested_at=row["requested_at"],
        expires_at=row["expires_at"], decided_at=row["decided_at"],
        decided_via=row["decided_via"], action_type=row["action_type"])


def list_approvals(
    db: Database, *, state: str = "pending", limit: int = 200,
) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT ap.*, a.action_type AS action_type FROM approvals ap "
        "JOIN actions a ON a.id = ap.action_id "
        "WHERE ap.state = ? ORDER BY ap.requested_at, ap.id LIMIT ?", (state, limit))
    return [_row_to_view(r).as_dict() for r in rows]


def pending_count(db: Database) -> int:
    row = db.query_one("SELECT COUNT(*) AS n FROM approvals WHERE state = 'pending'")
    return int(row["n"]) if row else 0


# -- decisions ------------------------------------------------------------------

@dataclass(frozen=True)
class ApproveResult:
    approval_id: str
    task_id: str
    kind: str
    action_id: str
    authorization_id: str | None = None  # kind='target': the materialized discovered auth


def _load_pending(conn: Connection, approval_id: str) -> Any:
    row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    if row is None:
        raise ApprovalNotFound(f"approval not found: {approval_id}")
    if row["state"] != "pending":
        raise ApprovalNotPending(
            f"approval {approval_id} is '{row['state']}', not pending (first decision wins)")
    return row


def _decide(conn: Connection, approval_id: str, to_state: str, now: str,
            via: str | None, note: str | None) -> bool:
    """Compare-and-set pending → ``to_state``. Returns False if it was no longer
    pending (lost the race). The single serialized writer plus ``_load_pending``
    already guarantee the first decision wins across concurrent API calls; this is
    the in-transaction guard that makes it explicit."""
    cur = conn.execute(
        "UPDATE approvals SET state = ?, decided_at = ?, decided_via = ?, decision_note = ? "
        "WHERE id = ? AND state = 'pending'", (to_state, now, via, note, approval_id))
    return cur.rowcount == 1


def _materialize_discovered_tx(
    conn: Connection, task_id: str, approval_id: str, origin: str, prefix: str, now: str,
) -> str:
    """Create exactly the approved task-scoped operator_approved_discovered
    authorization, linked to the approval. Grants only the requested origin/prefix."""
    auth_id = new_ulid()
    ordinal = int(conn.execute(
        "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM target_authorizations WHERE task_id = ?",
        (task_id,)).fetchone()["n"])
    label = f"discovered: {origin}{prefix}"
    conn.execute(
        "INSERT INTO target_authorizations(id, task_id, kind, origin, path_prefix, label, "
        "ordinal, granted_at, approval_id) "
        "VALUES(?,?,'operator_approved_discovered',?,?,?,?,?,?)",
        (auth_id, task_id, origin, prefix, label, ordinal, now, approval_id))
    audit.append(conn, event_type="target_authorized", actor="operator", task_id=task_id,
                 payload={"target_ref": auth_id, "kind": "operator_approved_discovered",
                          "origin": origin, "path_prefix": prefix, "label": label,
                          "approval_id": approval_id})
    return auth_id


def _expire_in_tx(conn: Connection, *, approval_id: str, task_id: str,
                  action_id: str, now: str) -> bool:
    """Apply the ``approval_expired`` semantics inside the caller's transaction:
    compare-and-set the approval ``pending → expired``, settle its
    ``awaiting_approval`` action ``→ expired``, audit, and terminally fail the task
    (``approval_expired``). Returns False if the approval was no longer pending (lost
    a concurrent race), writing nothing further.

    Shared by the periodic sweep (:func:`sweep_expired`) and the decision-time
    deadline guard in :func:`approve`, so a past-deadline approval expires identically
    however it is discovered. The approval and its action are moved off ``pending`` /
    ``awaiting_approval`` BEFORE the terminal transition, so ``transition_task_tx``'s
    pending-approval cancellation (which targets ``pending`` rows) does not double-act.
    """
    if not _decide(conn, approval_id, "expired", now, None, None):
        return False
    conn.execute("UPDATE actions SET status = 'expired', finished_at = ? "
                 "WHERE id = ? AND status = 'awaiting_approval'", (now, action_id))
    audit.append(conn, event_type="approval_expired", actor="system", task_id=task_id,
                 payload={"approval_id": approval_id, "action_id": action_id})
    transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED,
                       reason="approval_expired", actor="system")
    return True


def _revalidate_action(
    conn: Connection, task_id: str, action_id: str,
    *, credentials_enabled: bool = False, broker_available: bool = False,
) -> tuple[GateDecision, str] | None:
    """Re-run the Gate's authority/freshness checks for a held action at approval
    time, reconstructing it from its stored ``params_json`` proposal. Returns
    ``(decision, action_type)``, or None if the action row is missing (defensive).

    The task was suspended (``awaiting_approval``) while the operator decided, during
    which a target could have been revoked — or, in principle, an observation
    superseded. A still-valid action re-evaluates to ``allowed`` or (because the same
    step-6 policy still holds it) ``approval_required``; a ``rejected`` decision means
    the authority/freshness conditions no longer hold and the approved action must NOT
    dispatch. ``always_require`` is intentionally left at its default: it can only turn
    an otherwise-allowed action into ``approval_required``, never into ``rejected``, so
    it cannot change this outcome — and no second approval is ever created here."""
    row = conn.execute("SELECT params_json FROM actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        return None
    action = parse_next_action(json.loads(row["params_json"]))
    # Re-derive with the SAME credential context the planning-path Gate used: a
    # fill_credential must re-evaluate step 4 against the real credentials-enabled /
    # Broker-reachable facts, or it would always fail closed (credentials_unavailable)
    # and no approved credential fill could ever dispatch. These flags are supplied by
    # the caller (computed before the writer transaction, like the planner does).
    return evaluate_action(
        conn, task_id, action,
        credentials_enabled=credentials_enabled, broker_available=broker_available,
    ), action.type


def approve(db: Database, *, approval_id: str, now_iso: str | None = None,
            via: str = "api", note: str | None = None,
            credentials_enabled: bool = False, broker_available: bool = False) -> ApproveResult:
    now = now_iso or utcnow_iso()
    expired_at: str | None = None
    with db.transaction() as conn:
        row = _load_pending(conn, approval_id)
        task_id, action_id, kind = row["task_id"], row["action_id"], row["kind"]

        # Gate step-6 deadline, enforced atomically at decision time: a pending
        # approval already past expires_at expires (identical approval_expired
        # semantics to the sweep) and is never granted, even if the periodic sweep has
        # not run yet. The expiry commits with this transaction; the API then surfaces
        # 409 (no longer pending). String compare matches the sweep: both timestamps
        # are millisecond ISO-8601 'Z', so lexicographic == chronological.
        if row["expires_at"] <= now:
            _expire_in_tx(conn, approval_id=approval_id, task_id=task_id,
                          action_id=action_id, now=now)
            expired_at = str(row["expires_at"])
        else:
            if not _decide(conn, approval_id, "approved", now, via, note):
                raise ApprovalNotPending(f"approval {approval_id} already decided")
            audit.append(conn, event_type="approval_granted", actor="operator", task_id=task_id,
                         payload={"approval_id": approval_id, "kind": kind, "via": via})

            if kind == "target":
                auth_id = _materialize_discovered_tx(
                    conn, task_id, approval_id, row["requested_origin"],
                    row["requested_prefix"], now)
                conn.execute("UPDATE actions SET status = 'accepted', finished_at = ? WHERE id = ?",
                             (now, action_id))  # request_target control action acted upon
                transition_task_tx(conn, task_id=task_id, to=TaskState.RUNNING,
                                   reason="target_approved", actor="operator")
                return ApproveResult(approval_id, task_id, kind, action_id,
                                     authorization_id=auth_id)

            # kind == 'action'. Re-validate authority/freshness at approval time: a
            # target revoked (or observation superseded) while the approval was pending
            # must block the write-ahead dispatch. A still-valid action is 'allowed' or
            # 'approval_required' (only the same policy held it); a 'rejected' decision
            # means authority/freshness lapsed -> the action becomes planner feedback
            # (rejected) and the task resumes running, exactly as a fresh Gate rejection
            # would. No second approval is created.
            revalidation = _revalidate_action(
                conn, task_id, action_id,
                credentials_enabled=credentials_enabled, broker_available=broker_available)
            if revalidation is not None and not (
                    revalidation[0].allowed or revalidation[0].approval_required):
                decision, action_type = revalidation
                # Settle it exactly like a fresh Gate rejection: gate_decision/status
                # 'rejected', its stale FK refs NULLed (they may now point at a revoked
                # authorization / superseded observation), and an action_gated audit of
                # the documented shape (action id, type, target_ref, decision, reason).
                conn.execute(
                    "UPDATE actions SET status = 'rejected', gate_decision = 'rejected', "
                    "gate_reason = ?, observation_id = NULL, target_authorization_id = NULL, "
                    "finished_at = ? WHERE id = ? AND status = 'awaiting_approval'",
                    (decision.reason, now, action_id))
                audit.append(conn, event_type="action_gated", actor="gate", task_id=task_id,
                             payload={"action_id": action_id, "type": action_type,
                                      "target_ref": None, "decision": "rejected",
                                      "reason": decision.reason, "via": "approval_revalidation"})
                transition_task_tx(conn, task_id=task_id, to=TaskState.RUNNING,
                                   reason="approval_revalidation_failed", actor="gate")
                return ApproveResult(approval_id, task_id, kind, action_id)

            # Authority/freshness still hold. Validate budget, then write-ahead dispatch
            # and resume; the planner executes the now-dispatched action exactly once.
            budget_reason = check_dispatch_budget(conn, task_id, now_iso=now)
            if budget_reason is not None:
                conn.execute(
                    "UPDATE actions SET status = 'cancelled', finished_at = ? WHERE id = ?",
                    (now, action_id))
                transition_task_tx(conn, task_id=task_id, to=TaskState.FAILED,
                                   reason=budget_reason, actor="gate")
                return ApproveResult(approval_id, task_id, kind, action_id)
            updated = conn.execute(
                "UPDATE actions SET status = 'dispatched', dispatched_at = ? "
                "WHERE id = ? AND status = 'awaiting_approval'", (now, action_id)).rowcount
            if updated != 1:  # the action is no longer awaiting approval (defensive)
                raise ApprovalNotPending(f"action {action_id} is not awaiting approval")
            conn.execute(
                "UPDATE task_budgets SET used_actions = used_actions + 1 WHERE task_id = ?",
                (task_id,))
            audit.append(conn, event_type="action_dispatched", actor="gate", task_id=task_id,
                         payload={"action_id": action_id, "via": "approval"})
            transition_task_tx(conn, task_id=task_id, to=TaskState.RUNNING,
                               reason="approval_granted", actor="operator")
            return ApproveResult(approval_id, task_id, kind, action_id)
    # Reached only on the expired-deadline path: the expiry committed above, so the
    # approval is no longer pending — surface it as a 409 the same as any decided one.
    raise ApprovalNotPending(
        f"approval {approval_id} expired at {expired_at}; not granted")


def deny(db: Database, *, approval_id: str, now_iso: str | None = None,
         via: str = "api", note: str | None = None) -> str:
    """Deny the pending approval; the task returns to ``running`` with the denied
    action visible to the planner as feedback. Returns the task_id."""
    now = now_iso or utcnow_iso()
    with db.transaction() as conn:
        row = _load_pending(conn, approval_id)
        task_id, action_id, kind = row["task_id"], row["action_id"], row["kind"]
        if not _decide(conn, approval_id, "denied", now, via, note):
            raise ApprovalNotPending(f"approval {approval_id} already decided")
        conn.execute("UPDATE actions SET status = 'denied', finished_at = ? "
                     "WHERE id = ? AND status = 'awaiting_approval'", (now, action_id))
        audit.append(conn, event_type="approval_denied", actor="operator", task_id=task_id,
                     payload={"approval_id": approval_id, "kind": kind, "via": via, "note": note})
        transition_task_tx(conn, task_id=task_id, to=TaskState.RUNNING,
                           reason="approval_denied", actor="operator")
        return str(task_id)


def sweep_expired(db: Database, *, now_iso: str | None = None) -> list[str]:
    """Fail every task whose pending approval is past ``expires_at`` with
    ``approval_expired`` (terminal). Each task is handled in its own transaction so
    one failure does not block the rest. Returns the task_ids failed, so the caller
    (the planner loop) can release their runners."""
    now = now_iso or utcnow_iso()
    due = db.query_all(
        "SELECT id, task_id, action_id FROM approvals WHERE state = 'pending' AND expires_at <= ?",
        (now,))
    failed: list[str] = []
    for r in due:
        with db.transaction() as conn:
            expired = _expire_in_tx(conn, approval_id=r["id"], task_id=r["task_id"],
                                    action_id=r["action_id"], now=now)
        if expired:  # False = decided concurrently (approved/denied/cancelled); skip
            failed.append(r["task_id"])
    return failed
