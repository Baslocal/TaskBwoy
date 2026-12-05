"""M8 Coordinator credential service: metadata-only ingress (no value persisted or
logged), list/delete, and Gate step 4 (fill_credential) with first-use approval,
origin binding, and fail-closed on an unavailable Broker."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import approvals, dispatch
from app.api import register_api
from app.config import BudgetConfig
from app.credentials import CredentialService
from app.db import Database
from app.errors import (
    CredentialNotFound,
    CredentialsUnavailable,
    DuplicateCredential,
    InvalidRequest,
)
from app.gate import evaluate_action
from app.health import AppState
from app.migrations import run_migrations
from app.next_action import FillCredentialAction
from app.service_run import start_run
from app.tasks import TaskService

_TS = "2026-01-01T00:00:00.000Z"
SENTINEL = "SENTINEL-sq9f2k-never-persist"


class _FakeBroker:
    """In-memory stand-in for the Broker control client (what the Coordinator sees).
    Holds values like the real Broker store — the point of the tests is that the
    Coordinator DB/audit never contain them."""

    def __init__(self, *, healthy: bool = True) -> None:
        self.values: dict[str, dict[str, str]] = {}
        self._healthy = healthy
        self._n = 0

    def store(self, *, kind: str, value: str) -> str:
        self._n += 1
        bk = f"bk{self._n}"
        self.values[bk] = {"kind": kind, "value": value}
        return bk

    def delete(self, broker_key: str) -> bool:
        return self.values.pop(broker_key, None) is not None

    def is_healthy(self) -> bool:
        return self._healthy


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "c.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    start_run(db, "0.1.0")
    return db


# --------------------------------------------------------------------------- #
# Credential management
# --------------------------------------------------------------------------- #


def test_add_stores_metadata_only_value_never_in_db_or_audit(tmp_path: Path) -> None:
    db = _db(tmp_path)
    broker = _FakeBroker()
    svc = CredentialService(db, broker)  # type: ignore[arg-type]
    meta = svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value=SENTINEL)
    assert meta == {"name": "gh", "kind": "password",
                    "bound_origins": ["https://github.com"], "created_at": meta["created_at"]}
    # The value went to the Broker, not the Coordinator.
    assert any(v["value"] == SENTINEL for v in broker.values.values())
    # The sentinel must appear NOWHERE in the Coordinator database.
    dump = _dump_db_text(db)
    assert SENTINEL not in dump
    # Metadata row present; it holds an opaque broker_key, never the value.
    row = db.query_one("SELECT broker_key, bound_origins_json FROM credential_refs WHERE name='gh'")
    assert row["broker_key"] in broker.values
    assert SENTINEL not in row["broker_key"]


def test_add_duplicate_name_rejected(tmp_path: Path) -> None:
    svc = CredentialService(_db(tmp_path), _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://x.com"], value="a")
    with pytest.raises(DuplicateCredential):
        svc.add(name="gh", kind="username", bound_origins=["https://x.com"], value="b")


def test_add_without_broker_is_unavailable(tmp_path: Path) -> None:
    svc = CredentialService(_db(tmp_path), None)
    assert svc.enabled is False
    with pytest.raises(CredentialsUnavailable):
        svc.add(name="gh", kind="password", bound_origins=["https://x.com"], value="a")


def test_add_validation(tmp_path: Path) -> None:
    svc = CredentialService(_db(tmp_path), _FakeBroker())  # type: ignore[arg-type]
    with pytest.raises(InvalidRequest):
        svc.add(name="x", kind="bogus", bound_origins=["https://x.com"], value="a")
    with pytest.raises(InvalidRequest):
        svc.add(name="x", kind="password", bound_origins=["https://x.com"], value="")
    with pytest.raises(InvalidRequest):
        svc.add(name="x", kind="password", bound_origins=[], value="a")
    with pytest.raises(InvalidRequest):
        svc.add(name="x", kind="password", bound_origins=["not-a-url"], value="a")


def test_list_and_delete(tmp_path: Path) -> None:
    db = _db(tmp_path)
    broker = _FakeBroker()
    svc = CredentialService(db, broker)  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com/"], value="a")
    listed = svc.list_credentials()
    assert listed[0]["name"] == "gh" and "value" not in listed[0] and "broker_key" not in listed[0]
    assert svc.lookup_active("gh") is not None
    svc.delete("gh")
    assert svc.list_credentials() == []          # excluded once deleted
    assert svc.lookup_active("gh") is None        # no new grant possible
    assert broker.values == {}                    # value removed from the Broker too
    with pytest.raises(CredentialNotFound):
        svc.delete("gh")  # already deleted
    events = [r["event_type"] for r in db.query_all("SELECT event_type FROM audit_events")]
    assert "credential_created" in events and "credential_deleted" in events


def _dump_db_text(db: Database) -> str:
    chunks: list[str] = []
    for (name,) in [(r["name"],) for r in db.query_all(
            "SELECT name FROM sqlite_master WHERE type='table'")]:
        for row in db.query_all(f"SELECT * FROM {name}"):  # noqa: S608 - table names from schema
            chunks.append(" ".join("" if v is None else str(v) for v in tuple(row)))
    return "\n".join(chunks)


# --------------------------------------------------------------------------- #
# Gate step 4: fill_credential
# --------------------------------------------------------------------------- #


def _running_task_with_page(db: Database, *, origin: str = "https://github.com") -> str:
    tid = "tc"
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) VALUES(?,'running',0,'t','i','api','kc',"
                  "?,?)", (tid, _TS, _TS))
        c.execute("INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                  "ordinal,granted_at) VALUES('op',?,'operator_provided',?,'/','L',0,?)",
                  (tid, origin, _TS))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs',?,'pod',?)", (tid, _TS))
        sani = json.dumps({"url": f"{origin}/login", "elements": [{"ref": "e1", "tag": "input"}]})
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,title,"
                  "covering_target_ref,sanitized_json,created_at,obs_seq) "
                  "VALUES('o1',?,'rs',?,'T','op',?,?,1)", (tid, f"{origin}/login", sani, _TS))
    return tid


def _fill(cred_ref: str = "gh") -> FillCredentialAction:
    return FillCredentialAction(type="fill_credential", target_ref="op", observation_id="o1",
                                element="e1", credential_ref=cred_ref)


def test_gate_fill_credential_first_use_requires_approval(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    tid = _running_task_with_page(db)
    d = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True))
    assert d.approval_required and d.reason == "credential_requires_approval"
    assert d.credential_ref_id is not None and d.approval_kind == "action"


def test_gate_fill_credential_fail_closed_when_broker_down(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    tid = _running_task_with_page(db)
    # Broker unavailable -> credentials_unavailable (never allowed/approved).
    d = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=False))
    assert not d.allowed and not d.approval_required and d.reason == "credentials_unavailable"
    # Feature disabled -> same.
    d2 = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=False, broker_available=False))
    assert d2.reason == "credentials_unavailable"


def test_gate_fill_credential_unknown_and_origin_mismatch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://elsewhere.com"], value="a")
    tid = _running_task_with_page(db, origin="https://github.com")
    assert db.readonly(lambda c: evaluate_action(
        c, tid, _fill("nope"), credentials_enabled=True, broker_available=True)
    ).reason == "credential_not_found"
    # Bound to elsewhere.com, page is github.com -> origin mismatch.
    assert db.readonly(lambda c: evaluate_action(
        c, tid, _fill("gh"), credentials_enabled=True, broker_available=True)
    ).reason == "credential_origin_mismatch"


def test_gate_fill_credential_second_use_allowed_without_approval(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    tid = _running_task_with_page(db)
    cred_id = svc.lookup_active("gh").id  # type: ignore[union-attr]
    # Simulate a prior approved+used fill: an action + its grant for this (task, cred).
    with db.transaction() as c:
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mcp',?,'planner','default','anthropic','m','ok',1,'h',?)", (tid, _TS))
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                  "gate_decision,status,proposed_at,credential_ref_id) "
                  "VALUES('a_prev',?,1,'mcp','fill_credential','{}','allowed','accepted',?,?)",
                  (tid, _TS, cred_id))
        c.execute("INSERT INTO credential_grants(id,action_id,credential_ref_id,runner_session_id,"
                  "target_origin,issued_at,expires_at,outcome) "
                  "VALUES('g_prev','a_prev',?, 'rs','https://github.com',?,?,'filled')",
                  (cred_id, _TS, _TS))
    d = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True))
    assert d.allowed and not d.approval_required and d.credential_ref_id == cred_id


def _seed_prior_credential_use(db: Database, tid: str, cred_id: str) -> None:
    with db.transaction() as c:
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mcp',?,'planner','default','anthropic','m','ok',1,'h',?)", (tid, _TS))
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                  "gate_decision,status,proposed_at,credential_ref_id) "
                  "VALUES('a_prev',?,1,'mcp','fill_credential','{}','allowed','accepted',?,?)",
                  (tid, _TS, cred_id))
        c.execute("INSERT INTO credential_grants(id,action_id,credential_ref_id,runner_session_id,"
                  "target_origin,issued_at,expires_at,outcome) "
                  "VALUES('g_prev','a_prev',?, 'rs','https://github.com',?,?,'filled')",
                  (cred_id, _TS, _TS))


def test_gate_fill_credential_subsequent_use_still_honors_m7_and_always_require(
    tmp_path: Path,
) -> None:
    # Finding 3 regression: after the A4 first-use approval, a SUBSEQUENT credential
    # use must still be composed with Gate step 6 — an M7 skill origin/action raise or
    # [approval].always_require holds the action for approval; it is NOT silently
    # allowed. (Gate step 4 alone previously bypassed step 6 for fill_credential.)
    from app.gate import SkillRaise
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    tid = _running_task_with_page(db)  # page origin https://github.com
    cred_id = svc.lookup_active("gh").id  # type: ignore[union-attr]
    _seed_prior_credential_use(db, tid, cred_id)
    # (a) M7 skill raise on the page origin -> approval required (not allowed).
    raise_origin = SkillRaise(action_types=frozenset(), origins=frozenset({"https://github.com"}))
    d = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True, skill_raise=raise_origin))
    assert d.approval_required and not d.allowed
    assert d.reason == "skill_requires_approval" and d.credential_ref_id == cred_id
    # (b) M7 skill raise on the action type -> approval required.
    raise_type = SkillRaise(action_types=frozenset({"fill_credential"}), origins=frozenset())
    d2 = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True, skill_raise=raise_type))
    assert d2.approval_required and d2.reason == "skill_requires_approval"
    # (c) [approval].always_require including fill_credential -> approval required.
    d3 = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True,
        always_require=frozenset({"fill_credential"})))
    assert d3.approval_required and d3.reason == "always_require"
    # (d) no applicable raise -> ordinary A4 subsequent-use behavior (allowed).
    d4 = db.readonly(lambda c: evaluate_action(
        c, tid, _fill(), credentials_enabled=True, broker_available=True))
    assert d4.allowed and not d4.approval_required


# --------------------------------------------------------------------------- #
# API surface (ingress / list / delete) + leakage
# --------------------------------------------------------------------------- #


def _client(db: Database, broker: _FakeBroker | None) -> tuple[TestClient, AppState]:
    app = FastAPI()
    run = db.query_one("SELECT id FROM service_runs ORDER BY started_at DESC LIMIT 1")
    state = AppState(db=db, app_version="0.1.0", schema_version=8,
                     service_run_id=run["id"] if run else "r", previous_run_unclean=False,
                     previous_run_id=None, started_monotonic=time.monotonic())
    state.credentials = CredentialService(db, broker)  # type: ignore[arg-type]
    register_api(app, state, TaskService(db, BudgetConfig(), []))
    return TestClient(app), state


def test_api_ingress_list_delete_and_no_leak(tmp_path: Path) -> None:
    db = _db(tmp_path)
    broker = _FakeBroker()
    client, _ = _client(db, broker)
    r = client.post("/v1/credentials", json={
        "name": "gh", "kind": "password", "bound_origins": ["https://github.com"],
        "value": SENTINEL})
    assert r.status_code == 201
    assert r.json()["name"] == "gh" and "value" not in r.json()
    # Ingress value reached the Broker, never the Coordinator DB/audit.
    assert any(v["value"] == SENTINEL for v in broker.values.values())
    assert SENTINEL not in _dump_db_text(db)
    body = client.get("/v1/credentials").json()
    assert body["credentials"][0]["name"] == "gh" and "value" not in body["credentials"][0]
    assert client.delete("/v1/credentials/gh").status_code == 200
    assert client.get("/v1/credentials").json()["credentials"] == []


def test_api_credentials_unavailable_when_disabled(tmp_path: Path) -> None:
    client, _ = _client(_db(tmp_path), None)
    assert client.get("/v1/credentials").status_code == 503
    assert client.post("/v1/credentials", json={
        "name": "x", "kind": "password", "bound_origins": ["https://x.com"],
        "value": "v"}).status_code == 503


def test_health_credentials_subsystem(tmp_path: Path) -> None:
    from app.health import health_payload
    db = _db(tmp_path)
    _, state_up = _client(db, _FakeBroker(healthy=True))
    state_up.phase = state_up.phase.__class__.RUNNING
    body, _ = health_payload(state_up)
    assert body["subsystems"]["credentials"]["status"] == "healthy"
    _, state_down = _client(db, _FakeBroker(healthy=False))
    state_down.phase = state_down.phase.__class__.RUNNING
    body2, _ = health_payload(state_down)
    assert body2["subsystems"]["credentials"]["status"] == "degraded"
    assert body2["status"] == "degraded"  # Broker down degrades overall (never 503)


# --------------------------------------------------------------------------- #
# Grant lifecycle (fill-time metadata) + recovery
# --------------------------------------------------------------------------- #


def _grant_broker() -> _FakeBroker:
    from app.broker_client import GrantHandle

    class _GB(_FakeBroker):
        def __init__(self) -> None:
            super().__init__()
            self._g = 0
            self.revoked: list[str] = []

        def issue_grant(self, *, broker_key: str, task_id: str, runner_session_id: str,
                        origin: str, ttl_sec: int) -> GrantHandle:
            self._g += 1
            return GrantHandle(grant_id=f"grant{self._g}", expires_at="2026-01-01T00:00:30.000Z")

        def revoke_grants(self, runner_session_id: str) -> int:
            self.revoked.append(runner_session_id)
            return 1

    return _GB()


def _seed_fill_action(db: Database, cred_id: str, *, action_id: str = "afill") -> None:
    with db.transaction() as c:
        if not c.execute("SELECT 1 FROM tasks WHERE id='t'").fetchone():
            c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                      "submission_key,created_at,updated_at) VALUES('t','running',0,'t','i','api',"
                      "'k',?,?)", (_TS, _TS))
            c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                      "VALUES('rs','t','pod',?)", (_TS,))
            c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                      "reserved_cost_micro_usd,prompt_sha256,created_at) "
                      "VALUES('mc','t','planner','default','anthropic','m','ok',1,'h',?)", (_TS,))
        c.execute("INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                  "gate_decision,status,proposed_at,credential_ref_id) VALUES(?,'t',1,'mc',"
                  "'fill_credential','{}','allowed','dispatched',?,?)", (action_id, _TS, cred_id))


def test_issue_and_settle_grant(tmp_path: Path) -> None:
    db = _db(tmp_path)
    broker = _grant_broker()
    svc = CredentialService(db, broker)  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="pw")
    cred_id = svc.lookup_active("gh").id  # type: ignore[union-attr]
    _seed_fill_action(db, cred_id)
    gid = svc.issue_grant(action_id="afill", credential_ref_id=cred_id, task_id="t",
                          runner_session_id="rs", origin="https://github.com", ttl_sec=30)
    assert gid == "grant1"
    row = db.query_one("SELECT outcome, runner_session_id, target_origin FROM credential_grants "
                       "WHERE id='grant1'")
    assert row["outcome"] is None and row["runner_session_id"] == "rs"
    svc.settle_grant(action_id="afill", task_id="t", outcome="filled")
    row2 = db.query_one("SELECT outcome FROM credential_grants WHERE id='grant1'")
    assert row2["outcome"] == "filled"
    assert db.query_one("SELECT last_used_at FROM credential_refs WHERE id=?",
                        (cred_id,))["last_used_at"] is not None
    events = [r["event_type"] for r in db.query_all("SELECT event_type FROM audit_events")]
    assert "credential_grant_issued" in events and "credential_grant_finished" in events


def test_revoke_session_grants(tmp_path: Path) -> None:
    db = _db(tmp_path)
    broker = _grant_broker()
    svc = CredentialService(db, broker)  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="pw")
    cred_id = svc.lookup_active("gh").id  # type: ignore[union-attr]
    _seed_fill_action(db, cred_id)
    svc.issue_grant(action_id="afill", credential_ref_id=cred_id, task_id="t",
                    runner_session_id="rs", origin="https://github.com", ttl_sec=30)
    assert svc.revoke_session_grants("rs") == 1
    assert "rs" in broker.revoked  # the Broker was asked to drop its in-memory grant
    assert db.query_one("SELECT outcome FROM credential_grants WHERE id='grant1'")["outcome"] \
        == "revoked"


def _seed_open_grant(db: Database, *, broker: _FakeBroker | None = None) -> str:
    svc = CredentialService(db, broker or _grant_broker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="pw")
    cred_id = svc.lookup_active("gh").id  # type: ignore[union-attr]
    _seed_fill_action(db, cred_id)
    svc.issue_grant(action_id="afill", credential_ref_id=cred_id, task_id="t",
                    runner_session_id="rs", origin="https://github.com", ttl_sec=30)
    return cred_id


def test_recover_open_grants_contacts_broker_and_settles(tmp_path: Path) -> None:
    # Finding 2 regression: a Coordinator-only restart must ASK the running Broker to
    # revoke the session's grants (not just mark the DB), then settle the durable rows.
    from app import dispatch
    db = _db(tmp_path)
    broker = _grant_broker()
    _seed_open_grant(db, broker=broker)
    settled, unresolved = dispatch.recover_open_grants(db, broker)  # type: ignore[arg-type]
    assert (settled, unresolved) == (1, 0)
    assert "rs" in broker.revoked  # the Broker was actually told to revoke the session
    assert db.query_one("SELECT outcome FROM credential_grants WHERE id='grant1'")["outcome"] \
        == "revoked"
    assert dispatch.recover_open_grants(db, broker) == (0, 0)  # idempotent


def test_recover_open_grants_broker_unreachable_leaves_open(tmp_path: Path) -> None:
    # Finding 2 regression: if the Broker cannot be contacted at restart, the grant is
    # NOT falsely reported revoked — it stays open (fail closed), so a grant that might
    # still be redeemable in a running Broker is never durably marked revoked in error.
    from app import dispatch
    from app.broker_client import BrokerUnavailableError

    class _DownBroker(_FakeBroker):
        def revoke_grants(self, runner_session_id: str) -> int:
            raise BrokerUnavailableError("broker down")

    db = _db(tmp_path)
    issue_broker = _grant_broker()
    _seed_open_grant(db, broker=issue_broker)
    settled, unresolved = dispatch.recover_open_grants(db, _DownBroker())  # type: ignore[arg-type]
    assert (settled, unresolved) == (0, 1)
    assert db.query_one("SELECT outcome FROM credential_grants WHERE id='grant1'")["outcome"] \
        is None  # left OPEN, not falsely revoked


# --------------------------------------------------------------------------- #
# Regression: the approval re-derivation path must carry the credential context,
# or every approved fill_credential fails closed (credentials_unavailable) and no
# credential fill can ever dispatch. Caught by the real-host M8 login acceptance.
# --------------------------------------------------------------------------- #


def _await_fill_approval(db: Database) -> str:
    """Set up a running task + first-use fill_credential held for approval; return
    the pending approval id."""
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    tid = _running_task_with_page(db)  # origin https://github.com, obs 'o1' elem 'e1'
    with db.transaction() as c:
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc',?,'planner','default','anthropic','m','ok',1,'h',?)", (tid, _TS))
    commit = dispatch.gate_and_commit(
        db, task_id=tid, action=_fill("gh"), planner_call_id="mc", now_iso=_TS,
        credentials_enabled=True, broker_available=True)
    assert commit.kind == "awaiting_approval"
    st = db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"]
    assert st == "awaiting_approval"
    return str(db.query_one(
        "SELECT id FROM approvals WHERE task_id=? AND state='pending'", (tid,))["id"])


def test_approve_fill_credential_dispatches_with_credential_context(tmp_path: Path) -> None:
    # The fix: approving a held fill_credential must re-derive step 4 with the real
    # credentials-enabled / Broker-reachable facts and DISPATCH (not fail closed).
    db = _db(tmp_path)
    apid = _await_fill_approval(db)
    result = approvals.approve(db, approval_id=apid, now_iso=_TS, via="cli",
                               credentials_enabled=True, broker_available=True)
    assert result.kind == "action"
    act = db.query_one("SELECT status, gate_decision FROM actions WHERE id=?", (result.action_id,))
    assert act["status"] == "dispatched"  # would be 'rejected' with the bug
    assert db.query_one("SELECT state FROM tasks WHERE id='tc'")["state"] == "running"
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (apid,))["state"] == "approved"


def test_approve_fill_credential_fails_closed_when_broker_unreachable(tmp_path: Path) -> None:
    # Documents the fail-closed branch: if the Broker is genuinely unreachable at
    # approval time, re-derivation rejects credentials_unavailable and the action
    # becomes planner feedback (no stale dispatch) — same rule as the planning path.
    db = _db(tmp_path)
    apid = _await_fill_approval(db)
    approvals.approve(db, approval_id=apid, now_iso=_TS, via="cli",
                      credentials_enabled=True, broker_available=False)
    act = db.query_one("SELECT status, gate_decision, gate_reason FROM actions "
                       "WHERE task_id='tc' AND action_type='fill_credential'")
    assert act["status"] == "rejected" and act["gate_reason"] == "credentials_unavailable"
    assert db.query_one("SELECT state FROM tasks WHERE id='tc'")["state"] == "running"


def test_randomized_credential_values_never_reach_sinks(
    tmp_path: Path, caplog,  # type: ignore[no-untyped-def]
) -> None:
    """Frozen M8 requirement: a randomized leakage scan finds no credential value in
    the Coordinator DB, logs, audit, model payloads, or sanitized observations
    (distinct random values each iteration, so a pass cannot be a fixed-sentinel
    coincidence). The executor-frame sink is covered by the real-Chromium
    tests/test_m8_login_e2e.py and tests/test_m4_actions.py."""
    import logging
    import secrets

    from app.context import build_planner_messages
    from app.observations import ObservationSanitizer, RawObservation, StoredObservation
    db = _db(tmp_path)
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    sani = ObservationSanitizer()
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) VALUES('tr','running',0,'t','log in',"
                  "'api','k',?,?)", (_TS, _TS))
    with caplog.at_level(logging.DEBUG):
        for i in range(8):
            v = "RND-" + secrets.token_hex(16)  # distinct, high-entropy, per iteration
            svc.add(name=f"cred{i}", kind="username", bound_origins=["https://x.test"], value=v)
            # (1) Coordinator SQLite + audit: ingress persisted METADATA only.
            for tbl in ("credential_refs", "credential_grants", "audit_events", "actions",
                        "model_calls", "observations", "tasks"):
                for row in db.query_all(f"SELECT * FROM {tbl}"):
                    for cell in row:  # sqlite3.Row iterates its values
                        if isinstance(cell, str):
                            assert v not in cell, f"leak: {v} in {tbl}"
            # (2) sanitized observation: a filled NON-password field value is masked.
            raw = RawObservation(url="https://x.test/f", title="t", text="body",
                                 elements=[{"ref": "o1-e1", "tag": "input", "type": "text",
                                            "name": "user", "value": v, "is_password": False}])
            res = sani.sanitize(raw)
            assert v not in res.observation.model_dump_json()
            assert res.observation.elements[0].value is None
            # (3) model payload: the Context Builder message the planner/model receives
            # (sanitized observation + credential NAMES, never values) omits the value.
            obs = StoredObservation(
                id="o1", task_id="tr", runner_session_id="rs", url="https://x.test/f",
                title="t", covering_target_ref=None,
                sanitized_json=res.observation.model_dump_json(),
                screenshot_path=None, created_at=_TS, action_id=None, obs_seq=1)
            msgs = build_planner_messages(db, task_id="tr", instructions="log in",
                                          latest_observation=obs,
                                          available_credentials=svc.list_credentials())
            assert v not in "".join(m["content"] for m in msgs)
    # (4) logs: no credential value appears in any emitted log record (every random
    # value is prefixed "RND-", so its absence in all records proves none was logged).
    assert "RND-" not in caplog.text, "a credential value reached the logs"


def test_noncredential_action_proceeds_while_broker_down(tmp_path: Path) -> None:
    """Frozen M8 requirement: Broker down -> credentials_unavailable, OTHER WORK
    CONTINUES. A non-credential action is unaffected by Broker availability and still
    gates 'allowed', while a fill_credential on the same task fails closed."""
    from app.next_action import NavigateAction
    db = _db(tmp_path)
    tid = _running_task_with_page(db)  # auth 'op' origin https://github.com, prefix '/'
    nav = NavigateAction(type="navigate", target_ref="op", url="https://github.com/owner/repo")
    # Broker unavailable must NOT block an ordinary action.
    d = db.readonly(lambda c: evaluate_action(
        c, tid, nav, credentials_enabled=True, broker_available=False))
    assert d.allowed and not d.approval_required and d.reason is None
    # Contrast: a credential action on the same task fails closed while the Broker is down.
    svc = CredentialService(db, _FakeBroker())  # type: ignore[arg-type]
    svc.add(name="gh", kind="password", bound_origins=["https://github.com"], value="a")
    d2 = db.readonly(lambda c: evaluate_action(
        c, tid, _fill("gh"), credentials_enabled=True, broker_available=False))
    assert d2.reason == "credentials_unavailable" and not d2.allowed
