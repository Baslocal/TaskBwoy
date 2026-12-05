"""Rework 03: durable target authorization creation order (ordinal)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS, auth_headers
from fastapi.testclient import TestClient

from app.config import BudgetConfig, Config, SystemTarget
from app.db import Database
from app.errors import DuplicateSubmission
from app.health import AppState
from app.lifecycle import create_app
from app.migrations import run_migrations
from app.tasks import TaskService, TaskSubmission

FIRST = "https://first.example/a"
SECOND = "https://second.example/b"


def _svc(tmp_path: Path, system: list[SystemTarget] | None = None) -> tuple[TaskService, Database]:
    db = Database(str(tmp_path / "t.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return TaskService(db, BudgetConfig(), system or []), db


def _sub(key: str, targets: list[str]) -> TaskSubmission:
    return TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key=key, targets=targets
    )


def _op_origins(task) -> list[str]:  # type: ignore[no-untyped-def]
    return [a.origin for a in task.authorizations if a.kind == "operator_provided"]


def test_operator_targets_preserve_input_order(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    task, _ = svc.create(_sub("k", [FIRST, SECOND]))
    assert _op_origins(task) == ["https://first.example", "https://second.example"]
    assert [a.ordinal for a in task.authorizations] == [0, 1]


def test_order_deterministic_despite_equal_timestamps_and_ulid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Freeze the clock so every granted_at ties, and hand out ULIDs so the FIRST
    # target gets a lexically LARGER id than the second. If ordering fell back to
    # granted_at/id, first would sort after second; ordinal must keep it first.
    monkeypatch.setattr("app.tasks.utcnow_iso", lambda: "2026-10-07T00:00:00.000Z")
    seq = iter([
        "M" * 26,  # task_id
        "Z" * 26,  # auth0 = first.example  (largest ULID)
        "A" * 26,  # auth1 = second.example (smallest ULID)
    ])
    monkeypatch.setattr("app.tasks.new_ulid", lambda: next(seq))
    svc, _ = _svc(tmp_path)
    task, _ = svc.create(_sub("k", [FIRST, SECOND]))
    assert _op_origins(task) == ["https://first.example", "https://second.example"]


def test_operator_targets_precede_system(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path, [SystemTarget(label="s", origin="https://sys.example")])
    task, _ = svc.create(_sub("k", [FIRST]))
    kinds = [a.kind for a in task.authorizations]
    assert kinds == ["operator_provided", "system_configured"]
    assert [a.ordinal for a in task.authorizations] == [0, 1]


def test_multiple_system_targets_preserve_config_order(tmp_path: Path) -> None:
    system = [
        SystemTarget(label="first", origin="https://first.example"),
        SystemTarget(label="second", origin="https://second.example"),
    ]
    svc, _ = _svc(tmp_path, system)
    task, _ = svc.create(_sub("k", [FIRST]))
    sys_origins = [a.origin for a in task.authorizations if a.kind == "system_configured"]
    assert sys_origins == ["https://first.example", "https://second.example"]


def test_api_detail_preserves_order(bootstrapped_state: AppState, tmp_path: Path) -> None:
    cfg = Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "audit": {"verify_interval_sec": 0},
    })
    with TestClient(create_app(bootstrapped_state, cfg), headers=auth_headers()) as client:
        r = client.post("/v1/tasks", json={
            "title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": "k", "targets": [FIRST, SECOND],
        })
        targets = r.json()["targets"]
        assert [t["origin"] for t in targets] == [
            "https://first.example", "https://second.example"
        ]
        assert [t["ordinal"] for t in targets] == [0, 1]


def test_same_ordered_targets_idempotent(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.create(_sub("k", [FIRST, SECOND]))
    _, created = svc.create(_sub("k", [FIRST, SECOND]))
    assert created is False


def test_reversed_targets_conflict(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.create(_sub("k", [FIRST, SECOND]))
    with pytest.raises(DuplicateSubmission):
        svc.create(_sub("k", [SECOND, FIRST]))


def test_textual_normalization_difference_stays_idempotent(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.create(_sub("k", ["https://First.Example/a", "https://second.example/b"]))
    # Different spelling, same canonical ordered scopes → idempotent.
    _, created = svc.create(_sub("k", ["HTTPS://first.example/a", "https://second.example/b"]))
    assert created is False


def test_revoke_does_not_reorder(tmp_path: Path) -> None:
    svc, db = _svc(tmp_path)
    task, _ = svc.create(_sub("k", [FIRST, SECOND]))
    first_ref = next(a.id for a in task.authorizations if a.ordinal == 0)
    svc.revoke_target(task.id, first_ref)
    after = svc.get(task.id)
    # Ordinals unchanged; order preserved; first one is revoked.
    by_ord = {a.ordinal: a for a in after.authorizations}
    assert by_ord[0].origin == "https://first.example" and by_ord[0].revoked_at is not None
    assert by_ord[1].origin == "https://second.example" and by_ord[1].revoked_at is None
    assert [a.ordinal for a in after.authorizations] == [0, 1]


def test_task_created_authorization_ids_follow_order(tmp_path: Path) -> None:
    svc, db = _svc(tmp_path)
    task, _ = svc.create(_sub("k", [FIRST, SECOND]))
    import json
    payload = json.loads(
        db.query_one("SELECT payload_json FROM audit_events WHERE event_type='task_created'")[0]
    )
    ordered_ids = [a.id for a in task.authorizations]  # ordinal order
    assert payload["authorization_ids"] == ordered_ids


def test_target_authorized_event_order(tmp_path: Path) -> None:
    svc, db = _svc(tmp_path, [SystemTarget(label="s", origin="https://sys.example")])
    task, _ = svc.create(_sub("k", [FIRST, SECOND]))
    rows = db.query_all(
        "SELECT payload_json FROM audit_events WHERE event_type='target_authorized' ORDER BY id"
    )
    import json
    origins = [json.loads(r[0])["origin"] for r in rows]
    assert origins == ["https://first.example", "https://second.example", "https://sys.example"]
