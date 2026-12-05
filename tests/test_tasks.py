"""Task service: create, idempotency, abort, targets, budgets, concurrency."""

from __future__ import annotations

import pytest

from app.errors import (
    AlreadyTerminal,
    DuplicateSubmission,
    IllegalTransition,
    InvalidRequest,
    PersistenceConflict,
    TargetNotFound,
    TaskNotFound,
)
from app.state import TaskState
from app.targets import normalize_url
from app.tasks import BudgetOverride, TaskService, TaskSubmission


def _submission(**kw: object) -> TaskSubmission:
    base = {
        "title": "t",
        "instructions": "do it",
        "source_channel": "api",
        "submission_key": "k1",
        "targets": ["https://github.com/owner/repo/releases"],
    }
    base.update(kw)
    return TaskSubmission(**base)  # type: ignore[arg-type]


def test_create_persists_queued_with_budget_and_targets(task_service: TaskService) -> None:
    task, created = task_service.create(_submission())
    assert created is True
    assert task.state is TaskState.QUEUED
    assert task.budget.max_wall_sec == 600  # default
    kinds = sorted(a.kind for a in task.authorizations)
    assert kinds == ["operator_provided", "system_configured"]
    got = task_service.get(task.id)
    assert got.id == task.id and got.state is TaskState.QUEUED


