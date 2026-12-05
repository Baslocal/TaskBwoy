"""M5 planner-loop integration (fake runner + fake LiteLLM transport, no real
provider, no real browser). Covers a multi-step task completing through
plan→gate→execute→observe→finish→verify, the verifier rejection loop, invalid
output retried then failed, a budget trip, a Gate rejection fed back, and runner
loss → outcome_unknown."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app import audit, dispatch
from app.artifacts import ArtifactStore
from app.clock import utcnow_iso
from app.config import ModelPurposes, ModelRoute, ModelsConfig, RouteEntry
from app.db import Database
from app.gateway import GatewayResponse, ModelGateway, ProviderError
from app.migrations import run_migrations
from app.next_action import parse_next_action
from app.observations import ObservationStore
from app.planner import PlannerLoop
from app.state import TaskState
from app.tasks import transition_task_tx
from app.uds import ChannelError

_TS = "2026-01-01T00:00:00.000Z"
GH = "https://github.com"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "loop.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _seed_running(db: Database, *, max_model_calls: int = 40, max_actions: int = 60) -> None:
    sj = json.dumps({"url": f"{GH}/o/r/x", "elements": [{"ref": "e1", "tag": "a"}]})
    started = utcnow_iso()  # recent, so the real-time wall budget is not already blown
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,started_at) VALUES('t1','running',0,'t',"
            "'summarize releases','api','k',?,?,?)", (_TS, _TS, started))
        c.execute(
            "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
            "max_actions) VALUES('t1',600,?,1000000,?)", (max_model_calls, max_actions))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (_TS,))
        c.execute("INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                  "ordinal,granted_at) VALUES('tgtA','t1','operator_provided',?,'/o/r','L',0,?)",
                  (GH, _TS))
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,covering_target_ref,"
                  "sanitized_json,created_at,obs_seq) VALUES('obs1','t1','rs1',?,'tgtA',?,?,1)",
                  (f"{GH}/o/r/x", sj, _TS))


def _models() -> ModelsConfig:
    return ModelsConfig(
        max_attempts=1, max_invalid_output_retries=2,
        routes={
            "default": ModelRoute(entries=[RouteEntry(provider="anthropic", model="plan",
                                                      max_call_cost_micro_usd=200000)]),
            "verify": ModelRoute(entries=[RouteEntry(provider="anthropic", model="verify",
                                                     max_call_cost_micro_usd=50000)]),
        },
        purposes=ModelPurposes(planner="default", verifier="verify"))


class ScriptTransport:
    """Fake LiteLLM transport: pops a planner script item for a planner-route call;
    for a verify-route call walks a verifier list (repeating the last entry), so a
    transient malformed verdict can be scripted before a valid one. ``cost_usd``
    lets a test drive the overspend path."""

    def __init__(self, planner: list[str],
                 verifier: str | list[str] = '{"verdict":"accepted","reason":"ok"}',
                 *, cost_usd: float = 0.0):
        self._planner = list(planner)
        self._verifier = list(verifier) if isinstance(verifier, list) else [verifier]
        self._cost = cost_usd
        self.planner_calls = 0
        self.verifier_calls = 0

    async def __call__(self, model: str, messages: list[dict[str, str]], api_key: str,
                       timeout: float) -> GatewayResponse:
        if "verify" in model:
            text = self._verifier[min(self.verifier_calls, len(self._verifier) - 1)]
            self.verifier_calls += 1
        else:
            text = self._planner.pop(0)
            self.planner_calls += 1
        return GatewayResponse(text=text, input_tokens=1, output_tokens=1, cost_usd=self._cost)


class FakeSession:
    def __init__(self, sid: str) -> None:
        self.id = sid


class FakeManager:
    def __init__(self, responses: list[object], session_id: str | None = "rs1") -> None:
        self._responses = responses
        self._sid = session_id
        self.exec_calls: list[tuple[str, dict[str, object]]] = []
        self.release_calls: list[str] = []

    async def release(self, task_id: str) -> None:
        self.release_calls.append(task_id)

    def active_session(self, task_id: str) -> FakeSession | None:
        return FakeSession(self._sid) if self._sid else None

    def has_live_session(self, task_id: str) -> bool:
        return self._sid is not None

    async def execute_action(self, task_id: str, action_id: str, action: dict[str, object], *,
                             action_timeout_sec: float) -> dict[str, object]:
        self.exec_calls.append((action_id, dict(action)))
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp  # type: ignore[return-value]


def _exec_ok(url: str, elements: tuple[str, ...] = ()) -> dict[str, object]:
    return {"status": "succeeded", "final_url": url,
            "observation": {"url": url, "title": "P",
                            "elements": [{"ref": e, "tag": "a", "text": e} for e in elements]}}


def _exec_ok_with_shot(url: str, elements: tuple[str, ...] = ()) -> dict[str, object]:
    """Like _exec_ok but the observation carries a (tiny, valid) screenshot so the
    planner writes a screenshot artifact for it."""
    d = _exec_ok(url, elements)
    obs = d["observation"]
    assert isinstance(obs, dict)
    obs["screenshot_b64"] = base64.b64encode(b"\x89PNG-fake-screenshot").decode()
    return d


class FakeArtifacts:
    """Duck-typed ArtifactStore: records the paths written and removed so a test can
    assert orphan-screenshot cleanup without touching the filesystem."""

    def __init__(self) -> None:
        self.written: list[str] = []
        self.removed: list[str] = []

    def write_screenshot(self, task_id: str, obs_id: str, data: bytes) -> str:
        path = f"/fake/{task_id}/{obs_id}.png"
        self.written.append(path)
        return path

    def remove(self, path: str) -> None:
        self.removed.append(path)


class VerifierFailsTransport(ScriptTransport):
    """A ScriptTransport whose verify-route calls always raise ProviderError (so the
    verifier route exhausts -> ModelUnavailableError), while planner calls behave
    normally."""

    async def __call__(self, model: str, messages: list[dict[str, str]], api_key: str,
                       timeout: float) -> GatewayResponse:
        if "verify" in model:
            self.verifier_calls += 1
            raise ProviderError("verify provider down")
        return await super().__call__(model, messages, api_key, timeout)


def _loop(db: Database, tmp_path: Path, transport: ScriptTransport,
          manager: FakeManager) -> PlannerLoop:
    gw = ModelGateway(db, _models(), api_keys={"anthropic": "k"}, transport=transport)
    return PlannerLoop(db, manager, gw, _models(), ArtifactStore(str(tmp_path / "art")),
                       ObservationStore(db), action_timeout_sec=5.0, poll_sec=0.01)


async def _drain(loop: PlannerLoop, limit: int = 12) -> None:
    for _ in range(limit):
        if not await loop.run_once():
            return


def _state(db: Database) -> str:
    return db.query_one("SELECT state FROM tasks WHERE id='t1'")["state"]


def _reason(db: Database) -> str:
    return db.query_one("SELECT state_reason FROM tasks WHERE id='t1'")["state_reason"]


def _abort(db: Database) -> None:
    """A real operator abort: running -> aborted."""
    with db.transaction() as c:
        transition_task_tx(c, task_id="t1", to=TaskState.ABORTED, reason="operator_abort",
                           actor="operator")


async def test_multi_step_task_completes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/releases"})
    finish = json.dumps({"type": "finish", "result": {"summary": "two breaking changes"}})
    transport = ScriptTransport([navigate, finish])
    manager = FakeManager([_exec_ok(f"{GH}/o/r/releases", ("e2",))])
    await _drain(_loop(db, tmp_path, transport, manager))
    assert _state(db) == "completed"
    result = db.query_one("SELECT result_json FROM tasks WHERE id='t1'")["result_json"]
    assert "two breaking changes" in result
    # one navigate action (succeeded) + one finish action (accepted)
    rows = db.query_all("SELECT action_type, status FROM actions ORDER BY seq")
    assert [(r["action_type"], r["status"]) for r in rows] == [
        ("navigate", "succeeded"), ("finish", "accepted")]
    assert db.query_one("SELECT verdict FROM completion_checks")["verdict"] == "accepted"
    # a second observation was stored for the navigate result
    assert db.query_one("SELECT COUNT(*) n FROM observations WHERE task_id='t1'")["n"] == 2
    assert transport.verifier_calls == 1
    # Acceptance: the audit log reads as an ordered transcript of the decisions.
    events = [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events WHERE task_id='t1' ORDER BY id")]
    assert events == ["action_gated", "action_dispatched", "action_finished",
                      "action_gated", "completion_checked", "task_state_changed"]
    assert db.readonly(audit.verify_chain).ok


async def test_runner_released_when_task_reaches_terminal(tmp_path: Path) -> None:
    # Regression: the planner must release the task's runner once the task reaches a
    # terminal state, so a finished task does not strand an idle runner holding the
    # max_concurrent slot (which would starve every later task until a restart).
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    manager = FakeManager([])  # no browser action needed; planner finishes immediately
    await _drain(_loop(db, tmp_path, ScriptTransport([finish]), manager))
    assert _state(db) == "completed"
    # the runner for the now-terminal task was released exactly once
    assert manager.release_calls == ["t1"]


async def test_runner_released_when_task_fails_verification(tmp_path: Path) -> None:
    # The release also happens on a terminal *failure* (verification_failed), not only
    # on success — the slot must free either way.
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "x"}})
    # verify route always fails -> fail_during_verification -> task failed (terminal)
    transport = VerifierFailsTransport([finish, finish, finish])
    manager = FakeManager([])
    await _drain(_loop(db, tmp_path, transport, manager))
    assert _state(db) == "failed"
    assert "t1" in manager.release_calls


async def test_verifier_rejection_loop_then_failed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "maybe"}})
    transport = ScriptTransport([finish, finish], verifier='{"verdict":"rejected","reason":"no"}')
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "failed"
    assert _reason(db) == "verification_failed"
    rej = db.query_one("SELECT COUNT(*) n FROM completion_checks WHERE verdict='rejected'")["n"]
    assert rej == 2


async def test_invalid_output_retried_then_failed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    transport = ScriptTransport(["not json", "still not", "nope either"])  # 3 = retries(2)+1
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "failed"
    assert _reason(db) == "planner_invalid_output"
    # each attempt was a provider call, relabeled invalid_output
    inv = db.query_one("SELECT COUNT(*) n FROM model_calls WHERE outcome='invalid_output'")["n"]
    assert inv == 3


async def test_model_calls_budget_trips(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db, max_model_calls=1)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    transport = ScriptTransport([navigate])  # only one planner call possible
    manager = FakeManager([_exec_ok(f"{GH}/o/r/a")])
    await _drain(_loop(db, tmp_path, transport, manager))
    assert _state(db) == "failed"
    assert _reason(db) == "budget_model_calls_exceeded"


async def test_gate_rejection_fed_back_then_recovers(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    bad = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": "https://evil.example/x"})
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    transport = ScriptTransport([bad, finish])
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    # first action rejected (out of scope), task stayed running, then finished+verified
    rows = db.query_all("SELECT action_type, status, gate_reason FROM actions ORDER BY seq")
    assert rows[0]["status"] == "rejected" and rows[0]["gate_reason"] == "navigate_out_of_scope"
    assert _state(db) == "completed"


async def test_runner_loss_marks_outcome_unknown(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    transport = ScriptTransport([navigate])
    manager = FakeManager([ChannelError("runner gone")])
    await _drain(_loop(db, tmp_path, transport, manager))
    assert _state(db) == "failed"
    assert _reason(db) == "runner_lost"
    act = db.query_one("SELECT status FROM actions WHERE action_type='navigate'")
    assert act["status"] == "outcome_unknown"  # never re-dispatched


async def test_executor_failed_with_observation_replans(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    transport = ScriptTransport([navigate, finish])
    failed = {"status": "failed", "final_url": f"{GH}/o/r/a", "error_code": "timeout",
              "observation": {"url": f"{GH}/o/r/a", "title": "P", "elements": []}}
    await _drain(_loop(db, tmp_path, transport, FakeManager([failed])))
    # the failed navigate still stored an observation and the task kept going to finish
    rows = db.query_all("SELECT action_type, status FROM actions ORDER BY seq")
    assert ("navigate", "failed") in [(r["action_type"], r["status"]) for r in rows]
    assert db.query_one("SELECT COUNT(*) n FROM observations WHERE task_id='t1'")["n"] == 2
    assert _state(db) == "completed"


async def test_executor_no_observation_marks_failed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    give_up = json.dumps({"type": "give_up", "reason": "no page"})
    transport = ScriptTransport([navigate, give_up])
    no_obs = {"status": "failed", "final_url": None, "error_code": "crash"}  # no observation
    await _drain(_loop(db, tmp_path, transport, FakeManager([no_obs])))
    nav = db.query_one("SELECT status FROM actions WHERE action_type='navigate'")
    assert nav["status"] == "failed"
    # no second observation was stored (nothing storable came back)
    assert db.query_one("SELECT COUNT(*) n FROM observations WHERE task_id='t1'")["n"] == 1
    assert _state(db) == "failed"  # give_up


async def test_crash_orphan_task_not_resumed(tmp_path: Path) -> None:
    # The HIGH review finding: a running task whose runner is not live (crash
    # orphan) must NOT be resumed by the planner — no model call, no action, no
    # false completion. It is left to A6 runner reconciliation to abort.
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    transport = ScriptTransport([finish])  # would complete the task if (wrongly) resumed
    loop = _loop(db, tmp_path, transport, FakeManager([], session_id=None))  # no live session
    assert await loop.run_once() is False  # not claimed
    assert _state(db) == "running"  # left for reconcile, never completed/failed here
    assert db.query_all("SELECT id FROM actions") == []  # no action planned
    assert transport.planner_calls == 0 and transport.verifier_calls == 0  # no budget spent


async def test_loop_lifecycle_idle_then_stops(tmp_path: Path) -> None:
    # Deterministic loop()/stop() lifecycle: with no runnable task the loop idles on
    # its poll wait; stop() ends it promptly. (The work path is covered determinis-
    # tically by run_once via _drain, so this avoids any wall-clock race.)
    import asyncio

    db = _db(tmp_path)  # no running task seeded
    loop = _loop(db, tmp_path, ScriptTransport([]), FakeManager([]))
    task = asyncio.create_task(loop.loop())
    await asyncio.sleep(0)  # let loop() start and reach its idle wait
    await asyncio.sleep(0)
    loop.stop()
    await asyncio.wait_for(task, timeout=2.0)
    assert task.done() and not task.cancelled()


async def test_verifier_persistent_invalid_output_fails(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "x"}})
    # Verifier always malformed: each verify() re-requests (max_invalid_output_retries
    # =2 -> 3 calls) before returning verifier_invalid_output; 2 finish attempts ->
    # 2 rejections -> verification_failed.
    transport = ScriptTransport([finish, finish], verifier=["not a verdict"])
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "failed" and _reason(db) == "verification_failed"
    inv = db.query_one("SELECT COUNT(*) n FROM model_calls "
                       "WHERE purpose='verifier' AND outcome='invalid_output'")["n"]
    assert inv == 6  # 2 verify rounds x (2 retries + 1)


async def test_verifier_transient_invalid_output_recovers(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    # One malformed verdict, then a valid accept on retry -> the task COMPLETES
    # (a transient parse failure is not conflated with a rejection).
    transport = ScriptTransport(
        [finish], verifier=["garbage", '{"verdict":"accepted","reason":"ok"}'])
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "completed"
    assert transport.verifier_calls == 2  # one retry
    rej = db.query_one("SELECT COUNT(*) n FROM completion_checks WHERE verdict='rejected'")["n"]
    assert rej == 0


async def test_overspend_after_final_call_fails_task(tmp_path: Path) -> None:
    # The overspend rule: a settled ACTUAL cost over max fails the task even on the
    # final call. max_cost 250000; the entry cap reserves 200000 (reservation ok);
    # the provider then charges 0.3 USD (300000 micro) -> used_cost overshoots -> fail.
    db = _db(tmp_path)
    _seed_running(db, max_model_calls=40)
    with db.transaction() as c:
        c.execute("UPDATE task_budgets SET max_cost_micro_usd=250000 WHERE task_id='t1'")
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    transport = ScriptTransport([navigate], cost_usd=0.3)  # 300000 micro actual
    await _drain(_loop(db, tmp_path, transport, FakeManager([_exec_ok(f"{GH}/o/r/a")])))
    assert _state(db) == "failed" and _reason(db) == "budget_cost_exceeded"
    mc = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls WHERE purpose='planner'")
    assert mc["outcome"] == "ok" and mc["cost_micro_usd"] == 300000  # recorded truthfully


async def test_planner_json_in_code_fence_is_parsed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    fenced = "```json\n" + json.dumps(
        {"type": "finish", "result": {"summary": "done"}}) + "\n```"
    await _drain(_loop(db, tmp_path, ScriptTransport([fenced]), FakeManager([])))
    assert _state(db) == "completed"


async def test_wall_budget_trips_in_loop(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_running(db)
    # Backdate the wall origin far past max_wall_sec so the first cycle trips it.
    with db.transaction() as c:
        c.execute("UPDATE tasks SET started_at='2000-01-01T00:00:00.000Z' WHERE id='t1'")
        c.execute("UPDATE task_budgets SET max_wall_sec=1 WHERE task_id='t1'")
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    transport = ScriptTransport([navigate])
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "failed" and _reason(db) == "budget_wall_exceeded"
    assert transport.planner_calls == 0  # wall checked BEFORE the model call


async def test_no_observation_uncovered_final_url_fails_closed(tmp_path: Path) -> None:
    # Authority fix: a failed action that moved the browser to an UNcovered page and
    # returned no observation must fail the task (observation_lost), not let the next
    # cycle gate press_key/scroll against the stale (authorized) observation.
    db = _db(tmp_path)
    _seed_running(db)
    click = json.dumps({"type": "click", "target_ref": "tgtA", "observation_id": "obs1",
                        "element": "e1"})
    moved = {"status": "failed", "final_url": "https://evil.example.net/x", "observation": None}
    await _drain(_loop(db, tmp_path, ScriptTransport([click]), FakeManager([moved])))
    assert _state(db) == "failed" and _reason(db) == "observation_lost"
    cs = db.query_one("SELECT status FROM actions WHERE action_type='click'")["status"]
    assert cs == "failed"
    assert db.query_one("SELECT COUNT(*) n FROM observations WHERE task_id='t1'")["n"] == 1


async def test_no_observation_fails_closed_even_when_final_url_covered(tmp_path: Path) -> None:
    # Fix #2 (strict fail-closed): even when the final URL is still covered, a
    # no-usable-observation result means the Coordinator cannot vouch for the live
    # page, so the task fails observation_lost rather than continuing against the
    # stale observation. The scripted give_up is never reached.
    db = _db(tmp_path)
    _seed_running(db)
    click = json.dumps({"type": "click", "target_ref": "tgtA", "observation_id": "obs1",
                        "element": "e1"})
    give_up = json.dumps({"type": "give_up", "reason": "cannot see page"})
    moved = {"status": "failed", "final_url": f"{GH}/o/r/other", "observation": None}  # covered
    transport = ScriptTransport([click, give_up])
    await _drain(_loop(db, tmp_path, transport, FakeManager([moved])))
    cs = db.query_one("SELECT status FROM actions WHERE action_type='click'")["status"]
    assert cs == "failed"
    assert _state(db) == "failed" and _reason(db) == "observation_lost"
    assert transport.planner_calls == 1  # the give_up was never planned (task already failed)


async def test_no_observation_missing_final_url_fails_closed(tmp_path: Path) -> None:
    # Fix #2: a no-observation result with NO final_url also fails closed.
    db = _db(tmp_path)
    _seed_running(db)
    click = json.dumps({"type": "click", "target_ref": "tgtA", "observation_id": "obs1",
                        "element": "e1"})
    moved = {"status": "failed", "error_code": "crash"}  # no observation, no final_url
    await _drain(_loop(db, tmp_path, ScriptTransport([click]), FakeManager([moved])))
    assert _state(db) == "failed" and _reason(db) == "observation_lost"


async def test_result_persistence_failure_reconciles_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fix #4: the action executed but persisting its result fails. It must not be
    # left permanently 'dispatched' — reconcile to outcome_unknown (never re-run)
    # and fail the task. The executor returned a good observation, so this is purely
    # the persistence path failing.
    import app.dispatch as dmod

    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/releases"})

    def _boom(*a: object, **k: object) -> str:
        raise RuntimeError("result persistence failed")

    monkeypatch.setattr(dmod, "record_action_result", _boom)  # type: ignore[attr-defined]
    manager = FakeManager([_exec_ok(f"{GH}/o/r/releases", ("e2",))])
    await _drain(_loop(db, tmp_path, ScriptTransport([navigate]), manager))
    assert _state(db) == "failed" and _reason(db) == "result_persist_failed"
    nav = db.query_one("SELECT status FROM actions WHERE action_type='navigate'")["status"]
    assert nav == "outcome_unknown"  # not permanently dispatched; never re-executed
    assert manager.exec_calls  # the action executed once
    assert manager.exec_calls[0][1].get("type") == "navigate"


async def test_persistence_double_fault_signals_health_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fail-closed: the action executed, but NEITHER its result NOR the terminal
    # reconciliation can be persisted (hard writer fault). The planner must not
    # silently strand the task: it escalates via the health hook (non-silent) and
    # leaves the action 'dispatched' for the next-boot A6 recovery backstop.
    import app.dispatch as dmod

    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/releases"})

    def _boom(*a: object, **k: object) -> str:
        raise RuntimeError("authoritative writer down")

    monkeypatch.setattr(dmod, "record_action_result", _boom)  # type: ignore[attr-defined]
    monkeypatch.setattr(dmod, "settle_action_and_fail_task", _boom)  # type: ignore[attr-defined]
    faults: list[str] = []
    gw = ModelGateway(db, _models(), api_keys={"anthropic": "k"},
                      transport=ScriptTransport([navigate]))
    loop = PlannerLoop(db, FakeManager([_exec_ok(f"{GH}/o/r/releases", ("e2",))]), gw, _models(),
                       ArtifactStore(str(tmp_path / "art")), ObservationStore(db),
                       action_timeout_sec=5.0, poll_sec=0.01,
                       on_persistence_fault=faults.append)
    await _drain(loop)
    assert faults  # the fail-closed health escalation fired (non-silent)
    nav = db.query_one("SELECT status FROM actions WHERE action_type='navigate'")["status"]
    assert nav == "dispatched"  # left for next-boot recovery; never re-executed
    assert _state(db) == "running"  # neither silently failed nor falsely progressed


async def test_planner_call_cancelled_on_abort_before_retry(tmp_path: Path) -> None:
    # Fix (abort before an invalid-output retry): the first planner call returns
    # invalid output AND the task is aborted; the retry's reservation is cancelled, so
    # no further provider call and no fabricated failure on the already-aborted task.
    db = _db(tmp_path)
    _seed_running(db)

    class AbortOnFirstCall:
        def __init__(self) -> None:
            self.calls = 0

        async def __call__(self, model: str, messages: list[dict[str, str]], api_key: str,
                           timeout: float) -> GatewayResponse:
            self.calls += 1
            _abort(db)  # operator abort lands before the retry's reservation
            return GatewayResponse(text="not json", input_tokens=1, output_tokens=1, cost_usd=0.0)

    transport = AbortOnFirstCall()
    gw = ModelGateway(db, _models(), api_keys={"anthropic": "k"}, transport=transport)
    loop = PlannerLoop(db, FakeManager([]), gw, _models(),
                       ArtifactStore(str(tmp_path / "art")), ObservationStore(db),
                       action_timeout_sec=5.0, poll_sec=0.01)
    await loop.run_once()
    assert transport.calls == 1  # the retry was cancelled at reservation, not re-sent
    assert _state(db) == "aborted"  # task not failed with a fabricated reason
    assert db.query_all("SELECT id FROM actions") == []  # nothing gated/dispatched
    # the single attempt was recorded and relabeled invalid_output
    inv = db.query_one("SELECT COUNT(*) n FROM model_calls WHERE outcome='invalid_output'")["n"]
    assert inv == 1


async def test_verify_finish_cancelled_on_abort(tmp_path: Path) -> None:
    # Fix (abort before the verifier call): a finish action is in-flight when the task
    # is aborted; the verifier attempt is cancelled at reservation. The in-flight finish
    # is settled outcome_unknown (slot freed) and the task is NOT falsely completed nor
    # failed with a fabricated verification reason.
    db = _db(tmp_path)
    _seed_running(db)
    with db.transaction() as c:  # a planner_call_id row for the finish action's FK
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mcF','t1','planner','d','p','m','ok',1,'h',?)", (_TS,))
    fin = parse_next_action({"type": "finish", "result": {"summary": "done"}})
    c = dispatch.gate_and_commit(db, task_id="t1", action=fin, planner_call_id="mcF", now_iso=_TS)
    assert c.kind == "finish" and c.action_id is not None
    _abort(db)  # task aborted after finish is in-flight, before verification
    transport = ScriptTransport([])  # verifier would accept if ever reached
    loop = _loop(db, tmp_path, transport, FakeManager([]))
    await loop._verify_finish("t1", "summarize releases", fin, c.action_id)  # noqa: SLF001
    assert transport.verifier_calls == 0  # cancelled at reservation
    fa = db.query_one("SELECT status FROM actions WHERE id=?", (c.action_id,))["status"]
    assert fa == "outcome_unknown"  # in-flight finish freed, not completed
    assert _state(db) == "aborted"  # not completed, not failed-with-fabricated-reason
    assert db.query_all("SELECT id FROM completion_checks") == []


# --- fail_during_verification coverage: budget / unavailable / wall (finding #5) --

async def test_verifier_budget_trip_fails_during_verification(tmp_path: Path) -> None:
    # The finish's planner call consumes the only model-call; the verifier call's
    # reservation then trips budget_model_calls_exceeded -> fail_during_verification.
    db = _db(tmp_path)
    _seed_running(db, max_model_calls=1)
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    await _drain(_loop(db, tmp_path, ScriptTransport([finish]), FakeManager([])))
    assert _state(db) == "failed" and _reason(db) == "budget_model_calls_exceeded"
    fa = db.query_one("SELECT status FROM actions WHERE action_type='finish'")["status"]
    assert fa == "accepted"  # the in-flight finish was freed
    assert db.readonly(audit.verify_chain).ok


async def test_verifier_unavailable_fails_during_verification(tmp_path: Path) -> None:
    # The verifier provider is down (every verify attempt raises) -> ModelUnavailableError
    # -> fail_during_verification(model_unavailable).
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "done"}})
    await _drain(_loop(db, tmp_path, VerifierFailsTransport([finish]), FakeManager([])))
    assert _state(db) == "failed" and _reason(db) == "model_unavailable"
    fa = db.query_one("SELECT status FROM actions WHERE action_type='finish'")["status"]
    assert fa == "accepted"
    assert db.readonly(audit.verify_chain).ok


async def test_wall_trip_during_verification_fails(tmp_path: Path) -> None:
    # The wall budget is checked BEFORE the verifier call: a finish is in-flight, the
    # wall is exceeded, and fail_during_verification(budget_wall_exceeded) frees it.
    db = _db(tmp_path)
    _seed_running(db)
    with db.transaction() as c:  # planner_call_id FK row for the finish action
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mcW','t1','planner','d','p','m','ok',1,'h',?)", (_TS,))
    fin = parse_next_action({"type": "finish", "result": {"summary": "done"}})
    c = dispatch.gate_and_commit(db, task_id="t1", action=fin, planner_call_id="mcW", now_iso=_TS)
    assert c.kind == "finish" and c.action_id is not None
    with db.transaction() as conn:  # backdate the wall origin past max_wall_sec
        conn.execute("UPDATE tasks SET started_at='2000-01-01T00:00:00.000Z' WHERE id='t1'")
        conn.execute("UPDATE task_budgets SET max_wall_sec=1 WHERE task_id='t1'")
    transport = ScriptTransport([])
    loop = _loop(db, tmp_path, transport, FakeManager([]))
    await loop._verify_finish("t1", "summarize releases", fin, c.action_id)  # noqa: SLF001
    assert transport.verifier_calls == 0  # wall checked before the verifier model call
    assert db.query_one("SELECT status FROM actions WHERE id=?", (c.action_id,))["status"] \
        == "accepted"
    assert _state(db) == "failed" and _reason(db) == "budget_wall_exceeded"
    assert db.readonly(audit.verify_chain).ok


async def test_verifier_empty_summary_deterministic_reject(tmp_path: Path) -> None:
    # Deterministic verifier check: a whitespace-only summary is rejected WITHOUT a
    # verifier model call, recording a completion_checks row with verdict='rejected',
    # reason='empty_summary', verifier_call_id IS NULL. Two such rejections fail the task.
    db = _db(tmp_path)
    _seed_running(db)
    finish = json.dumps({"type": "finish", "result": {"summary": "   "}})
    transport = ScriptTransport([finish, finish])
    await _drain(_loop(db, tmp_path, transport, FakeManager([])))
    assert _state(db) == "failed" and _reason(db) == "verification_failed"
    assert transport.verifier_calls == 0  # deterministic check: no verifier model call
    rows = db.query_all(
        "SELECT verdict, reason, verifier_call_id FROM completion_checks ORDER BY created_at, id")
    assert len(rows) == 2
    assert all(r["verdict"] == "rejected" and r["reason"] == "empty_summary"
               and r["verifier_call_id"] is None for r in rows)


# --- screenshot artifact cleanup races (findings #2 / #4) ------------------------

async def test_dropped_result_removes_orphan_screenshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #2: a result dropped by the late-result/terminal race (record_action_result
    # returns None) leaves no observation to own the screenshot -> the orphan is removed.
    import app.dispatch as dmod

    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})
    monkeypatch.setattr(dmod, "record_action_result", lambda *a, **k: None)  # type: ignore[attr-defined]
    art = FakeArtifacts()
    gw = ModelGateway(db, _models(), api_keys={"anthropic": "k"},
                      transport=ScriptTransport([navigate]))
    loop = PlannerLoop(db, FakeManager([_exec_ok_with_shot(f"{GH}/o/r/a", ("e2",))]), gw, _models(),
                       art, ObservationStore(db), action_timeout_sec=5.0, poll_sec=0.01)
    await loop.run_once()
    assert len(art.written) == 1 and art.removed == art.written  # orphan screenshot removed


async def test_cancelled_persist_does_not_delete_screenshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #4: if the result-persist await is cancelled, the worker thread may have already
    # committed the observation that references the screenshot -> do NOT delete it.
    import app.dispatch as dmod

    db = _db(tmp_path)
    _seed_running(db)
    navigate = json.dumps({"type": "navigate", "target_ref": "tgtA", "url": f"{GH}/o/r/a"})

    def _cancel(*a: object, **k: object) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(dmod, "record_action_result", _cancel)  # type: ignore[attr-defined]
    art = FakeArtifacts()
    gw = ModelGateway(db, _models(), api_keys={"anthropic": "k"},
                      transport=ScriptTransport([navigate]))
    loop = PlannerLoop(db, FakeManager([_exec_ok_with_shot(f"{GH}/o/r/a", ("e2",))]), gw, _models(),
                       art, ObservationStore(db), action_timeout_sec=5.0, poll_sec=0.01)
    with pytest.raises(asyncio.CancelledError):
        await loop.run_once()
    assert len(art.written) == 1  # the screenshot was written
    assert art.removed == []  # and NOT deleted on cancel (observation may have committed)
