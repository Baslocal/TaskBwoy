"""M4 observation storage: atomic promote-to-running, selection, active auths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.config import BudgetConfig
from app.db import Database
from app.errors import IllegalTransition
from app.migrations import run_migrations
from app.observations import (
    ActiveAuthorization,
    ObservationSanitizer,
    ObservationStore,
    RawObservation,
    SanitizedObservation,
    _covering_target_ref,
    initial_navigation_url,
    load_active_authorizations,
    select_initial_authorization,
)
from app.runners import RunnerService
from app.tasks import TaskService, TaskSubmission


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "t.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _task(db: Database, targets: list[str], key: str = "k") -> str:
    svc = TaskService(db, BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=key, targets=targets))
    return task.id


def _sanitized(url: str = "https://example.com/") -> SanitizedObservation:
    return SanitizedObservation(url=url, title="T", text="body", element_count=0)


def test_promote_running_is_atomic(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    svc = RunnerService(db)
    session = svc.provision_intent(tid)  # queued -> starting + runner_sessions row
    store = ObservationStore(db)
    obs_id = store.promote_running(
        task_id=tid, runner_session_id=session.id, sanitized=_sanitized(),
        cited_target_ref=None, screenshot_path=None)
    # task is running, exactly one observation, and a single task_state_changed->running
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "running"
    row = db.query_one("SELECT * FROM observations WHERE id=?", (obs_id,))
    assert row is not None and row["task_id"] == tid
    changes = db.query_all(
        "SELECT payload_json FROM audit_events WHERE task_id=? AND event_type='task_state_changed'",
        (tid,))
    assert sum('"to":"running"' in c["payload_json"] for c in changes) == 1


def test_promote_running_rolls_back_on_illegal_transition(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])  # task is queued, NOT starting
    svc = RunnerService(db)
    session = svc.provision_intent(tid)
    # force task terminal so starting->running is illegal
    db.execute("UPDATE tasks SET state='aborted' WHERE id=?", (tid,))
    store = ObservationStore(db)
    with pytest.raises(IllegalTransition):
        store.promote_running(task_id=tid, runner_session_id=session.id,
                              sanitized=_sanitized(), cited_target_ref=None,
                              screenshot_path=None)
    # nothing committed: no observation row, task unchanged
    assert db.query_one("SELECT COUNT(*) c FROM observations WHERE task_id=?", (tid,))["c"] == 0
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "aborted"


def test_load_active_authorizations_skips_revoked(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://a.example.com/", "https://b.example.com/"])
    auths = load_active_authorizations(db, tid)
    assert len(auths) == 2
    db.execute("UPDATE target_authorizations SET revoked_at='2026-01-01T00:00:00.000Z' "
               "WHERE task_id=? AND origin='https://a.example.com'", (tid,))
    remaining = load_active_authorizations(db, tid)
    assert [a.origin for a in remaining] == ["https://b.example.com"]


def test_select_initial_prefers_operator_then_ordinal() -> None:
    a = ActiveAuthorization("t2", "system_configured", "https://s.test", "/", 0)
    b = ActiveAuthorization("t0", "operator_provided", "https://o.test", "/", 1)
    c = ActiveAuthorization("t1", "operator_provided", "https://o2.test", "/", 2)
    chosen = select_initial_authorization([a, b, c])
    assert chosen is not None and chosen.id == "t0"  # operator_provided, lowest ordinal


def test_select_initial_none_when_empty() -> None:
    assert select_initial_authorization([]) is None


def test_initial_navigation_url() -> None:
    auth = ActiveAuthorization("t", "operator_provided", "https://example.com", "/repo", 0)
    assert initial_navigation_url(auth) == "https://example.com/repo"


def test_store_latest_and_list(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    svc = RunnerService(db)
    session = svc.provision_intent(tid)
    store = ObservationStore(db)
    store.promote_running(task_id=tid, runner_session_id=session.id,
                          sanitized=_sanitized("https://example.com/one"),
                          cited_target_ref=None, screenshot_path="x/y.png")
    latest = store.latest_for_task(tid)
    assert latest is not None and latest.url == "https://example.com/one"
    assert latest.screenshot_path == "x/y.png"
    assert len(store.list_for_task(tid)) == 1


# -- authority coverage: the pure rule now used transactionally ----------------

def _auth(id_: str, origin: str, prefix: str = "/", kind: str = "operator_provided",
          ordinal: int = 0) -> ActiveAuthorization:
    return ActiveAuthorization(id=id_, kind=kind, origin=origin,
                               path_prefix=prefix, ordinal=ordinal)


def test_covering_prefers_cited_when_active_and_covering() -> None:
    a = _auth("tgt_1", "https://example.com", "/")
    assert _covering_target_ref("https://example.com/page", [a], "tgt_1") == "tgt_1"


def test_covering_none_on_unauthorized_redirect() -> None:
    a = _auth("tgt_1", "https://example.com", "/")
    assert _covering_target_ref("https://evil.test/landing", [a], "tgt_1") is None


def test_covering_path_prefix_enforced() -> None:
    a = _auth("tgt_1", "https://example.com", "/docs")
    assert _covering_target_ref("https://example.com/other", [a], "tgt_1") is None
    assert _covering_target_ref("https://example.com/docs/x", [a], "tgt_1") == "tgt_1"


def test_covering_priority_then_ordinal_when_not_cited() -> None:
    op = _auth("tgt_op", "https://example.com", "/", "operator_provided", 0)
    sysd = _auth("tgt_sys", "https://example.com", "/", "system_configured", 1)
    assert _covering_target_ref("https://example.com/", [sysd, op], None) == "tgt_op"
    assert _covering_target_ref("https://example.com/", [op, sysd], "tgt_sys") == "tgt_sys"


def test_covering_none_for_non_http() -> None:
    a = _auth("tgt_1", "https://example.com", "/")
    assert _covering_target_ref("about:blank", [a], "tgt_1") is None


# -- transactional authority: revoke race (directive §2) -----------------------

def test_promote_running_excludes_cited_target_revoked_before_commit(tmp_path: Path) -> None:
    """A cited target revoked AFTER sanitize but BEFORE promote_running must NOT
    be stored as the observation's authority; the task still reaches running."""
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    session = RunnerService(db).provision_intent(tid)
    cited = load_active_authorizations(db, tid)[0]
    store = ObservationStore(db)
    db.execute("UPDATE target_authorizations SET revoked_at=? WHERE id=?",
               ("2026-01-01T00:00:00.000Z", cited.id))
    store.promote_running(task_id=tid, runner_session_id=session.id,
                          sanitized=_sanitized("https://example.com/"),
                          cited_target_ref=cited.id, screenshot_path=None)
    row = db.query_one("SELECT covering_target_ref FROM observations WHERE task_id=?", (tid,))
    assert row is not None and row["covering_target_ref"] is None  # revoked target excluded
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "running"


