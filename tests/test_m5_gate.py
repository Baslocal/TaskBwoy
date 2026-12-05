"""M5 Action Gate: authority re-derivation against CURRENT authorizations
(including revocation after an observation), observation freshness by obs_seq,
element membership, navigate scope, the M5 fail-closed set, and the terminal
dispatch/wall budget checks."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import REAL_MIGRATIONS

from app.clock import utcnow_iso
from app.db import Database
from app.gate import GATE_REASONS, check_dispatch_budget, evaluate_action, wall_exceeded
from app.migrations import run_migrations
from app.next_action import AnyNextAction, parse_next_action

_TS = "2026-01-01T00:00:00.000Z"
GH = "https://github.com"
EX = "https://example.com"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "g.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _task(db: Database, tid: str = "t1", *, started_at: str | None = _TS,
          max_actions: int = 60, used_actions: int = 0, max_wall: int = 600) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,started_at) VALUES(?,'running',0,'t','i','api',"
            "?,?,?,?)", (tid, f"k-{tid}", _TS, _TS, started_at))
        c.execute(
            "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
            "max_actions,used_actions) VALUES(?,?,40,1000000,?,?)",
            (tid, max_wall, max_actions, used_actions))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1',?,'pod1',?)", (tid, _TS))


def _auth(db: Database, aid: str, origin: str, prefix: str, kind: str, ordinal: int,
          tid: str = "t1") -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,ordinal,"
            "granted_at) VALUES(?,?,?,?,?,?,?,?)",
            (aid, tid, kind, origin, prefix, f"label-{aid}", ordinal, _TS))


def _obs(db: Database, oid: str, url: str, seq: int, elements: tuple[str, ...] = (),
         tid: str = "t1", covering: str | None = None) -> None:
    sanitized = json.dumps({"url": url, "elements": [
        {"ref": e, "tag": "input", "type": "text", "text": e} for e in elements]})
    with db.transaction() as c:
        c.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,title,covering_target_ref,"
            "sanitized_json,created_at,obs_seq) VALUES(?,?,'rs1',?,'T',?,?,?,?)",
            (oid, tid, url, covering, sanitized, _TS, seq))


def _revoke(db: Database, aid: str) -> None:
    with db.transaction() as c:
        c.execute("UPDATE target_authorizations SET revoked_at=? WHERE id=?", (_TS, aid))


def _gate(db: Database, action: AnyNextAction, tid: str = "t1") -> object:
    with db.transaction() as c:
        return evaluate_action(c, tid, action)


def _a(**d: object) -> AnyNextAction:
    return parse_next_action(d)


def _std(db: Database) -> None:
    """A running task with an operator_provided GitHub auth + a system_configured
    example auth, and a latest observation on the GitHub releases page."""
    _task(db)
    _auth(db, "tgtA", GH, "/owner/repo", "operator_provided", 0)
    _auth(db, "tgtB", EX, "/", "system_configured", 1)
    _obs(db, "obs1", f"{GH}/owner/repo/releases", 1, elements=("e3", "e7"), covering="tgtA")


# --- control + fail-closed -----------------------------------------------------

def test_finish_and_give_up_allowed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    assert _gate(db, _a(type="finish", result={"summary": "done"})).allowed  # type: ignore[attr-defined]
    assert _gate(db, _a(type="give_up", reason="x")).allowed  # type: ignore[attr-defined]


def test_fail_closed_set(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    # fill_credential (M8) and request_handoff (M11) still fail closed (rejected).
    for action, reason in [
        (_a(type="fill_credential", target_ref="tgtA", observation_id="obs1", element="e3",
            credential_ref="pw"), "credentials_unavailable"),
        (_a(type="request_handoff", reason="captcha"), "handoff_unavailable"),
    ]:
        d = _gate(db, action)
        assert d.gate_decision == "rejected" and d.reason == reason  # type: ignore[attr-defined]
    # M6: download and request_target now enter the durable approval workflow
    # (approval_required), not a permanent rejection.
    for action, reason in [
        (_a(type="download", target_ref="tgtA", observation_id="obs1", element="e3"),
         "download_requires_approval"),
        (_a(type="request_target", url=f"{GH}/x", reason="r"), "request_target"),
    ]:
        d = _gate(db, action)
        assert d.gate_decision == "approval_required"  # type: ignore[attr-defined]
        assert d.reason == reason  # type: ignore[attr-defined]


# --- target authority ----------------------------------------------------------

def test_foreign_target_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    d = _gate(db, _a(type="click", target_ref="tgtZZZ", observation_id="obs1", element="e3"))
    assert d.reason == "foreign_target"  # type: ignore[attr-defined]


def test_cited_auth_not_covering_page_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    # tgtB (example.com) is active but does not cover the GitHub page.
    d = _gate(db, _a(type="click", target_ref="tgtB", observation_id="obs1", element="e3"))
    assert d.reason == "foreign_target"  # type: ignore[attr-defined]


def test_target_revoked_after_observation_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    # The observation was stored while tgtA was active; the operator revokes it AFTER.
    _revoke(db, "tgtA")
    d = _gate(db, _a(type="click", target_ref="tgtA", observation_id="obs1", element="e3"))
    assert d.allowed is False and d.reason == "target_revoked"  # type: ignore[attr-defined]


def test_navigate_in_scope_allowed_and_out_of_scope_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    ok = _gate(db, _a(type="navigate", target_ref="tgtA", url=f"{GH}/owner/repo/issues"))
    assert ok.allowed and ok.target_authorization_id == "tgtA"  # type: ignore[attr-defined]
    bad = _gate(db, _a(type="navigate", target_ref="tgtA", url=f"{GH}/other/repo"))
    assert bad.reason == "navigate_out_of_scope"  # type: ignore[attr-defined]


def test_unauthorized_page_rejects_element_action(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    _obs(db, "obs2", "https://evil.example.net/landing", 2, elements=("e1",))  # latest, uncovered
    d = _gate(db, _a(type="click", target_ref="tgtA", observation_id="obs2", element="e1"))
    assert d.reason == "page_unauthorized"  # type: ignore[attr-defined]


# --- observation freshness / elements ------------------------------------------

def test_stale_observation_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    _obs(db, "obs2", f"{GH}/owner/repo/releases", 2, elements=("e3",), covering="tgtA")  # newer
    d = _gate(db, _a(type="click", target_ref="tgtA", observation_id="obs1", element="e3"))
    assert d.reason == "stale_observation"  # type: ignore[attr-defined]


def test_unknown_element_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    d = _gate(db, _a(type="click", target_ref="tgtA", observation_id="obs1", element="e999"))
    assert d.reason == "unknown_element"  # type: ignore[attr-defined]


def test_valid_click_and_press_key_allowed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    click = _gate(db, _a(type="click", target_ref="tgtA", observation_id="obs1", element="e7"))
    assert click.allowed and click.observation_id == "obs1"  # type: ignore[attr-defined]
    pk = _gate(db, _a(type="press_key", target_ref="tgtA", key="Enter"))
    assert pk.allowed and pk.observation_id is None  # type: ignore[attr-defined]


# --- type submit fail-closed scope ---------------------------------------------

def test_type_submit_operator_allowed_but_system_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    # submit on the operator_provided target is allowed.
    ok = _gate(db, _a(type="type", target_ref="tgtA", observation_id="obs1", element="e3",
                      text="q", submit=True))
    assert ok.allowed  # type: ignore[attr-defined]
    # submit on a system_configured target requires approval (M6, Gate step 6).
    _obs(db, "obs2", f"{EX}/search", 2, elements=("e1",), covering="tgtB")
    bad = _gate(db, _a(type="type", target_ref="tgtB", observation_id="obs2", element="e1",
                       text="q", submit=True))
    assert bad.gate_decision == "approval_required"  # type: ignore[attr-defined]
    assert bad.reason == "submit_requires_approval"  # type: ignore[attr-defined]
    # same element without submit is allowed.
    ok2 = _gate(db, _a(type="type", target_ref="tgtB", observation_id="obs2", element="e1",
                       text="q", submit=False))
    assert ok2.allowed  # type: ignore[attr-defined]


def test_all_reasons_are_known_tokens(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _std(db)
    _obs(db, "obs2", "https://evil.example.net/x", 2, elements=("e1",))
    probes = [
        _a(type="click", target_ref="z", observation_id="obs2", element="e1"),
        _a(type="download", target_ref="tgtA", observation_id="obs2", element="e1"),
    ]
    for action in probes:
        d = _gate(db, action)
        if not d.allowed:  # type: ignore[attr-defined]
            assert d.reason in GATE_REASONS  # type: ignore[attr-defined]


# --- budget (terminal, on the allowed path) ------------------------------------

def test_dispatch_budget_actions_exhausted(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db, max_actions=2, used_actions=2)
    with db.transaction() as c:
        assert check_dispatch_budget(c, "t1", now_iso=utcnow_iso()) == "budget_actions_exceeded"


def test_dispatch_budget_wall_exceeded(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db, started_at="2000-01-01T00:00:00.000Z", max_wall=1)  # long past start
    with db.transaction() as c:
        assert check_dispatch_budget(c, "t1", now_iso=utcnow_iso()) == "budget_wall_exceeded"
        assert wall_exceeded(c, "t1", now_iso=utcnow_iso()) is True


def test_dispatch_budget_ok_within_limits(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db, max_actions=60, used_actions=1, started_at=_TS, max_wall=600)
    with db.transaction() as c:
        # now_iso only slightly after start -> within wall; actions under cap.
        assert check_dispatch_budget(c, "t1", now_iso="2026-01-01T00:00:05.000Z") is None
        assert wall_exceeded(c, "t1", now_iso="2026-01-01T00:00:05.000Z") is False
