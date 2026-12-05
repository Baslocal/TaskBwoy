"""M5 Model Gateway — the single in-process integration point for model providers
(LiteLLM), with deterministic named routing, in-route fallback, durable per-call
budget reservation + settlement, and integer micro-USD accounting.

Design notes
------------
* Startup is provider-free: constructing the gateway contacts no provider.
* One logical call (:meth:`ModelGateway.complete`) resolves ``purpose`` → route,
  then makes up to ``[models].max_attempts`` provider attempts across the route's
  entries (cycling in order — fallback on a provider-health failure, retry when
  ``max_attempts`` exceeds the entry count). Every attempt is durably reserved in
  ``model_calls`` *before* the external call and settled *after*; a budget trip at
  reservation pre-empts all further attempts.
* Prompts and completions are never stored or logged — only ``prompt_sha256`` and
  accounting metadata.
* LiteLLM itself is reached only through an injectable transport, so the routing /
  reservation / accounting logic is exercised in tests with a fake transport and
  the real provider path is validated only in real-provider acceptance.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .clock import utcnow_iso
from .config import ModelsConfig, RouteEntry
from .db import Database
from .logging import log
from .secrets import require_credential
from .state import TaskState
from .ulid import new_ulid

_SUB = "model_gateway"
_DEFAULT_PROVIDER_TIMEOUT_SEC = 60.0


class ModelGatewayError(Exception):
    """Base class for gateway errors."""


class ModelUnavailableError(ModelGatewayError):
    """Every attempt on the resolved route failed (provider health)."""


class ModelBudgetExceededError(ModelGatewayError):
    """A per-task budget dimension tripped at reservation; no call was made."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason  # 'budget_model_calls_exceeded' | 'budget_cost_exceeded'


class ModelCallCancelledError(ModelGatewayError):
    """The owning task was no longer ``running`` when an attempt was reserved: no
    provider call is made and no budget is reserved. This is a task-lifecycle
    cancellation (e.g. an operator abort or a concurrent terminal transition raced
    the reservation), NOT a fabricated budget trip — the task has already left
    ``running`` under its own transition, so the caller simply abandons the call."""

    def __init__(self, state: str) -> None:
        super().__init__(f"task not running at reservation (state={state})")
        self.task_state = state


# Provider-exception class names (OpenAI/LiteLLM taxonomy) and HTTP status codes
# that ESTABLISH the request was rejected before any billable inference ran, so
# the attempt settles at zero cost. Anything not listed here — 5xx, a dropped
# connection after the request was sent, a timeout, an unrecognised error — is
# AMBIGUOUS: the provider may have run (and billed) inference, so the reserved
# estimate is kept (docs/03 § Budget Model, conservative accounting).
_ZERO_COST_ERROR_NAMES: frozenset[str] = frozenset({
    "AuthenticationError", "PermissionDeniedError", "NotFoundError",
    "BadRequestError", "InvalidRequestError", "UnsupportedParamsError",
    "ContextWindowExceededError", "RateLimitError",
})
_ZERO_COST_STATUS: frozenset[int] = frozenset({400, 401, 403, 404, 422, 429})


