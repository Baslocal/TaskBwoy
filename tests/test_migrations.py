"""Migration engine behavior."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import discover, run_migrations

FOUNDATION = (REAL_MIGRATIONS / "0001_foundation.sql").read_text(encoding="utf-8")


def _open(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "taskbwoy.db"), busy_timeout_ms=5000)
    db.open()
    return db


def _mig_dir(tmp_path: Path, files: dict[str, str]) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    for name, sql in files.items():
        (d / name).write_text(sql, encoding="utf-8")
    return d


def test_fresh_database_applies_foundation(tmp_path: Path) -> None:
    # Isolated to the 0001 migration so this stays a foundation-specific check.
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    db = _open(tmp_path)
    result = run_migrations(db, mdir)
    assert result.applied == [1]
    assert result.schema_version == 1
    assert result.backup_path is None
    rows = db.query_all("SELECT version, name FROM schema_migrations")
    assert [(r["version"], r["name"]) for r in rows] == [(1, "foundation")]
    db.query_one("SELECT COUNT(*) FROM service_runs")


def test_reopen_is_noop(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)  # full set (0001 .. 0004)
    result = run_migrations(db, REAL_MIGRATIONS)
    assert result.applied == []  # nothing re-applied
    assert result.schema_version == 10


def test_checksum_drift_is_fatal(tmp_path: Path) -> None:
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    db = _open(tmp_path)
    run_migrations(db, mdir)
    # Mutate the already-applied migration file.
    (mdir / "0001_foundation.sql").write_text(FOUNDATION + "\n-- changed\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_applied_migration_missing_is_fatal(tmp_path: Path) -> None:
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0001_foundation.sql").unlink()
    with pytest.raises(MigrationError, match="missing"):
        run_migrations(db, mdir)


def test_rollback_on_failed_migration(tmp_path: Path) -> None:
    bad = "CREATE TABLE good (x INTEGER);\nCREATE TABLE bad (;\n"
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION, "0002_bad.sql": bad})
    db = _open(tmp_path)
    with pytest.raises(MigrationError, match="0002"):
        run_migrations(db, mdir)
    # 0002 rolled back entirely: neither its table nor its bookkeeping row exists.
    assert db.query_one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='good'"
    ) is None
    versions = [r["version"] for r in db.query_all("SELECT version FROM schema_migrations")]
    assert versions == [1]


def test_schema_newer_than_app_rejected(tmp_path: Path) -> None:
    two = {"0001_foundation.sql": FOUNDATION, "0002_more.sql": "CREATE TABLE more (x INTEGER);"}
    mdir_two = _mig_dir(tmp_path, two)
    db = _open(tmp_path)
    run_migrations(db, mdir_two)  # DB now at version 2
    # Application that only knows 0001.
    mdir_one = tmp_path / "only_one"
    mdir_one.mkdir()
    (mdir_one / "0001_foundation.sql").write_text(FOUNDATION, encoding="utf-8")
    with pytest.raises(MigrationError, match="newer than the application"):
        run_migrations(db, mdir_one)


def test_fresh_empty_db_no_backup(tmp_path: Path) -> None:
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    db = _open(tmp_path)
    result = run_migrations(db, mdir)
    assert result.backup_path is None  # genuinely empty DB: no backup


def test_backup_created_for_migrated_db_with_pending(tmp_path: Path) -> None:
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    db = _open(tmp_path)
    assert run_migrations(db, mdir).backup_path is None
    # Add a pending migration; the DB is now non-empty (has applied migrations).
    (mdir / "0002_more.sql").write_text("CREATE TABLE more (x INTEGER);", encoding="utf-8")
    second = run_migrations(db, mdir)
    assert second.applied == [2]
    assert second.backup_path is not None
    backup = Path(second.backup_path)
    assert backup.is_file()
    # Filename identifies the first pending migration version.
    assert backup.name.startswith("pre-0002-")
    # The produced backup is a valid, openable SQLite database.
    restored = Database(str(backup), busy_timeout_ms=1000)
    restored.open()
    assert restored.health_ok() is True
    restored.close()


def test_backup_for_preexisting_unmigrated_db(tmp_path: Path) -> None:
    # A database with user objects but NO schema_migrations is still non-empty
    # and must be protected before 0001 runs.
    db = _open(tmp_path)
    db.execute("CREATE TABLE legacy (x INTEGER)")
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    result = run_migrations(db, mdir)
    assert result.applied == [1]
    assert result.backup_path is not None
    backup = Path(result.backup_path)
    assert backup.is_file()
    assert backup.name.startswith("pre-0001-")


def test_backup_fsync_is_exercised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.migrations as migrations_mod

    calls: list[str] = []
    real_fsync = migrations_mod._fsync_path

    def spy(path: Path) -> None:
        calls.append(str(path))
        real_fsync(path)

    monkeypatch.setattr(migrations_mod, "_fsync_path", spy)  # type: ignore[attr-defined]
    db = _open(tmp_path)
    db.execute("CREATE TABLE legacy (x INTEGER)")
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION})
    result = run_migrations(db, mdir)
    assert result.backup_path is not None
    assert calls == [result.backup_path]  # fsync was called on the backup


def test_malformed_filename_rejected(tmp_path: Path) -> None:
    mdir = _mig_dir(tmp_path, {"0001_foundation.sql": FOUNDATION, "bad-name.sql": "SELECT 1;"})
    with pytest.raises(MigrationError, match="malformed migration filename"):
        discover(mdir)


def test_missing_directory_rejected(tmp_path: Path) -> None:
    db = _open(tmp_path)
    with pytest.raises(MigrationError, match="not found"):
        run_migrations(db, tmp_path / "does-not-exist")
