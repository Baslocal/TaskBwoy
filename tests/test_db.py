"""SQLite connection lifecycle."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import Database
from app.errors import DatabaseError


def test_pragmas_applied(open_db: Database) -> None:
    assert open_db.query_one("PRAGMA journal_mode")[0].lower() == "wal"  # type: ignore[index]
    assert open_db.query_one("PRAGMA foreign_keys")[0] == 1  # type: ignore[index]
    assert open_db.query_one("PRAGMA synchronous")[0] == 1  # NORMAL  # type: ignore[index]


def test_health_ok(open_db: Database) -> None:
    assert open_db.health_ok() is True


def test_health_false_when_closed(open_db: Database) -> None:
    open_db.close()
    assert open_db.health_ok() is False


def test_quick_check_failure(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    db = Database(str(corrupt), busy_timeout_ms=1000)
    with pytest.raises(DatabaseError, match="integrity check failed|cannot open"):
        db.open()


def test_transaction_commit(open_db: Database) -> None:
    open_db.execute("CREATE TABLE t (x INTEGER)")
    with open_db.transaction() as conn:
        conn.execute("INSERT INTO t(x) VALUES (1)")
        conn.execute("INSERT INTO t(x) VALUES (2)")
    assert open_db.query_one("SELECT COUNT(*) FROM t")[0] == 2  # type: ignore[index]


def test_transaction_rollback(open_db: Database) -> None:
    open_db.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)")
    open_db.execute("INSERT INTO t(x) VALUES (1)")
    with pytest.raises(sqlite3.IntegrityError), open_db.transaction() as conn:
        conn.execute("INSERT INTO t(x) VALUES (2)")
        conn.execute("INSERT INTO t(x) VALUES (1)")  # duplicate PK -> error
    # The whole transaction rolled back: only the original row remains.
    assert open_db.query_one("SELECT COUNT(*) FROM t")[0] == 1  # type: ignore[index]


def test_checkpoint_modes(open_db: Database) -> None:
    open_db.execute("CREATE TABLE t (x INTEGER)")
    open_db.checkpoint("PASSIVE")
    open_db.checkpoint("TRUNCATE")
    with pytest.raises(ValueError, match="invalid checkpoint mode"):
        open_db.checkpoint("NONSENSE")


def test_execute_requires_open(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "x.db"), busy_timeout_ms=1000)
    with pytest.raises(DatabaseError, match="not open"):
        db.execute("SELECT 1")
