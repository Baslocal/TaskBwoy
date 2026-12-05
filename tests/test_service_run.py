"""Service-run bookkeeping and unclean-previous-run detection."""

from __future__ import annotations

from pathlib import Path

from conftest import REAL_MIGRATIONS

from app.db import Database
from app.migrations import run_migrations
from app.service_run import mark_clean_stop, mark_ready, start_run


def _open_migrated(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "taskbwoy.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def test_first_run_has_no_previous(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    run = start_run(db, "0.1.0")
    assert run.previous_run_unclean is False
    assert run.previous_run_id is None
    row = db.query_one(
        "SELECT version, ready_at, clean_stop_at FROM service_runs WHERE id=?", (run.id,)
    )
    assert row is not None
    assert row["version"] == "0.1.0"
    assert row["ready_at"] is None
    assert row["clean_stop_at"] is None


def test_clean_stop_then_next_run_is_not_flagged(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    first = start_run(db, "0.1.0")
    mark_ready(db, first.id)
    assert mark_clean_stop(db, first.id) is True
    second = start_run(db, "0.1.0")
    assert second.previous_run_unclean is False


def test_unclean_previous_run_detected(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    first = start_run(db, "0.1.0")
    mark_ready(db, first.id)
    # Simulate a crash: no clean stop recorded. Next start must detect it.
    second = start_run(db, "0.1.0")
    assert second.previous_run_unclean is True
    assert second.previous_run_id == first.id
    first_row = db.query_one("SELECT unclean_detected_at FROM service_runs WHERE id=?", (first.id,))
    assert first_row is not None and first_row["unclean_detected_at"] is not None


def test_current_run_never_flags_itself(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    run = start_run(db, "0.1.0")
    row = db.query_one("SELECT unclean_detected_at FROM service_runs WHERE id=?", (run.id,))
    assert row is not None and row["unclean_detected_at"] is None


def test_mark_clean_stop_is_idempotent(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    run = start_run(db, "0.1.0")
    assert mark_clean_stop(db, run.id) is True
    assert mark_clean_stop(db, run.id) is False  # second call writes nothing


def test_only_one_run_flagged_when_multiple_unclean(tmp_path: Path) -> None:
    db = _open_migrated(tmp_path)
    start_run(db, "0.1.0")  # unclean
    start_run(db, "0.1.0")  # unclean (flags the first)
    third = start_run(db, "0.1.0")  # flags the second
    assert third.previous_run_unclean is True
    flagged = db.query_all("SELECT id FROM service_runs WHERE unclean_detected_at IS NOT NULL")
    assert len(flagged) == 2