def test_promote_running_picks_other_active_covering_auth(tmp_path: Path) -> None:
    """When the cited target is revoked but another currently-active authorization
    covers the final URL, that one is chosen deterministically."""
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/", "https://example.com/docs"])
    auths = load_active_authorizations(db, tid)
    assert len(auths) == 2
    cited = next(a for a in auths if a.path_prefix == "/")
    other = next(a for a in auths if a.path_prefix == "/docs")
    session = RunnerService(db).provision_intent(tid)
    store = ObservationStore(db)
    db.execute("UPDATE target_authorizations SET revoked_at=? WHERE id=?",
               ("2026-01-01T00:00:00.000Z", cited.id))
    # the final URL is covered by BOTH authorizations; the cited one is revoked.
    store.promote_running(task_id=tid, runner_session_id=session.id,
                          sanitized=_sanitized("https://example.com/docs/x"),
                          cited_target_ref=cited.id, screenshot_path=None)
    row = db.query_one("SELECT covering_target_ref FROM observations WHERE task_id=?", (tid,))
    assert row is not None and row["covering_target_ref"] == other.id


# -- Finding B: per-visible-URL authorization marking (docs/02 Sanitizer) ------

def _raw_obs(url: str, hrefs: list[dict]) -> RawObservation:
    els = [{"ref": f"o1-e{i+1}", "tag": h.get("tag", "a"), "href": h.get("href"),
            "text": h.get("text", "x"), "is_password": False, **h.get("extra", {})}
           for i, h in enumerate(hrefs)]
    return RawObservation.model_validate({"url": url, "title": "T", "text": "b", "elements": els})


def _commit_and_read(db: Database, tid: str, raw: RawObservation,
                     cited: str | None) -> dict[str, dict]:
    session = RunnerService(db).provision_intent(tid)
    res = ObservationSanitizer().sanitize(raw)
    ObservationStore(db).promote_running(
        task_id=tid, runner_session_id=session.id, sanitized=res.observation,
        element_href_urls=res.element_href_urls, cited_target_ref=cited, screenshot_path=None)
    row = db.query_one("SELECT sanitized_json FROM observations WHERE task_id=?", (tid,))
    assert row is not None and "href_target_ref" in row["sanitized_json"]  # marker serialized
    return {e["ref"]: e for e in json.loads(row["sanitized_json"])["elements"]}