def test_create_writes_authorization_and_task_events(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    # One operator target + one system target (fixture) → two target_authorized
    # events, then task_created, all in the same transaction.
    task_service.create(_submission())
    rows = m2_db.query_all("SELECT event_type FROM audit_events ORDER BY id")
    types = [r["event_type"] for r in rows]
    assert types == ["task_created", "target_authorized", "target_authorized"]


def test_idempotent_resubmit_returns_same_task(task_service: TaskService) -> None:
    first, c1 = task_service.create(_submission())
    second, c2 = task_service.create(_submission())
    assert c1 is True and c2 is False
    assert first.id == second.id


def test_conflicting_resubmit_rejected(task_service: TaskService) -> None:
    task_service.create(_submission())
    with pytest.raises(DuplicateSubmission):
        task_service.create(_submission(title="DIFFERENT"))


def test_get_missing_raises(task_service: TaskService) -> None:
    with pytest.raises(TaskNotFound):
        task_service.get("01NOPE")


def test_list_and_filter(task_service: TaskService) -> None:
    task_service.create(_submission(submission_key="a"))
    t2, _ = task_service.create(_submission(submission_key="b"))
    task_service.abort(t2.id)
    assert len(task_service.list_tasks()) == 2
    aborted = task_service.list_tasks(state="aborted")
    assert len(aborted) == 1 and aborted[0].id == t2.id
    with pytest.raises(InvalidRequest):
        task_service.list_tasks(state="bogus")


def test_list_filter_by_channel(task_service: TaskService) -> None:
    task_service.create(_submission(submission_key="a", source_channel="api"))
    web, _ = task_service.create(_submission(submission_key="b", source_channel="web"))
    web_only = task_service.list_tasks(channel="web")
    assert [t.id for t in web_only] == [web.id]
    assert len(task_service.list_tasks(channel="api")) == 1
    with pytest.raises(InvalidRequest):
        task_service.list_tasks(channel="bogus")


def test_list_filter_by_since(task_service: TaskService) -> None:
    task_service.create(_submission(submission_key="a"))
    # `since` is the date lower bound the board's date filter maps to.
    assert len(task_service.list_tasks(since="2000-01-01T00:00:00Z")) == 1
    assert task_service.list_tasks(since="2999-01-01T00:00:00Z") == []


def test_list_filter_by_skill(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    # Pin a task to a skill version via direct rows (the filter is pure SQL: a task
    # stores a skill_version_id, and the filter resolves a skill NAME to its versions).
    t, _ = task_service.create(_submission(submission_key="a"))
    with m2_db.transaction() as c:
        c.execute("INSERT INTO skills(id,name,active_version_id,enabled,created_at) "
                  "VALUES(1,'web_summarize',NULL,1,'2026-10-12T00:00:00Z')")
        c.execute("INSERT INTO skill_versions(id,skill_id,version,manifest_sha256,manifest_json,"
                  "installed_at) VALUES('sv1',1,'1','deadbeef','{}','2026-10-12T00:00:00Z')")
        c.execute("UPDATE tasks SET skill_version_id='sv1' WHERE id=?", (t.id,))
    assert [x.id for x in task_service.list_tasks(skill="web_summarize")] == [t.id]
    # An unknown skill name matches nothing (not an error).
    assert task_service.list_tasks(skill="nonexistent") == []


def test_abort_queued(task_service: TaskService) -> None:
    task, _ = task_service.create(_submission())
    aborted = task_service.abort(task.id, "stop please")
    assert aborted.state is TaskState.ABORTED
    assert aborted.state_reason == "operator_abort"
    assert aborted.finished_at is not None
    assert aborted.state_version == task.state_version + 1


def test_abort_is_idempotent(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    task, _ = task_service.create(_submission())
    task_service.abort(task.id)
    task_service.abort(task.id)  # second call: no new transition event
    changes = m2_db.query_all(
        "SELECT id FROM audit_events WHERE event_type='task_state_changed'"
    )
    assert len(changes) == 1


def test_abort_completed_is_conflict(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    task, _ = task_service.create(_submission())
    # Force a terminal non-aborted state directly (no real trigger exists in M2).
    m2_db.execute(
        "UPDATE tasks SET state='completed', state_version=state_version+1 WHERE id=?",
        (task.id,),
    )
    with pytest.raises(AlreadyTerminal):
        task_service.abort(task.id)


def test_budget_override_within_and_over_ceiling(task_service: TaskService) -> None:
    task, _ = task_service.create(_submission(budget=BudgetOverride(max_cost_micro_usd=500_000)))
    assert task.budget.max_cost_micro_usd == 500_000
    with pytest.raises(InvalidRequest):
        task_service.create(
            _submission(submission_key="big", budget=BudgetOverride(max_cost_micro_usd=99_000_000))
        )


def test_optimistic_concurrency_conflict(task_service: TaskService) -> None:
    task, _ = task_service.create(_submission())
    stale = task_service.get(task.id)  # version 0 snapshot
    # First transition on the stale snapshot wins.
    task_service._transition(
        stale, TaskState.ABORTED, reason="operator_abort", event_type="task_state_changed"
    )
    # Second transition on the same stale (version 0) snapshot must conflict.
    with pytest.raises(PersistenceConflict):
        task_service._transition(
            stale, TaskState.ABORTED, reason="operator_abort", event_type="task_state_changed"
        )


def test_illegal_transition_writes_nothing(task_service: TaskService, m2_db) -> None:  # type: ignore[no-untyped-def]
    task, _ = task_service.create(_submission())
    before = m2_db.query_one("SELECT COUNT(*) c FROM audit_events")["c"]
    with pytest.raises(IllegalTransition):
        task_service._transition(
            task, TaskState.COMPLETED, reason="x", event_type="task_state_changed"
        )
    after = m2_db.query_one("SELECT COUNT(*) c FROM audit_events")["c"]
    assert after == before  # no audit written
    assert task_service.get(task.id).state is TaskState.QUEUED  # state unchanged


def test_target_normalization() -> None:
    assert normalize_url("HTTPS://GitHub.com:443/Owner/Repo/") == (
        "https://github.com", "/Owner/Repo/"
    )
    assert normalize_url("http://example.com:80") == ("http://example.com", "/")
    assert normalize_url("https://host:8443/x") == ("https://host:8443", "/x")
    assert normalize_url("https://xn--nxasmq6b.example") [0].startswith("https://")
    # IDNA for a non-ASCII host.
    assert normalize_url("https://bücher.example")[0] == "https://xn--bcher-kva.example"
    # IPv6 is bracketed, never a bare https://::1.
    assert normalize_url("https://[::1]:8443/x") == ("https://[::1]:8443", "/x")


def test_target_normalization_rejections() -> None:
    for bad in [
        "ftp://example.com",            # scheme
        "https:///nohost",              # no host
        "https://user:pass@example.com",  # userinfo
        "https://example.com:notaport",   # malformed port
        "   ",                           # blank
    ]:
        with pytest.raises(InvalidRequest):
            normalize_url(bad)


def test_revoke_target_and_idempotency(task_service: TaskService) -> None:
    task, _ = task_service.create(_submission())
    ref = next(a.id for a in task.authorizations if a.kind == "operator_provided")
    revoked = task_service.revoke_target(task.id, ref)
    assert revoked.revoked_at is not None
    again = task_service.revoke_target(task.id, ref)  # idempotent
    assert again.revoked_at == revoked.revoked_at
    detail = task_service.get(task.id)
    assert ref not in [a.id for a in detail.authorizations if a.revoked_at is None]


def test_revoke_cross_task_ref_rejected(task_service: TaskService) -> None:
    a, _ = task_service.create(_submission(submission_key="a"))
    b, _ = task_service.create(_submission(submission_key="b"))
    b_ref = next(x.id for x in b.authorizations if x.kind == "operator_provided")
    with pytest.raises(TargetNotFound):
        task_service.revoke_target(a.id, b_ref)
    with pytest.raises(TaskNotFound):
        task_service.revoke_target("01NOPE", b_ref)
