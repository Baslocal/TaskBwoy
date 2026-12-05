"""Service-run bookkeeping: just enough durable state to know when a Coordinator
process started, which run is current, whether it stopped cleanly, and whether a
previous run ended uncleanly.

This is not an audit log, event store, task history, or generic lifecycle-event
framework.
"""

from __future__ import annotations

from dataclasses import dataclass

from .clock import utcnow_iso
from .db import Database
from .ulid import new_ulid


@dataclass(frozen=True)
class ServiceRun:
    id: str
    started_at: str
    previous_run_unclean: bool
    previous_run_id: str | None


def start_run(db: Database, app_version: str) -> ServiceRun:
    """Record a new run and flag any earlier run that never recorded a clean stop.

    A prior run with neither ``clean_stop_at`` nor ``unclean_detected_at`` ended
    uncleanly (crash, SIGKILL, or power loss). We stamp those before inserting
    the current run, so the current run never flags itself.
    """
    now = utcnow_iso()
    run_id = new_ulid()
    with db.transaction() as conn:
        unfinished = conn.execute(
            "SELECT id FROM service_runs "
            "WHERE clean_stop_at IS NULL AND unclean_detected_at IS NULL "
            "ORDER BY started_at DESC, id DESC"
        ).fetchall()
        if unfinished:
            conn.execute(
                "UPDATE service_runs SET unclean_detected_at = ? "
                "WHERE clean_stop_at IS NULL AND unclean_detected_at IS NULL",
                (now,),
            )
        conn.execute(
            "INSERT INTO service_runs(id, version, started_at) VALUES (?, ?, ?)",
            (run_id, app_version, now),
        )
    previous_id = str(unfinished[0]["id"]) if unfinished else None
    return ServiceRun(
        id=run_id,
        started_at=now,
        previous_run_unclean=bool(unfinished),
        previous_run_id=previous_id,
    )


def mark_ready(db: Database, run_id: str) -> None:
    db.execute("UPDATE service_runs SET ready_at = ? WHERE id = ?", (utcnow_iso(), run_id))


def mark_clean_stop(db: Database, run_id: str) -> bool:
    """Record a clean stop. Idempotent: a repeated call writes nothing and
    returns ``False``."""
    changed = db.execute(
        "UPDATE service_runs SET clean_stop_at = ? WHERE id = ? AND clean_stop_at IS NULL",
        (utcnow_iso(), run_id),
    )
    return changed > 0
