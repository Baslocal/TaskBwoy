"""M3 migration (0003): fresh, M2→M3 upgrade, backup, checksums, constraints."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def test_fresh_applies_all_three(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert r.applied == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert r.schema_version == 10
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='runner_sessions'") is not None


def test_upgrade_from_m2(tmp_path: Path) -> None:
    only12 = tmp_path / "m2"
    only12.mkdir()
    for fn in ("0001_foundation.sql", "0002_task_state_core.sql"):
        shutil.copy(REAL_MIGRATIONS / fn, only12)
    db = _open(tmp_path, "up.db")
    run_migrations(db, only12)  # M2 state
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='runner_sessions'") is None
    r = run_migrations(db, REAL_MIGRATIONS)
    assert r.applied == [3, 4, 5, 6, 7, 8, 9, 10]
    assert r.backup_path is not None and Path(r.backup_path).name.startswith("pre-0003-")
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='runner_sessions'") is not None


def test_prior_checksums_unchanged(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    for ver, fn in ((1, "0001_foundation.sql"), (2, "0002_task_state_core.sql")):
        stored = db.query_one("SELECT checksum FROM schema_migrations WHERE version=?", (ver,))
        on_disk = hashlib.sha256((REAL_MIGRATIONS / fn).read_bytes()).hexdigest()
        assert stored is not None and stored["checksum"] == on_disk
    assert run_migrations(db, REAL_MIGRATIONS).applied == []  # idempotent


def test_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = tmp_path / "m"
    mdir.mkdir()
    for fn in ("0001_foundation.sql", "0002_task_state_core.sql", "0003_runner_lifecycle.sql"):
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0003_runner_lifecycle.sql").write_text(
        (mdir / "0003_runner_lifecycle.sql").read_text() + "\n-- drift\n", encoding="utf-8"
    )
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def _seed_task(db: Database) -> None:
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at) VALUES('t','queued',0,'t','i','api','k',"
        "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )


def test_one_open_runner_per_task(tmp_path: Path) -> None:
    import sqlite3
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    _seed_task(db)
    db.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
               "VALUES('r1','t','tb-r1','x')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                   "VALUES('r2','t','tb-r2','x')")


def test_ended_reason_integrity(tmp_path: Path) -> None:
    import sqlite3
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    _seed_task(db)
    db.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
               "VALUES('r1','t','tb-r1','x')")
    with pytest.raises(sqlite3.IntegrityError):  # ended_at without exit_reason
        db.execute("UPDATE runner_sessions SET ended_at='y' WHERE id='r1'")
