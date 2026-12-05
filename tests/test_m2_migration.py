"""M2 migration: fresh apply, upgrade from M1, checksum stability, backup."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from conftest import REAL_MIGRATIONS

from app.db import Database
from app.migrations import run_migrations

M2_TABLES = {"tasks", "task_budgets", "target_authorizations", "audit_events", "audit_chain_head"}


def _tables(db: Database) -> set[str]:
    return {r[0] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}


def test_fresh_applies_0001_and_0002(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "fresh.db"), busy_timeout_ms=5000)
    db.open()
    result = run_migrations(db, REAL_MIGRATIONS)
    assert result.applied == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert result.schema_version == 10
    assert result.backup_path is None  # fresh DB, no backup
    assert _tables(db) >= M2_TABLES
    head = db.query_one("SELECT last_event_id, last_hash FROM audit_chain_head")
    assert head is not None and head["last_event_id"] == 0 and head["last_hash"] == "0" * 64


def test_upgrade_from_m1_database(tmp_path: Path) -> None:
    only1 = tmp_path / "m1only"
    only1.mkdir()
    shutil.copy(REAL_MIGRATIONS / "0001_foundation.sql", only1)
    db = Database(str(tmp_path / "up.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, only1)  # M1 state
    assert "tasks" not in _tables(db)
    result = run_migrations(db, REAL_MIGRATIONS)  # upgrade to 0002
    assert result.applied == [2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert result.backup_path is not None  # non-empty DB backed up before migrating
    assert Path(result.backup_path).name.startswith("pre-0002-")
    assert _tables(db) >= M2_TABLES


def test_0001_checksum_unchanged(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "c.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    stored = db.query_one("SELECT checksum FROM schema_migrations WHERE version = 1")
    on_disk = hashlib.sha256((REAL_MIGRATIONS / "0001_foundation.sql").read_bytes()).hexdigest()
    assert stored is not None and stored["checksum"] == on_disk
    # Re-running is a no-op (checksum enforcement still passes).
    assert run_migrations(db, REAL_MIGRATIONS).applied == []
