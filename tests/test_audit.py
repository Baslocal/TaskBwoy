"""Audit chain: append order, verify, tamper detection, atomic coupling."""

from __future__ import annotations

from app.audit import verify_chain
from app.tasks import TaskService, TaskSubmission


def _sub(key: str) -> TaskSubmission:
    return TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key=key, targets=[]
    )


def test_clean_chain_verifies(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    t, _ = task_service.create(_sub("a"))
    task_service.abort(t.id)
    result = m2_db.readonly(verify_chain)
    assert result.ok is True
    # 1 system target_authorized + task_created + task_state_changed
    assert result.last_event_id == 3


def test_append_order_deterministic(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    t, _ = task_service.create(_sub("a"))
    task_service.abort(t.id)
    rows = m2_db.query_all("SELECT id, event_type FROM audit_events ORDER BY id")
    assert [r["event_type"] for r in rows] == [
        "task_created", "target_authorized", "task_state_changed"
    ]
    assert [r["id"] for r in rows] == [1, 2, 3]


def test_payload_tamper_detected(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    task_service.create(_sub("a"))
    # Tamper with the payload of event 1 without recomputing its hash.
    m2_db.execute("UPDATE audit_events SET payload_json = ? WHERE id = 1", ('{"x":1}',))
    result = m2_db.readonly(verify_chain)
    assert result.ok is False
    assert result.last_event_id == 1


def test_metadata_tamper_detected(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    t, _ = task_service.create(_sub("a"))
    task_service.abort(t.id)
    # Tamper with metadata (actor) of event 1 (task_created, actor=operator).
    m2_db.execute("UPDATE audit_events SET actor = 'system' WHERE id = 1", ())
    result = m2_db.readonly(verify_chain)
    assert result.ok is False
    assert result.last_event_id == 1


def test_head_mismatch_detected(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    task_service.create(_sub("a"))
    m2_db.execute("UPDATE audit_chain_head SET last_hash = ? WHERE id = 1", ("deadbeef",))
    assert m2_db.readonly(verify_chain).ok is False


def test_state_and_audit_are_atomic(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    # Every state change has exactly one matching audit event and the chain
    # verifies — i.e. they committed together.
    t, _ = task_service.create(_sub("a"))
    task_service.abort(t.id)
    n_changes = m2_db.query_one(
        "SELECT COUNT(*) c FROM audit_events WHERE event_type='task_state_changed'"
    )["c"]
    assert n_changes == 1
    assert m2_db.readonly(verify_chain).ok is True
