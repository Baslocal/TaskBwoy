"""Health and status payloads and the HTTP endpoints."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import auth_headers
from fastapi.testclient import TestClient

import app.lifecycle as lifecycle
from app.config import Config
from app.db import Database
from app.errors import EXIT_FATAL
from app.health import AppState, Phase, health_payload, status_payload
from app.lifecycle import create_app
from app.server import exit_code_for


def _config(tmp_path: object) -> Config:
    return Config.model_validate(
        {
            "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
            "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
            "logging": {"file": f"{tmp_path}/x.log"},
            "shutdown": {"http_drain_sec": 1},
        }
    )


def test_starting_phase(bootstrapped_state: AppState) -> None:
    bootstrapped_state.phase = Phase.STARTING
    body, code = health_payload(bootstrapped_state)
    assert body["status"] == "starting"
    assert code == 200


def test_healthy_phase(bootstrapped_state: AppState) -> None:
    bootstrapped_state.phase = Phase.RUNNING
    body, code = health_payload(bootstrapped_state)
    assert body["status"] == "healthy"
    assert body["subsystems"]["database"]["status"] == "healthy"
    assert body["subsystems"]["database"]["schema_version"] == 10
    assert code == 200


def test_stopping_phase(bootstrapped_state: AppState) -> None:
    bootstrapped_state.phase = Phase.STOPPING
    body, code = health_payload(bootstrapped_state)
    assert body["status"] == "stopping"
    assert code == 200


def test_unhealthy_when_db_down(bootstrapped_state: AppState) -> None:
    bootstrapped_state.phase = Phase.RUNNING
    bootstrapped_state.db.close()  # database no longer answers
    body, code = health_payload(bootstrapped_state)
    assert body["status"] == "unhealthy"
    assert code == 503


def test_status_payload_fields(bootstrapped_state: AppState) -> None:
    payload = status_payload(bootstrapped_state)
    assert payload["version"] == "0.1.0"
    assert payload["schema_version"] == 10
    assert payload["service_run_id"] == bootstrapped_state.service_run_id
    assert payload["previous_run_unclean"] is False


def test_endpoints_via_testclient(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    config = Config.model_validate(
        {
            "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
            "database": {"path": str(tmp_path / "x.db"), "checkpoint_interval_sec": 0},
            "logging": {"file": str(tmp_path / "x.log")},
            "shutdown": {"http_drain_sec": 1},
        }
    )
    db_file = bootstrapped_state.db.path  # lifespan operates on state.db, not config path
    app = create_app(bootstrapped_state, config)
    with TestClient(app, headers=auth_headers()) as client:  # runs lifespan: marks ready -> RUNNING
        health = client.get("/v1/health")
        assert health.status_code == 200
        assert health.json()["status"] in ("healthy", "degraded")  # degraded: no Podman
        status = client.get("/v1/status")
        assert status.status_code == 200
        assert status.json()["phase"] == "running"
    # After lifespan shutdown, the run has a clean stop recorded.
    # (db is closed by lifespan; reopen to verify.)
    from app.db import Database

    verify = Database(db_file, busy_timeout_ms=1000)
    verify.open()
    row = verify.query_one(
        "SELECT clean_stop_at FROM service_runs WHERE id=?",
        (bootstrapped_state.service_run_id,),
    )
    assert row is not None and row["clean_stop_at"] is not None
    verify.close()


def test_failed_shutdown_checkpoint_prevents_clean_stop(
    bootstrapped_state: AppState, tmp_path, monkeypatch: pytest.MonkeyPatch  # type: ignore[no-untyped-def]
) -> None:
    db_file = bootstrapped_state.db.path
    real_checkpoint = bootstrapped_state.db.checkpoint

    def failing_checkpoint(mode: str = "PASSIVE") -> None:
        if mode == "TRUNCATE":
            raise sqlite3.OperationalError("disk I/O error")
        real_checkpoint(mode)

    monkeypatch.setattr(bootstrapped_state.db, "checkpoint", failing_checkpoint)

    app = create_app(bootstrapped_state, _config(tmp_path))
    with TestClient(app, headers=auth_headers()) as client:
        assert client.get("/v1/health").json()["status"] in ("healthy", "degraded")
    # Lifespan shutdown ran; the required TRUNCATE checkpoint failed.
    assert bootstrapped_state.clean_shutdown is False
    assert exit_code_for(bootstrapped_state) == EXIT_FATAL

    verify = Database(db_file, busy_timeout_ms=1000)
    verify.open()
    row = verify.query_one(
        "SELECT clean_stop_at FROM service_runs WHERE id=?",
        (bootstrapped_state.service_run_id,),
    )
    assert row is not None and row["clean_stop_at"] is None  # never marked clean
    verify.close()


async def test_ready_persistence_failure_is_unsuccessful(
    bootstrapped_state: AppState, tmp_path, monkeypatch: pytest.MonkeyPatch  # type: ignore[no-untyped-def]
) -> None:
    emitted: list[str] = []
    monkeypatch.setattr(lifecycle.sdnotify, "notify_ready", lambda: emitted.append("READY"))

    def boom_ready(db: Database, run_id: str) -> None:
        raise sqlite3.OperationalError("cannot persist ready")

    monkeypatch.setattr(lifecycle, "mark_ready", boom_ready)

    db_file = bootstrapped_state.db.path
    app = create_app(bootstrapped_state, _config(tmp_path))
    cm = app.router.lifespan_context(app)
    with pytest.raises(sqlite3.OperationalError):
        async with cm:
            pass

    assert emitted == []  # READY=1 never emitted
    assert bootstrapped_state.clean_shutdown is False
    assert exit_code_for(bootstrapped_state) == EXIT_FATAL  # non-zero exit decision

    verify = Database(db_file, busy_timeout_ms=1000)
    verify.open()
    row = verify.query_one(
        "SELECT ready_at FROM service_runs WHERE id=?", (bootstrapped_state.service_run_id,)
    )
    assert row is not None and row["ready_at"] is None  # readiness never persisted
    verify.close()


async def test_clean_stop_persistence_failure_is_unsuccessful(
    bootstrapped_state: AppState, tmp_path, monkeypatch: pytest.MonkeyPatch  # type: ignore[no-untyped-def]
) -> None:
    def boom_clean_stop(db: Database, run_id: str) -> bool:
        raise sqlite3.OperationalError("cannot persist clean stop")

    monkeypatch.setattr(lifecycle, "mark_clean_stop", boom_clean_stop)

    db_file = bootstrapped_state.db.path
    app = create_app(bootstrapped_state, _config(tmp_path))
    cm = app.router.lifespan_context(app)
    # Startup succeeds and the final checkpoint succeeds; only clean-stop fails.
    async with cm:
        pass

    assert bootstrapped_state.clean_shutdown is False
    assert exit_code_for(bootstrapped_state) == EXIT_FATAL  # non-zero exit decision

    verify = Database(db_file, busy_timeout_ms=1000)
    verify.open()
    row = verify.query_one(
        "SELECT clean_stop_at FROM service_runs WHERE id=?", (bootstrapped_state.service_run_id,)
    )
    assert row is not None and row["clean_stop_at"] is None  # clean stop never persisted
    verify.close()
