"""Rework 01 regressions: audit→health coupling, idempotency, budgets,
system-target config, target events, concurrent revoke, concurrent submit."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS, auth_headers, write_config
from fastapi.testclient import TestClient

from app.audit import verify_chain
from app.config import BudgetConfig, Config, SystemTarget
from app.db import Database
from app.errors import ConfigError, DuplicateSubmission
from app.health import AppState
from app.lifecycle import create_app
from app.migrations import run_migrations
from app.tasks import BudgetOverride, TaskService, TaskSubmission


def _sub(key: str, **kw: object) -> TaskSubmission:
    base = {"title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": key, "targets": []}
    base.update(kw)
    return TaskSubmission(**base)  # type: ignore[arg-type]


# -- §2 audit verify → health / intake ---------------------------------------


def _api_config(tmp_path: object) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "shutdown": {"http_drain_sec": 1},
        "audit": {"verify_interval_sec": 0},
    })


def test_manual_verify_failure_marks_unhealthy_and_refuses_intake(
    bootstrapped_state: AppState, tmp_path: Path
) -> None:
    app = create_app(bootstrapped_state, _api_config(tmp_path))
    with TestClient(app, headers=auth_headers()) as client:
        # Seed one task so there is an event to tamper (a target is required).
        assert client.post("/v1/tasks", json={
            "title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": "k1", "targets": ["https://github.com/o/r"],
        }).status_code == 201
        # Tamper the chain (task_created actor), then run manual verify.
        bootstrapped_state.db.execute("UPDATE audit_events SET actor='system' WHERE id=1", ())
        v = client.post("/v1/audit/verify")
        assert v.status_code == 409 and v.json()["ok"] is False
        # Runtime state updated: health unhealthy, intake refused.
        assert bootstrapped_state.audit_ok is False
        assert client.get("/v1/health").status_code == 503
        assert client.get("/v1/health").json()["status"] == "unhealthy"
        refused = client.post("/v1/tasks", json={
            "title": "t2", "instructions": "i", "source_channel": "api",
            "submission_key": "k2", "targets": ["https://github.com/o/r"],
        })
        assert refused.status_code == 503
        # Read-only surfaces remain available.
        assert client.get("/v1/tasks").status_code == 200


def test_manual_verify_success_updates_status(
    bootstrapped_state: AppState, tmp_path: Path
) -> None:
    app = create_app(bootstrapped_state, _api_config(tmp_path))
    with TestClient(app, headers=auth_headers()) as client:
        v = client.post("/v1/audit/verify")
        assert v.status_code == 200 and v.json()["ok"] is True
        assert bootstrapped_state.audit_ok is True
        assert bootstrapped_state.audit_verified_at is not None
        # verified_at persisted on the chain head within the same request.
        row = bootstrapped_state.db.query_one("SELECT verified_at FROM audit_chain_head WHERE id=1")
        assert row is not None and row["verified_at"] is not None


def test_verified_at_persisted(task_service: TaskService, m2_db: Database) -> None:
    result = m2_db.readonly(verify_chain)
    assert result.ok
    # Simulate what callers do on success.
    from app.clock import utcnow_iso
    m2_db.execute("UPDATE audit_chain_head SET verified_at=? WHERE id=1", (utcnow_iso(),))
    row = m2_db.query_one("SELECT verified_at FROM audit_chain_head WHERE id=1")
    assert row is not None and row["verified_at"] is not None


# -- §3 effective-budget idempotency -----------------------------------------


def test_idempotency_includes_effective_budget(task_service: TaskService) -> None:
    task_service.create(_sub("k", budget=BudgetOverride(max_cost_micro_usd=500_000)))
    # Different effective budget -> conflict.
    with pytest.raises(DuplicateSubmission):
        task_service.create(_sub("k", budget=BudgetOverride(max_cost_micro_usd=700_000)))
    # Explicit value equal to the stored effective value -> idempotent.
    _, created = task_service.create(_sub("k", budget=BudgetOverride(max_cost_micro_usd=500_000)))
    assert created is False


def test_idempotency_default_equivalent(task_service: TaskService) -> None:
    # No override vs an explicit value equal to the default: still idempotent.
    task_service.create(_sub("k"))
    _, created = task_service.create(_sub("k", budget=BudgetOverride(max_wall_sec=600)))
    assert created is False


# -- §4 budget defaults <= ceilings ------------------------------------------


@pytest.mark.parametrize(
    "dim", ["max_wall_sec", "max_model_calls", "max_cost_micro_usd", "max_actions"]
)
def test_defaults_exceeding_ceiling_rejected(tmp_path: Path, dim: str) -> None:
    from app.config import load_config

    base = write_config(tmp_path, port=9000)
    high = {"max_wall_sec": 10, "max_model_calls": 10, "max_cost_micro_usd": 10, "max_actions": 10}
    low = dict(high)
    high[dim] = 100  # default above the ceiling
    toml = base.read_text() + (
        "\n[budget.defaults]\n" + "".join(f"{k} = {v}\n" for k, v in high.items())
        + "[budget.ceilings]\n" + "".join(f"{k} = {v}\n" for k, v in low.items())
    )
    base.write_text(toml)
    with pytest.raises(ConfigError, match="exceeds its ceiling"):
        load_config(str(base))


# -- §5 system target config shape + normalization ---------------------------


def test_system_target_config_shape_and_normalization(tmp_path: Path) -> None:
    from app.config import load_config

    base = write_config(tmp_path, port=9000)
    base.write_text(base.read_text() + (
        '\n[targets.system]\n'
        'entries = [{ label = "search", origin = "HTTPS://DuckDuckGo.com:443", '
        'path_prefix = "/" }]\n'
    ))
    cfg = load_config(str(base))
    entry = cfg.targets.system.entries[0]
    assert entry.origin == "https://duckduckgo.com"  # canonicalized at load
    assert entry.path_prefix == "/"


def test_system_target_bad_origin_rejected_at_load(tmp_path: Path) -> None:
    from app.config import load_config

    base = write_config(tmp_path, port=9000)
    base.write_text(base.read_text() + (
        '\n[targets.system]\n'
        'entries = [{ label = "x", origin = "ftp://nope", path_prefix = "/" }]\n'
    ))
    with pytest.raises(ConfigError):
        load_config(str(base))


def test_system_target_materialized_normalized(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "s.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    svc = TaskService(
        db, BudgetConfig(),
        [SystemTarget(label="s", origin="HTTPS://Example.COM", path_prefix="/x")],
    )
    task, _ = svc.create(_sub("k"))
    sys_auth = next(a for a in task.authorizations if a.kind == "system_configured")
    assert sys_auth.origin == "https://example.com" and sys_auth.path_prefix == "/x"


# -- §6 target_authorized events (operator + system actors) ------------------


def test_target_authorized_events_have_actors(task_service: TaskService, m2_db: Database) -> None:
    task_service.create(_sub("k", targets=["https://github.com/o/r"]))
    rows = m2_db.query_all(
        "SELECT actor, payload_json FROM audit_events "
        "WHERE event_type='target_authorized' ORDER BY id"
    )
    actors = sorted(r["actor"] for r in rows)
    assert actors == ["operator", "system"]  # operator target + system target


# -- §7 concurrent revoke emits one event ------------------------------------


def test_concurrent_revoke_one_event(task_service: TaskService, m2_db: Database) -> None:
    task, _ = task_service.create(_sub("k", targets=["https://github.com/o/r"]))
    ref = next(a.id for a in task.authorizations if a.kind == "operator_provided")
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(lambda _: task_service.revoke_target(task.id, ref), range(8)))
    events = m2_db.query_all(
        "SELECT id FROM audit_events WHERE event_type='target_revoked' AND task_id=?", (task.id,)
    )
    assert len(events) == 1
    revoked = m2_db.query_all(
        "SELECT revoked_at FROM target_authorizations WHERE id=?", (ref,)
    )
    assert revoked[0]["revoked_at"] is not None


# -- §8 concurrent submissions -----------------------------------------------


def test_50_concurrent_submissions_valid_chain(task_service: TaskService, m2_db: Database) -> None:
    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda i: task_service.create(_sub(f"key-{i}")), range(50)))
    assert sum(1 for _, created in results if created) == 50
    assert len(task_service.list_tasks(limit=1000)) == 50
    assert m2_db.readonly(verify_chain).ok is True


def test_concurrent_same_key_one_task(task_service: TaskService, m2_db: Database) -> None:
    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda _: task_service.create(_sub("same")), range(16)))
    ids = {task.id for task, _ in results}
    assert len(ids) == 1  # all resolve to one task
    assert sum(1 for _, created in results if created) == 1  # exactly one creator
    assert m2_db.readonly(verify_chain).ok is True
    # Exactly one task_created event.
    n = m2_db.query_one("SELECT COUNT(*) c FROM audit_events WHERE event_type='task_created'")["c"]
    assert n == 1
