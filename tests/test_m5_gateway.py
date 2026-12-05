"""M5 Model Gateway (fake transport only — no real provider is contacted).

Covers route resolution, durable reserve→settle accounting, integer micro-USD
rounding (up), in-route fallback that never crosses routes, each budget dimension
tripping at reservation, crash-before-settle leaving a 'reserved' row, idempotent
settle, and the redaction guarantee (no prompt text or API key in logs or the DB).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import REAL_MIGRATIONS

from app.config import ModelPurposes, ModelRoute, ModelsConfig, RouteEntry
from app.db import Database
from app.errors import ConfigError
from app.gateway import (
    GatewayResponse,
    ModelBudgetExceededError,
    ModelCallCancelledError,
    ModelGateway,
    ModelGatewayError,
    ModelUnavailableError,
    ProviderError,
    build_gateway,
    load_model_api_keys,
    provider_error_cost_known_zero,
)
from app.logging import configure_logging
from app.migrations import run_migrations

_TS = "2026-01-01T00:00:00.000Z"
API_KEY = "sk-UNIT-TEST-KEY-should-never-be-logged"
PROMPT_SENTINEL = "SECRET_PAGE_TEXT_should_never_be_logged_or_stored"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "gw.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _task(db: Database, tid: str = "t1", *, max_model_calls: int = 40,
          max_cost: int = 1_000_000, used_calls: int = 0, used_cost: int = 0) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES(?,'running',0,'t','i','api',?,?,?)",
            (tid, f"k-{tid}", _TS, _TS))
        c.execute(
            "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
            "max_actions,used_model_calls,used_cost_micro_usd,used_actions) "
            "VALUES(?,600,?,?,60,?,?,0)", (tid, max_model_calls, max_cost, used_calls, used_cost))


def _models(
    entries_default: list[RouteEntry] | None = None, *, max_attempts: int = 3
) -> ModelsConfig:
    default = entries_default or [RouteEntry(provider="anthropic", model="plan",
                                             max_call_cost_micro_usd=200_000)]
    return ModelsConfig(
        max_attempts=max_attempts,
        routes={
            "default": ModelRoute(entries=default),
            "verify": ModelRoute(send_screenshots=False, entries=[
                RouteEntry(provider="anthropic", model="verify", max_call_cost_micro_usd=50_000)]),
        },
        purposes=ModelPurposes(planner="default", verifier="verify"),
    )


class FakeTransport:
    """Programmable fake. ``script`` is a list of callables producing a
    GatewayResponse or raising ProviderError; it records every call."""

    def __init__(self, script: list[Callable[[], GatewayResponse]]) -> None:
        self._script = script
        self.calls: list[tuple[str, list[dict[str, str]], str]] = []

    async def __call__(
        self, model: str, messages: list[dict[str, str]], api_key: str, timeout: float
    ) -> GatewayResponse:
        self.calls.append((model, list(messages), api_key))
        return self._script[len(self.calls) - 1]()


def _ok(text: str = "hi", *, cost_usd: float | None = 0.0, in_tok: int = 5, out_tok: int = 7
        ) -> Callable[[], GatewayResponse]:
    return lambda: GatewayResponse(text=text, input_tokens=in_tok, output_tokens=out_tok,
                                   cost_usd=cost_usd)


def _fail(*, timeout: bool = False, cost_known_zero: bool = False
          ) -> Callable[[], GatewayResponse]:
    def _raise() -> GatewayResponse:
        raise ProviderError("boom", timeout=timeout, cost_known_zero=cost_known_zero)
    return _raise


def _gw(db: Database, models: ModelsConfig, transport: FakeTransport) -> ModelGateway:
    return ModelGateway(db, models, api_keys={"anthropic": API_KEY}, transport=transport)


def _msgs() -> list[dict[str, str]]:
    return [{"role": "system", "content": "you plan"},
            {"role": "user", "content": PROMPT_SENTINEL}]


def _bud(db: Database) -> Any:
    return db.query_one(
        "SELECT used_model_calls, used_cost_micro_usd FROM task_budgets "
        "WHERE task_id = 't1'")


async def test_route_resolution_planner_vs_verifier(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    fake = FakeTransport([_ok(), _ok()])
    gw = _gw(db, _models(), fake)
    await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    await gw.complete(task_id="t1", purpose="verifier", messages=_msgs())
    assert fake.calls[0][0] == "anthropic/plan"
    assert fake.calls[1][0] == "anthropic/verify"
    rows = db.query_all("SELECT purpose, route, model FROM model_calls ORDER BY created_at, id")
    assert [(r["purpose"], r["route"], r["model"]) for r in rows] == [
        ("planner", "default", "plan"), ("verifier", "verify", "verify")]


async def test_reserve_then_settle_accounting_rounds_up(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    # 123.5 micro-USD -> ceil 124
    fake = FakeTransport([_ok(cost_usd=0.0001235, in_tok=11, out_tok=22)])
    gw = _gw(db, _models(), fake)
    result = await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert result.cost_micro_usd == 124
    row = db.query_one("SELECT * FROM model_calls WHERE id = ?", (result.model_call_id,))
    assert row["outcome"] == "ok" and row["cost_micro_usd"] == 124
    assert row["input_tokens"] == 11 and row["output_tokens"] == 22
    assert row["reserved_cost_micro_usd"] == 200_000 and row["settled_at"] is not None
    bud = _bud(db)
    assert bud["used_model_calls"] == 1 and bud["used_cost_micro_usd"] == 124  # settled to actual


async def test_in_route_fallback_then_success(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    entries = [RouteEntry(provider="anthropic", model="plan-a", max_call_cost_micro_usd=200_000),
               RouteEntry(provider="anthropic", model="plan-b", max_call_cost_micro_usd=100_000)]
    fake = FakeTransport([_fail(), _ok(cost_usd=0.00005)])
    gw = _gw(db, _models(entries), fake)
    result = await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert result.model == "plan-b"  # fell back to the second entry
    assert [m for m, _, _ in fake.calls] == ["anthropic/plan-a", "anthropic/plan-b"]
    rows = db.query_all("SELECT model, outcome FROM model_calls ORDER BY created_at, id")
    assert [(r["model"], r["outcome"]) for r in rows] == [
        ("plan-a", "provider_error"), ("plan-b", "ok")]
    bud = db.query_one("SELECT used_model_calls FROM task_budgets WHERE task_id='t1'")
    assert bud["used_model_calls"] == 2  # every provider attempt counts


async def test_fallback_never_crosses_routes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    fake = FakeTransport([_fail(), _fail(), _fail()])  # default route single entry, max_attempts=3
    gw = _gw(db, _models(), fake)
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    # Only the default route's provider/model was ever tried; verify route never touched.
    assert {m for m, _, _ in fake.calls} == {"anthropic/plan"}
    assert len(fake.calls) == 3  # retried the single entry up to max_attempts
    assert gw.subsystem_status()["status"] == "degraded"


async def test_budget_model_calls_trips_without_row(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db, max_model_calls=1, used_calls=1)  # already at the cap
    fake = FakeTransport([_ok()])
    gw = _gw(db, _models(), fake)
    with pytest.raises(ModelBudgetExceededError) as ei:
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert ei.value.reason == "budget_model_calls_exceeded"
    assert fake.calls == []  # no provider contacted
    assert db.query_all("SELECT id FROM model_calls") == []  # nothing reserved


async def test_budget_cost_trips_on_reservation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    # Headroom (100) < the entry reservation (200_000): the cost check must trip.
    _task(db, max_cost=100, used_cost=0)
    fake = FakeTransport([_ok()])
    gw = _gw(db, _models(), fake)
    with pytest.raises(ModelBudgetExceededError) as ei:
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert ei.value.reason == "budget_cost_exceeded"
    assert fake.calls == [] and db.query_all("SELECT id FROM model_calls") == []


async def test_provider_error_refunds_cost_reservation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    # A known-zero rejection (request refused pre-inference) refunds its reservation.
    fake = FakeTransport([_fail(cost_known_zero=True), _ok(cost_usd=0.0)])
    gw = _gw(db, _models([
        RouteEntry(provider="anthropic", model="a", max_call_cost_micro_usd=200_000),
        RouteEntry(provider="anthropic", model="b", max_call_cost_micro_usd=10_000)]), fake)
    await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    bud = _bud(db)
    # Two attempts counted; both settled to actual 0 cost -> reservations fully refunded.
    assert bud["used_model_calls"] == 2 and bud["used_cost_micro_usd"] == 0


async def test_timeout_outcome_recorded(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    fake = FakeTransport([_fail(timeout=True)])
    gw = _gw(db, _models(max_attempts=1), fake)
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    row = db.query_one("SELECT outcome FROM model_calls")
    assert row["outcome"] == "timeout"


async def test_crash_before_settle_leaves_reserved_and_settle_idempotent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    gw = _gw(db, _models(), FakeTransport([]))
    entry = RouteEntry(provider="anthropic", model="plan", max_call_cost_micro_usd=200_000)
    mc_id = gw._reserve("t1", "planner", "default", entry, "deadbeef")  # noqa: SLF001
    row = db.query_one("SELECT outcome, settled_at FROM model_calls WHERE id = ?", (mc_id,))
    assert row["outcome"] == "reserved" and row["settled_at"] is None  # crash window state
    gw._settle(mc_id, "ok", 100, 1, 1, 5)  # noqa: SLF001
    gw._settle(mc_id, "provider_error", 999, 9, 9, 9)  # noqa: SLF001 - idempotent, ignored
    row = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls WHERE id = ?", (mc_id,))
    assert row["outcome"] == "ok" and row["cost_micro_usd"] == 100


async def test_no_prompt_or_key_in_logs_or_db(tmp_path: Path) -> None:
    logfile = tmp_path / "coordinator.log"
    configure_logging("DEBUG", str(logfile))
    try:
        db = _db(tmp_path)
        _task(db)
        fake = FakeTransport([_ok(text="COMPLETION_" + PROMPT_SENTINEL, cost_usd=0.00001)])
        gw = _gw(db, _models(), fake)
        result = await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    finally:
        configure_logging("INFO", None)
    log_text = logfile.read_text(encoding="utf-8")
    # Every emitted log LINE (envelope + free-text msg) is free of prompt/completion/key.
    assert PROMPT_SENTINEL not in log_text
    assert API_KEY not in log_text
    # The DB stores only the prompt hash + accounting, never the prompt/completion.
    row = db.query_one("SELECT * FROM model_calls WHERE id = ?", (result.model_call_id,))
    assert len(row["prompt_sha256"]) == 64
    values = " ".join(str(v) for v in row)
    assert PROMPT_SENTINEL not in values and API_KEY not in values


def test_route_name_for_unknown_purpose_raises(tmp_path: Path) -> None:
    gw = _gw(_db(tmp_path), _models(), FakeTransport([]))
    assert gw.route_name_for("planner") == "default"
    assert gw.route_name_for("verifier") == "verify"
    with pytest.raises(ModelGatewayError):
        gw.route_name_for("supervisor")


def test_load_model_api_keys_per_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "anthropic_api_key").write_text("sk-a\n", encoding="utf-8")
    (tmp_path / "openai_api_key").write_text("sk-o\n", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    models = ModelsConfig(
        routes={
            "default": ModelRoute(entries=[
                RouteEntry(provider="anthropic", model="m", max_call_cost_micro_usd=1)]),
            "verify": ModelRoute(entries=[
                RouteEntry(provider="openai", model="m", max_call_cost_micro_usd=1)]),
        },
        purposes=ModelPurposes(planner="default", verifier="verify"),
    )
    assert load_model_api_keys(models) == {"anthropic": "sk-a", "openai": "sk-o"}


def test_load_model_api_keys_missing_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))  # empty dir -> no key file
    with pytest.raises(ConfigError, match="required system secret 'anthropic_api_key'"):
        load_model_api_keys(_models())


def test_build_gateway_constructs_without_contacting_providers(tmp_path: Path) -> None:
    gw = build_gateway(_db(tmp_path), _models(), api_keys={"anthropic": API_KEY},
                       transport=FakeTransport([]))
    assert isinstance(gw, ModelGateway)
    assert gw.subsystem_status() == {"status": "healthy", "routes": {
        "default": {"entries": 1}, "verify": {"entries": 1}}}


# --- Fix #6: conservative accounting when actual cost is unknown ----------------

async def test_unknown_cost_settles_to_reserved(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    gw = _gw(db, _models(), FakeTransport([_ok(cost_usd=None)]))  # provider cost undeterminable
    await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    row = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls")
    assert row["outcome"] == "ok" and row["cost_micro_usd"] == 200_000  # reserved, not 0
    assert _bud(db)["used_cost_micro_usd"] == 200_000  # reservation kept (no silent refund)


async def test_timeout_settles_conservative_to_reserved(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    gw = _gw(db, _models(max_attempts=1), FakeTransport([_fail(timeout=True)]))
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    row = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls")
    assert row["outcome"] == "timeout" and row["cost_micro_usd"] == 200_000  # ambiguous -> reserved
    assert _bud(db)["used_cost_micro_usd"] == 200_000


async def test_provider_error_settles_known_zero(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _task(db)
    # A failure that establishes no billable inference ran (e.g. auth / bad-request /
    # rate-limit) settles to zero.
    gw = _gw(db, _models(max_attempts=1), FakeTransport([_fail(cost_known_zero=True)]))
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    row = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls")
    assert row["outcome"] == "provider_error" and row["cost_micro_usd"] == 0  # known-zero -> refund
    assert _bud(db)["used_cost_micro_usd"] == 0


async def test_provider_error_ambiguous_keeps_reserved(tmp_path: Path) -> None:
    # Fix (conservative billing): a non-timeout provider error that does NOT establish
    # a pre-inference rejection (5xx, dropped connection, unknown) is AMBIGUOUS — the
    # provider may have run inference — so the reserved estimate is kept, not refunded.
    db = _db(tmp_path)
    _task(db)
    gw = _gw(db, _models(max_attempts=1), FakeTransport([_fail(timeout=False)]))
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    row = db.query_one("SELECT outcome, cost_micro_usd FROM model_calls")
    assert row["outcome"] == "provider_error" and row["cost_micro_usd"] == 200_000  # kept
    assert _bud(db)["used_cost_micro_usd"] == 200_000


def test_provider_error_cost_classification() -> None:
    # The classifier that litellm_transport consults: known pre-inference rejections
    # by class name or status -> zero; 5xx / connection / unknown -> ambiguous (kept).
    class AuthenticationError(Exception):
        pass

    class RateLimitError(Exception):
        pass

    class APIConnectionError(Exception):
        pass

    class InternalServerError(Exception):
        def __init__(self) -> None:
            super().__init__("boom")
            self.status_code = 500

    class TeapotError(Exception):
        def __init__(self) -> None:
            super().__init__("?")
            self.status_code = 418

    assert provider_error_cost_known_zero(AuthenticationError()) is True
    assert provider_error_cost_known_zero(RateLimitError()) is True
    assert provider_error_cost_known_zero(APIConnectionError()) is False  # ambiguous
    assert provider_error_cost_known_zero(InternalServerError()) is False  # 5xx ambiguous
    assert provider_error_cost_known_zero(TeapotError()) is False  # unrecognised -> conservative
    # A matching class name but a 5xx status is treated as ambiguous (status wins).

    class BadRequestError(Exception):
        def __init__(self) -> None:
            super().__init__("bad")
            self.status_code = 400

    assert provider_error_cost_known_zero(BadRequestError()) is True  # 400 -> zero


# --- Fix #5: wall-clock checked before every provider attempt -------------------

async def test_wall_checked_before_each_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import itertools
    from datetime import UTC, datetime, timedelta

    import app.gateway as gwmod

    db = _db(tmp_path)
    base = "2026-01-01T00:00:00.000Z"
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at,started_at) VALUES('t1','running',0,'t',"
                  "'i','api','k',?,?,?)", (base, base, base))
        c.execute("INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,"
                  "max_cost_micro_usd,max_actions) VALUES('t1',1,40,1000000,60)")  # max_wall 1s
    # Deterministic advancing clock: 0s, 1s, 2s, ... per utcnow_iso() call.
    b = datetime(2026, 1, 1, tzinfo=UTC)
    counter = itertools.count()
    monkeypatch.setattr(gwmod, "utcnow_iso", lambda: (
        b + timedelta(seconds=next(counter))).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
    entries = [RouteEntry(provider="anthropic", model="a", max_call_cost_micro_usd=100),
               RouteEntry(provider="anthropic", model="b", max_call_cost_micro_usd=100)]
    fake = FakeTransport([_fail(), _ok()])  # attempt1 fails (wall ok); attempt2 blocked at reserve
    gw = _gw(db, _models(entries, max_attempts=2), fake)
    with pytest.raises(ModelBudgetExceededError) as ei:
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert ei.value.reason == "budget_wall_exceeded"
    assert len(fake.calls) == 1  # 2nd attempt never reached the provider (wall tripped at reserve)
    # one settled attempt (provider_error) recorded; the wall-blocked reservation rolled back
    assert db.query_one("SELECT COUNT(*) n FROM model_calls")["n"] == 1


# --- Fix (task state re-read at reservation): abort => lifecycle cancellation ----

def _abort(db: Database, tid: str = "t1") -> None:
    """A real operator abort: running -> aborted (not a generic fail_task)."""
    from app.state import TaskState
    from app.tasks import transition_task_tx
    with db.transaction() as c:
        transition_task_tx(c, task_id=tid, to=TaskState.ABORTED, reason="operator_abort",
                           actor="operator")


async def test_reserve_cancelled_when_task_not_running(tmp_path: Path) -> None:
    # Abort BEFORE the initial reservation: no provider call, no reservation, and a
    # ModelCallCancelledError (not a fabricated budget trip).
    db = _db(tmp_path)
    _task(db)
    _abort(db)  # operator abort commits first
    fake = FakeTransport([_ok()])
    gw = _gw(db, _models(), fake)
    with pytest.raises(ModelCallCancelledError) as ei:
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert ei.value.task_state == "aborted"
    assert fake.calls == []  # provider never contacted
    assert db.query_all("SELECT id FROM model_calls") == []  # nothing reserved
    # The budget is untouched: no fabricated consumption on an aborted task.
    assert _bud(db)["used_model_calls"] == 0 and _bud(db)["used_cost_micro_usd"] == 0


async def test_reserve_cancelled_before_in_route_fallback(tmp_path: Path) -> None:
    # Abort BEFORE an in-route fallback attempt: the first attempt runs and settles;
    # the task is aborted between attempts; the second attempt's reservation is
    # cancelled, so no 2nd provider call and no 2nd reservation.
    db = _db(tmp_path)
    _task(db)
    entries = [RouteEntry(provider="anthropic", model="a", max_call_cost_micro_usd=200_000),
               RouteEntry(provider="anthropic", model="b", max_call_cost_micro_usd=100_000)]

    class AbortingTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def __call__(self, model: str, messages: list[dict[str, str]], api_key: str,
                           timeout: float) -> GatewayResponse:
            self.calls.append(model)
            _abort(db)  # abort commits between attempt 1 and attempt 2's reservation
            raise ProviderError("boom")  # attempt 1 fails -> loop would try the fallback

    fake = AbortingTransport()
    gw = ModelGateway(db, _models(entries, max_attempts=3), api_keys={"anthropic": API_KEY},
                      transport=fake)
    with pytest.raises(ModelCallCancelledError):
        await gw.complete(task_id="t1", purpose="planner", messages=_msgs())
    assert len(fake.calls) == 1  # only the first attempt reached the provider
    rows = db.query_all("SELECT outcome FROM model_calls ORDER BY created_at, id")
    assert [r["outcome"] for r in rows] == ["provider_error"]  # one settled attempt only
