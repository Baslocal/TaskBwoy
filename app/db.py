"""SQLite connection lifecycle for the Coordinator.

One authoritative writer connection, guarded by a lock so all writes serialize.
WAL mode with the architecture-required pragmas, a startup integrity check,
explicit transaction boundaries, a periodic passive checkpoint, and a truncating
checkpoint on graceful shutdown. No ORM; straightforward SQL only.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar, cast

from .errors import DatabaseError

T = TypeVar("T")


class Database:
    """A thin wrapper around a single SQLite writer connection.

    Synchronous by design: M1's database work happens at startup, shutdown, and
    on lightweight health checks. Async callers offload via ``asyncio.to_thread``.
    """

    def __init__(self, path: str, busy_timeout_ms: int) -> None:
        self._path = path
        self._busy_timeout_ms = busy_timeout_ms
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    @property
    def path(self) -> str:
        return self._path

    def open(self) -> None:
        """Open the database, apply pragmas, and run the startup integrity check."""
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = sqlite3.connect(
                self._path,
                isolation_level=None,  # explicit transaction control
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            row = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.Error as exc:
            raise DatabaseError(f"cannot open database {self._path}: {exc}") from exc
        if row is None or row[0] != "ok":
            detail = row[0] if row is not None else "no result"
            conn.close()
            raise DatabaseError(f"integrity check failed for {self._path}: {detail}")
        self._conn = conn

    @property
    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DatabaseError("database is not open")
        return self._conn

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return cast("sqlite3.Row | None", self._require.execute(sql, params).fetchone())

    def query_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return cast("list[sqlite3.Row]", self._require.execute(sql, params).fetchall())

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Execute a single statement inside its own transaction; return rowcount."""
        with self._lock:
            conn = self._require
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(sql, params)
                conn.execute("COMMIT")
                return cur.rowcount
            except sqlite3.Error:
                conn.execute("ROLLBACK")
                raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run several statements atomically within one IMMEDIATE transaction."""
        with self._lock:
            conn = self._require
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def readonly(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn`` against the connection under the writer lock (read use)."""
        with self._lock:
            return fn(self._require)

    def health_ok(self) -> bool:
        """Lightweight connectivity probe for the health endpoint."""
        try:
            row = self.query_one("SELECT 1")
        except (sqlite3.Error, DatabaseError):
            return False
        return row is not None and row[0] == 1

    def checkpoint(self, mode: str = "PASSIVE") -> None:
        if mode not in ("PASSIVE", "TRUNCATE", "FULL", "RESTART"):
            raise ValueError(f"invalid checkpoint mode: {mode}")
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(f"PRAGMA wal_checkpoint({mode})")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