def provider_error_cost_known_zero(exc: Exception) -> bool:
    """True iff ``exc`` establishes that NO billable provider inference occurred
    (the request was rejected pre-inference), so the attempt is safe to settle at
    zero cost. A recognised 5xx / 408 / 409 / 529 status is treated as ambiguous
    even if the class name happens to match. The conservative default for anything
    unrecognised is ``False`` (keep the reserved estimate)."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status in _ZERO_COST_STATUS:
            return True
        if status >= 500 or status in (408, 409, 529):
            return False
    return type(exc).__name__ in _ZERO_COST_ERROR_NAMES


class ProviderError(Exception):
    """One provider attempt failed for a health reason (fallback-eligible).

    ``cost_known_zero`` is True only when the failure establishes that no billable
    inference ran (a pre-inference rejection — auth / bad-request / rate-limit /
    …); it is False for a timeout or any ambiguous failure, so settlement keeps the
    reserved estimate rather than silently assuming zero (docs/03 § Budget Model)."""

    def __init__(
        self, message: str, *, timeout: bool = False, cost_known_zero: bool = False
    ) -> None:
        super().__init__(message)
        self.timeout = timeout
        self.cost_known_zero = cost_known_zero


@dataclass(frozen=True)
class GatewayResponse:
    """Normalized provider response returned by a transport.

    ``cost_usd is None`` means the actual cost could NOT be determined (a
    cost-calculation failure). The gateway then settles conservatively to the
    reserved estimate rather than silently assuming zero (docs/03 § Budget Model)."""

    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


@dataclass(frozen=True)
class GatewayResult:
    """The outcome of a successful logical call, handed back to the planner."""

    model_call_id: str
    text: str
    route: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_micro_usd: int


# (model, messages, api_key, timeout_sec) -> GatewayResponse ; raises ProviderError.
Transport = Callable[[str, list[dict[str, str]], str, float], Awaitable[GatewayResponse]]


def _hash_messages(messages: list[dict[str, str]]) -> str:
    canon = json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _to_micro_usd_ceil(cost_usd: float) -> int:
    return math.ceil(max(0.0, cost_usd) * 1_000_000)


def _elapsed_sec(start_iso: str, now_iso: str) -> float:
    def _parse(ts: str) -> datetime:
        cleaned = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return (_parse(now_iso) - _parse(start_iso)).total_seconds()


async def litellm_transport(
    model: str, messages: list[dict[str, str]], api_key: str, timeout: float
) -> GatewayResponse:
    """Production transport: a thin async wrapper over LiteLLM.

    Imported lazily so the gateway module (and its unit tests, which inject a fake
    transport) never require LiteLLM at import time. Only exercised against a real
    provider in real-provider acceptance.
    """
    import litellm  # lazy: heavy dependency, provider path only

    try:
        resp = await litellm.acompletion(
            model=model, messages=messages, api_key=api_key, timeout=timeout
        )
    except Exception as exc:  # noqa: BLE001 - external provider boundary; re-raised classed
        name = type(exc).__name__.lower()
        is_timeout = "timeout" in name or isinstance(exc, TimeoutError)
        # A timeout is ambiguous (tokens may already be charged). Otherwise classify
        # the provider exception: only a pre-inference rejection is known-zero cost.
        known_zero = (not is_timeout) and provider_error_cost_known_zero(exc)
        raise ProviderError(
            f"{type(exc).__name__}", timeout=is_timeout, cost_known_zero=known_zero
        ) from exc
    try:
        text = resp.choices[0].message.content or ""
        usage = resp.usage
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ProviderError(f"malformed provider response: {type(exc).__name__}") from exc
    cost: float | None
    try:
        raw_cost = litellm.completion_cost(completion_response=resp)
        cost = float(raw_cost) if raw_cost is not None else None
    except Exception:  # noqa: BLE001 - cost calc failed -> UNKNOWN (not zero); settle conservatively
        cost = None
    return GatewayResponse(text=text, input_tokens=in_tok, output_tokens=out_tok, cost_usd=cost)


class ModelGateway:
    """Resolves routes and runs durable, budgeted model calls. Thread-safe only via
    the single-writer DB; its own in-memory degraded flag is set/cleared on the
    event loop and read by /v1/health."""

    def __init__(
        self,
        db: Database,
        models: ModelsConfig,
        *,
        api_keys: dict[str, str],
        transport: Transport,
        provider_timeout_sec: float = _DEFAULT_PROVIDER_TIMEOUT_SEC,
    ) -> None:
        self._db = db
        self._models = models
        self._api_keys = api_keys
        self._transport = transport
        self._timeout = provider_timeout_sec
        self._degraded = False  # True after a fully-failed logical call; cleared on success

    def route_name_for(self, purpose: str) -> str:
        if purpose == "planner":
            return self._models.purposes.planner
        if purpose == "verifier":
            return self._models.purposes.verifier
        raise ModelGatewayError(f"unknown model-call purpose: {purpose!r}")

    def subsystem_status(self) -> dict[str, object]:
        routes = {name: {"entries": len(r.entries)} for name, r in self._models.routes.items()}
        return {"status": "degraded" if self._degraded else "healthy", "routes": routes}

    def mark_invalid_output(self, model_call_id: str) -> None:
        """Relabel a settled ``ok`` model call as ``invalid_output`` when its
        completion could not be parsed into a valid next_action / verdict. Keeps
        accounting truthful (the attempt still consumed its model-call budget)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE model_calls SET outcome = 'invalid_output' "
                "WHERE id = ? AND outcome = 'ok'",
                (model_call_id,),
            )

    async def complete(
        self, *, task_id: str, purpose: str, messages: list[dict[str, str]],
        route_override: str | None = None,
    ) -> GatewayResult:
        """Make one logical model call, returning the completion + accounting.

        Raises :class:`ModelBudgetExceededError` if a budget dimension trips before a
        call is made, or :class:`ModelUnavailableError` if every attempt fails.

        ``route_override`` (M7) lets a pinned skill version select a different route
        for this purpose — but ONLY a route the operator defined in config. With no
        override, normal purpose-based selection applies. A skill-selected route that
        is no longer configured FAILS EXPLICITLY (``ModelUnavailableError``) rather
        than silently substituting another route: deterministic routing means fallback
        happens between a route's own entries, never between unrelated routes.
        """
        if route_override is None:
            route_name = self.route_name_for(purpose)
        elif route_override in self._models.routes:
            route_name = route_override
        else:
            # The skill selected a route (validated at staging) that is no longer in
            # config. Fail closed through the existing model-unavailability path — the
            # caller fails the task 'model_unavailable'; no call is dispatched through
            # the default (or any other) route.
            self._degraded = True
            raise ModelUnavailableError(
                f"skill-selected route {route_override!r} is not configured")
        route = self._models.routes[route_name]
        prompt_sha = _hash_messages(messages)
        attempts = 0
        idx = 0
        last_error: str | None = None
        while attempts < self._models.max_attempts:
            entry = route.entries[idx % len(route.entries)]
            idx += 1
            attempts += 1
            mc_id = await asyncio.to_thread(
                self._reserve, task_id, purpose, route_name, entry, prompt_sha
            )
            started = time.monotonic()
            try:
                resp = await self._transport(
                    f"{entry.provider}/{entry.model}",
                    messages,
                    self._api_keys[entry.provider],
                    self._timeout,
                )
            except ProviderError as exc:
                latency_ms = int((time.monotonic() - started) * 1000)
                outcome = "timeout" if exc.timeout else "provider_error"
                # Conservative accounting (docs/03 § Budget Model): keep the reserved
                # estimate unless the failure ESTABLISHES that no billable inference
                # ran. A timeout is ambiguous (tokens may be charged); a 5xx /
                # dropped-connection / unrecognised provider_error is ambiguous too.
                # Only a pre-inference rejection (cost_known_zero) settles at zero.
                settle_cost = 0 if exc.cost_known_zero else entry.max_call_cost_micro_usd
                await asyncio.to_thread(self._settle, mc_id, outcome, settle_cost, 0, 0, latency_ms)
                last_error = outcome
                log("model_call_failed", subsystem=_SUB, level="WARNING",
                    msg=f"provider attempt failed on route {route_name}",
                    task_id=task_id, model_call_id=mc_id, reason=outcome)
                continue
            latency_ms = int((time.monotonic() - started) * 1000)
            # Conservative accounting: if the actual cost could not be determined
            # (cost_usd is None), keep the reserved estimate rather than assuming
            # zero; otherwise settle the actual cost (converted once, rounding up).
            cost_micro = (entry.max_call_cost_micro_usd if resp.cost_usd is None
                          else _to_micro_usd_ceil(resp.cost_usd))
            overspent = await asyncio.to_thread(
                self._settle, mc_id, "ok", cost_micro, resp.input_tokens, resp.output_tokens,
                latency_ms,
            )
            self._degraded = False
            log("model_call_ok", subsystem=_SUB,
                msg=f"model call on route {route_name} succeeded",
                task_id=task_id, model_call_id=mc_id, cost_micro_usd=cost_micro)
            # Overspend rule (docs/03 § Budget Model): if settling the ACTUAL cost
            # pushed used_cost over the max (the provider charged above the entry
            # cap), make no further call and fail the task budget_cost_exceeded —
            # even when this was the final call. The completion is recorded but
            # discarded; the task does not proceed on an over-budget result.
            if overspent:
                raise ModelBudgetExceededError("budget_cost_exceeded")
            return GatewayResult(
                model_call_id=mc_id, text=resp.text, route=route_name,
                provider=entry.provider, model=entry.model,
                input_tokens=resp.input_tokens, output_tokens=resp.output_tokens,
                cost_micro_usd=cost_micro,
            )
        self._degraded = True
        log("model_route_exhausted", subsystem=_SUB, level="WARNING",
            msg=f"route {route_name} exhausted after {attempts} attempt(s)",
            task_id=task_id, reason=last_error or "exhausted")
        raise ModelUnavailableError(
            f"route {route_name!r} exhausted after {attempts} attempt(s) (last: {last_error})"
        )

    # --- durable accounting (single-writer transactions) ------------------------

    def _reserve(
        self, task_id: str, purpose: str, route_name: str, entry: RouteEntry, prompt_sha: str
    ) -> str:
        """Reserve one attempt BEFORE the external call: task-state re-check + budget
        check + a ``model_calls`` row (outcome='reserved') + budget increment, in one
        txn. Raises :class:`ModelCallCancelledError` (rolling back) if the owning task
        is no longer ``running``, or :class:`ModelBudgetExceededError` (rolling back)
        if a budget dimension trips."""
        reserved = entry.max_call_cost_micro_usd
        mc_id = new_ulid()
        now = utcnow_iso()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT b.used_model_calls, b.used_cost_micro_usd, b.max_model_calls, "
                "b.max_cost_micro_usd, b.max_wall_sec, t.started_at AS started_at, "
                "t.state AS state "
                "FROM task_budgets b JOIN tasks t ON t.id = b.task_id WHERE b.task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise ModelGatewayError(f"no budget row for task {task_id}")
            # Task-lifecycle gate (same writer txn as the reservation): a new provider
            # invocation must NOT begin once the owning task has left 'running' (e.g.
            # an operator abort that committed first — the single serialized writer
            # makes it visible here). This is a cancellation, not a budget trip.
            if row["state"] != TaskState.RUNNING.value:
                raise ModelCallCancelledError(str(row["state"]))
            # Wall-clock budget is enforced BEFORE every provider attempt, here with
            # the authoritative pre-call reservation (docs/03 § Budget Model). Because
            # every attempt — in-route fallback and invalid-output retry alike — flows
            # through _reserve, the wall limit cannot be straddled across attempts.
            if (row["started_at"] is not None
                    and _elapsed_sec(row["started_at"], now) > row["max_wall_sec"]):
                raise ModelBudgetExceededError("budget_wall_exceeded")
            if row["used_model_calls"] + 1 > row["max_model_calls"]:
                raise ModelBudgetExceededError("budget_model_calls_exceeded")
            if row["used_cost_micro_usd"] + reserved > row["max_cost_micro_usd"]:
                raise ModelBudgetExceededError("budget_cost_exceeded")
            conn.execute(
                "INSERT INTO model_calls(id, task_id, purpose, route, provider, model, outcome, "
                "reserved_cost_micro_usd, cost_micro_usd, prompt_sha256, created_at) "
                "VALUES(?,?,?,?,?,?,'reserved',?,0,?,?)",
                (mc_id, task_id, purpose, route_name, entry.provider, entry.model,
                 reserved, prompt_sha, now),
            )
            conn.execute(
                "UPDATE task_budgets SET used_model_calls = used_model_calls + 1, "
                "used_cost_micro_usd = used_cost_micro_usd + ? WHERE task_id = ?",
                (reserved, task_id),
            )
        return mc_id

    def _settle(
        self, mc_id: str, outcome: str, cost_micro: int, in_tok: int, out_tok: int, latency_ms: int
    ) -> bool:
        """Settle a reserved attempt: terminal outcome + actual cost, and true up
        ``used_cost_micro_usd`` by ``actual - reserved`` (a refund when the actual
        is below the reservation). Idempotent: a row not in 'reserved' is left as-is.
        Returns True iff, after settling, ``used_cost_micro_usd`` exceeds the task's
        ``max_cost_micro_usd`` (overspend)."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT reserved_cost_micro_usd, task_id, outcome FROM model_calls WHERE id = ?",
                (mc_id,),
            ).fetchone()
            if row is None or row["outcome"] != "reserved":
                return False
            reserved = int(row["reserved_cost_micro_usd"])
            task_id = row["task_id"]
            conn.execute(
                "UPDATE model_calls SET outcome = ?, cost_micro_usd = ?, input_tokens = ?, "
                "output_tokens = ?, latency_ms = ?, settled_at = ? WHERE id = ?",
                (outcome, cost_micro, in_tok, out_tok, latency_ms, utcnow_iso(), mc_id),
            )
            conn.execute(
                "UPDATE task_budgets SET used_cost_micro_usd = used_cost_micro_usd + ? "
                "WHERE task_id = ?",
                (cost_micro - reserved, task_id),
            )
            budget = conn.execute(
                "SELECT used_cost_micro_usd, max_cost_micro_usd FROM task_budgets "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return bool(budget["used_cost_micro_usd"] > budget["max_cost_micro_usd"])


def load_model_api_keys(models: ModelsConfig) -> dict[str, str]:
    """Load the required ``<provider>_api_key`` system secret for every provider
    named by the configured routes (A1). A missing key raises ``ConfigError``
    (exit 78). Called at startup before the gateway is constructed."""
    providers = sorted({e.provider for r in models.routes.values() for e in r.entries})
    return {provider: require_credential(f"{provider}_api_key") for provider in providers}


def build_gateway(
    db: Database,
    models: ModelsConfig,
    *,
    api_keys: dict[str, str],
    transport: Transport | None = None,
) -> ModelGateway:
    """Construct the gateway (no provider is contacted here)."""
    return ModelGateway(
        db, models, api_keys=api_keys, transport=transport or litellm_transport
    )