def test_href_marking_origin_path_relative_and_nonhttp(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    auth = load_active_authorizations(db, tid)[0]
    els = _commit_and_read(db, tid, _raw_obs("https://example.com/", [
        {"href": "https://example.com/page"},   # same authorized origin/path -> covered
        {"href": "https://evil.test/x"},         # external origin -> unauthorized
        {"href": "/relative"},                   # relative under authorized origin -> covered
        {"href": "mailto:a@b.c"},                # non-http -> unauthorized
    ]), cited=auth.id)
    assert els["o1-e1"]["href_target_ref"] == auth.id
    assert els["o1-e2"]["href_target_ref"] is None
    assert els["o1-e3"]["href_target_ref"] == auth.id
    assert els["o1-e4"]["href_target_ref"] is None


def test_href_marking_path_scope_enforced(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/docs"])
    auth = load_active_authorizations(db, tid)[0]
    els = _commit_and_read(db, tid, _raw_obs("https://example.com/docs/", [
        {"href": "https://example.com/docs/guide"},  # within scope -> covered
        {"href": "https://example.com/other"},        # same origin, outside path -> unauthorized
    ]), cited=auth.id)
    assert els["o1-e1"]["href_target_ref"] == auth.id
    assert els["o1-e2"]["href_target_ref"] is None


def test_href_marking_does_not_inherit_page_authority(tmp_path: Path) -> None:
    # The page is authorized (cited covers it); a foreign href must NOT become
    # authorized merely because the page it appears on is.
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    auth = load_active_authorizations(db, tid)[0]
    els = _commit_and_read(db, tid, _raw_obs("https://example.com/", [
        {"href": "https://foreign.example.org/landing"},
    ]), cited=auth.id)
    assert els["o1-e1"]["href_target_ref"] is None


def test_href_marking_excludes_target_revoked_before_commit(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    auth = load_active_authorizations(db, tid)[0]
    session = RunnerService(db).provision_intent(tid)
    res = ObservationSanitizer().sanitize(
        _raw_obs("https://example.com/", [{"href": "https://example.com/page"}]))
    # operator revokes the only covering authorization BEFORE the commit
    db.execute("UPDATE target_authorizations SET revoked_at=? WHERE id=?",
               ("2026-01-01T00:00:00.000Z", auth.id))
    ObservationStore(db).promote_running(
        task_id=tid, runner_session_id=session.id, sanitized=res.observation,
        element_href_urls=res.element_href_urls, cited_target_ref=auth.id, screenshot_path=None)
    row = db.query_one("SELECT sanitized_json FROM observations WHERE task_id=?", (tid,))
    el = json.loads(row["sanitized_json"])["elements"][0]
    assert el["href_target_ref"] is None  # revoked target never marks an href authorized


def test_href_marking_picks_other_active_covering_auth(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/", "https://example.com/docs"])
    auths = load_active_authorizations(db, tid)
    cited = next(a for a in auths if a.path_prefix == "/")
    other = next(a for a in auths if a.path_prefix == "/docs")
    session = RunnerService(db).provision_intent(tid)
    res = ObservationSanitizer().sanitize(
        _raw_obs("https://example.com/docs/x", [{"href": "https://example.com/docs/guide"}]))
    db.execute("UPDATE target_authorizations SET revoked_at=? WHERE id=?",
               ("2026-01-01T00:00:00.000Z", cited.id))
    ObservationStore(db).promote_running(
        task_id=tid, runner_session_id=session.id, sanitized=res.observation,
        element_href_urls=res.element_href_urls, cited_target_ref=cited.id, screenshot_path=None)
    row = db.query_one("SELECT sanitized_json FROM observations WHERE task_id=?", (tid,))
    el = json.loads(row["sanitized_json"])["elements"][0]
    assert el["href_target_ref"] == other.id  # the still-active covering authorization


def test_runner_supplied_href_target_ref_is_ignored(tmp_path: Path) -> None:
    # A malicious runner cannot set the authorization marker: RawElement drops
    # unknown fields, and the Coordinator classifies from the URL itself.
    db = _db(tmp_path)
    tid = _task(db, ["https://example.com/"])
    auth = load_active_authorizations(db, tid)[0]
    els = _commit_and_read(db, tid, _raw_obs("https://example.com/", [
        {"href": "https://evil.test/x", "extra": {"href_target_ref": "tgt_FAKE"}},
    ]), cited=auth.id)
    assert els["o1-e1"]["href_target_ref"] is None   # not "tgt_FAKE"; evil.test unauthorized
    assert "tgt_FAKE" not in json.dumps(els)
