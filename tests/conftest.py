"""Shared test fixtures and helpers for the M1 test suite."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from app import auth as _auth
from app.clock import utcnow_iso
from app.config import Config
from app.db import Database
from app.health import AppState
from app.migrations import run_migrations
from app.service_run import start_run

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_MIGRATIONS = REPO_ROOT / "migrations"

# M9 test auth material. The token hash is computed once (argon2 is slow) so
# seeding an operator in a fixture is cheap.
TEST_API_TOKEN = "tb-test-operator-token-0000000000000000"
TEST_UI_SESSION_KEY = "tb-test-ui-session-key-abcdef0123456789"
_TEST_TOKEN_HASH = _auth.hash_api_token(TEST_API_TOKEN)


def seed_operator(db: Database, *, display_name: str = "test-operator") -> None:
    """Seed operator id=1 (idempotent) and backfill ``tasks.operator_id``.

    Task creation sets ``operator_id = 1`` from M9 (every task belongs to the
    single operator), so any fixture whose tasks are created through
    ``TaskService``/the API must have the operator present for the foreign key.
    """
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM operators WHERE id = 1").fetchone() is None:
            conn.execute(
                "INSERT INTO operators (id, display_name, api_token_hash, created_at) "
                "VALUES (1, ?, ?, ?)",
                (display_name, _TEST_TOKEN_HASH, utcnow_iso()),
            )
        conn.execute("UPDATE tasks SET operator_id = 1 WHERE operator_id IS NULL")


def auth_headers(token: str = TEST_API_TOKEN) -> dict[str, str]:
    """Default ``Authorization`` header for an authenticated (Bearer) TestClient."""
    return {"Authorization": f"Bearer {token}"}


def provision_subprocess_env(config_path: Path) -> dict[str, str]:
    """Prepare a real subprocess Coordinator for M9 auth and return env additions.

    From M9 the server requires the ``ui_session_key`` system secret (exit 78
    otherwise) and every route but ``/v1/health`` is authenticated. This writes
    the secret into a systemd-style credentials directory and seeds operator 1
    (so a Bearer ``TEST_API_TOKEN`` verifies) by migrating the database the
    config points at. Idempotent across restarts. Returns the env overrides
    (``CREDENTIALS_DIRECTORY``) the spawn must apply.
    """
    creds = config_path.parent / "creds"
    creds.mkdir(exist_ok=True)
    (creds / "ui_session_key").write_text(TEST_UI_SESSION_KEY, encoding="utf-8")
    db_path = config_path.parent / "taskbwoy.db"  # write_config always uses this name
    db = Database(str(db_path), busy_timeout_ms=5000)
    db.open()
    try:
        run_migrations(db, REAL_MIGRATIONS)
        seed_operator(db)
    finally:
        db.close()
    return {"CREDENTIALS_DIRECTORY": str(creds)}


def write_config(
    tmp_path: Path,
    *,
    port: int = 8080,
    extra: str = "",
    checkpoint_interval_sec: int = 0,
) -> Path:
    db = tmp_path / "taskbwoy.db"
    log = tmp_path / "coordinator.log"
    content = f"""
[server]
bind_host = "127.0.0.1"
bind_port = {port}

[database]
path = "{db}"
checkpoint_interval_sec = {checkpoint_interval_sec}

[logging]
level = "INFO"
file = "{log}"

[shutdown]
http_drain_sec = 2
{extra}
"""
    path = tmp_path / "taskbwoy.toml"
    path.write_text(content, encoding="utf-8")
    return path


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeHostPressure:
    """Duck-typed stand-in for HostPressureMonitor (RunnerManager only calls
    ``exceeded()`` and ``status()``). Defaults to not-under-pressure."""

    def __init__(self, exceeded: bool = False, reason: str | None = None) -> None:
        self._exceeded = exceeded
        self._reason = reason

    def set(self, exceeded: bool, reason: str | None = None) -> None:
        self._exceeded, self._reason = exceeded, reason

    def exceeded(self) -> bool:
        return self._exceeded

    def reason(self) -> str | None:
        return self._reason

    def status(self) -> dict[str, object]:
        return {"exceeded": self._exceeded, "reason": self._reason,
                "cpu_percent": 1.0, "mem_percent": 1.0, "io_wait_percent": 0.0}

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "taskbwoy.db"


@pytest.fixture
def open_db(db_path: Path) -> Database:
    database = Database(str(db_path), busy_timeout_ms=5000)
    database.open()
    return database


@pytest.fixture
def bootstrapped_state(open_db: Database) -> AppState:
    import time

    result = run_migrations(open_db, REAL_MIGRATIONS)
    seed_operator(open_db)  # M9: task creation sets operator_id=1 (FK)
    run = start_run(open_db, "0.1.0")
    return AppState(
        db=open_db,
        app_version="0.1.0",
        schema_version=result.schema_version,
        service_run_id=run.id,
        previous_run_unclean=run.previous_run_unclean,
        previous_run_id=run.previous_run_id,
        started_monotonic=time.monotonic(),
    )


def make_config(tmp_path: Path, port: int) -> Config:
    from app.config import load_config

    return load_config(str(write_config(tmp_path, port=port)))


@pytest.fixture
def m2_db(tmp_path: Path) -> Database:
    """A database migrated through 0001 + 0002 (the real migrations)."""
    database = Database(str(tmp_path / "taskbwoy.db"), busy_timeout_ms=5000)
    database.open()
    run_migrations(database, REAL_MIGRATIONS)
    seed_operator(database)  # M9: task creation sets operator_id=1 (FK)
    return database


@pytest.fixture
def task_service(m2_db: Database):  # type: ignore[no-untyped-def]
    from app.config import BudgetConfig, SystemTarget
    from app.tasks import TaskService

    system = [SystemTarget(label="search", origin="https://duckduckgo.com", path_prefix="/")]
    return TaskService(m2_db, BudgetConfig(), system)
