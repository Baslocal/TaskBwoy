"""M9 operational lockdown — the durable emergency-stop flag.

Lockdown is a single durable boolean in ``system_state`` (seeded by migration
0009), so it is authoritative and survives restarts with no in-memory state to
reconcile: the dispatcher and intake read it directly from the database. Setting
it audits ``lockdown_entered`` / ``lockdown_exited`` (payload: reason) on a real
transition, in the same transaction as the flag write (docs/03 § Consequential
event types). Stopping running work and unlock-time token re-verification are
done by the callers (the system routes), not here — this module owns only the
durable flag and its audit.
"""

from __future__ import annotations

from . import audit
from .clock import utcnow_iso
from .db import Database


def is_locked(db: Database) -> bool:
    """Read the durable lockdown flag. Absent row (pre-0009) reads as unlocked."""
    row = db.query_one("SELECT lockdown FROM system_state WHERE id = 1")
    return bool(row["lockdown"]) if row is not None else False


def set_lockdown(db: Database, *, locked: bool, reason: str | None, actor: str) -> bool:
    """Set the lockdown flag, auditing the transition. Returns True iff it changed.

    No-op (returns False, no audit) when already in the requested state, so entry
    and exit are idempotent and never emit a duplicate ``lockdown_entered`` /
    ``lockdown_exited`` event.
    """
    if actor not in ("operator", "system"):
        raise ValueError(f"invalid lockdown actor: {actor}")
    now = utcnow_iso()
    with db.transaction() as conn:
        row = conn.execute("SELECT lockdown FROM system_state WHERE id = 1").fetchone()
        current = bool(row[0]) if row is not None else False
        if current == locked:
            return False
        if row is None:
            conn.execute(
                "INSERT INTO system_state (id, lockdown, lockdown_changed_at, lockdown_reason) "
                "VALUES (1, ?, ?, ?)",
                (1 if locked else 0, now, reason),
            )
        else:
            conn.execute(
                "UPDATE system_state SET lockdown = ?, lockdown_changed_at = ?, "
                "lockdown_reason = ? WHERE id = 1",
                (1 if locked else 0, now, reason),
            )
        audit.append(
            conn,
            event_type="lockdown_entered" if locked else "lockdown_exited",
            actor=actor,
            payload={"reason": reason},
        )
    return True


def lockdown_status(db: Database) -> dict[str, object]:
    """Lockdown state for the Health / Lockdown surfaces."""
    row = db.query_one(
        "SELECT lockdown, lockdown_changed_at, lockdown_reason FROM system_state WHERE id = 1"
    )
    if row is None:
        return {"active": False, "changed_at": None, "reason": None}
    return {
        "active": bool(row["lockdown"]),
        "changed_at": row["lockdown_changed_at"],
        "reason": row["lockdown_reason"],
    }
