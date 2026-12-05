"""Shared application state and the health/status surface.

Health reflects real readiness: it is ``starting`` until startup completes,
``stopping`` during shutdown, and otherwise ``healthy`` only when the database
actually answers a probe (``unhealthy`` if it does not). It is never a
hard-coded always-healthy endpoint.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from .clock import utcnow_iso
from .db import Database

if TYPE_CHECKING:
    from .audit import VerifyResult


class Phase(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"


@dataclass
class AppState:
    db: Database
    app_version: str
    schema_version: int
    service_run_id: str
    previous_run_unclean: bool
    previous_run_id: str | None
    started_monotonic: float
    phase: Phase = Phase.STARTING
    # Fail-closed: False until the entire required graceful-shutdown sequence
    # (final checkpoint, durable clean stop, DB close) has completed. Any
    # startup/lifespan/shutdown failure leaves it False, and the process then
    # exits non-zero.
    clean_shutdown: bool = False
    # Audit chain verification status (M2). A broken chain means unhealthy and
    # intake refused, while read/verify stay available.
    audit_ok: bool = True
    audit_detail: str | None = None
    audit_verified_at: str | None = None
    # M3: the Runner Manager (Any to avoid an import cycle). Runner-infra
    # unavailability is a degraded condition that pauses dispatch, never a reason
    # to refuse task intake.
    runner_manager: Any = None
    # M4: observation store + artifact store (Any to avoid an import cycle), used
    # by the task-detail and screenshot routes.
    observations: Any = None
    artifacts: Any = None
    # M5: the Model Gateway (Any to avoid an import cycle). None when no [models]
    # section is configured (planner feature not enabled — M4-style operation);
    # a configured-but-failing provider is "degraded", never "unhealthy".
    model_gateway: Any = None
    # M7: the skill registry (Any to avoid an import cycle). Backs the /v1/skills
    # routes; None when skills are not wired (pre-M7 construction / minimal tests).
    skills: Any = None
    # M8: the credential service (Any to avoid an import cycle). Present only when a
    # [broker] section is configured; a reachable Broker is "healthy", an unreachable
    # one "degraded" (fill_credential then fails closed). Absent -> "unconfigured".
    credentials: Any = None
    # M5 fail-closed escalation: set True (a latch, cleared only by restart) when the
    # authoritative writer could not persist a required terminal reconciliation in the
    # planner loop. It is a deterministic, non-silent signal — the planner subsystem
    # reports "degraded" on /v1/health (never a 503, so availability is preserved) and
    # next-boot A6 recovery reconciles the stranded action.
    planner_degraded: bool = False
    planner_detail: str | None = None
    # M10: the Telegram worker (Any to avoid an import cycle). None when [telegram] is
    # not enabled (unconfigured, no effect on health); a running worker is "healthy", a
    # failed start/poll is "degraded" (never unhealthy — Telegram is an optional channel).
    telegram: Any = None
    # M10: webhook runtime status — a small {status, enabled, hmac_key_configured}
    # mapping for the Integrations surface, or None when [webhook] is not configured.
    # The route is request-driven (HMAC), so there is no background health subsystem.
    webhook: Any = None

    def uptime_sec(self) -> int:
        return int(time.monotonic() - self.started_monotonic)


def flag_planner_fault(state: AppState, detail: str) -> None:
    """Latch the planner-degraded health signal from a fail-closed persistence
    fault. Wired into :class:`~app.planner.PlannerLoop` by the lifecycle so the
    fault surfaces on /v1/health instead of being silently swallowed."""
    state.planner_degraded = True
    state.planner_detail = detail


def _database_subsystem(state: AppState) -> dict[str, Any]:
    ok = state.db.health_ok()
    return {
        "status": "healthy" if ok else "unhealthy",
        "schema_version": state.schema_version,
    }


def apply_audit_result(state: AppState, result: VerifyResult) -> None:
    """Apply a VerifyResult to runtime audit-health state.

    The single path used by startup, periodic, and manual verification so all
    three agree. On failure, health becomes unhealthy and intake is refused; on
    success, stale failure detail is cleared and the verified-at stamp advances.
    """
    state.audit_ok = result.ok
    state.audit_detail = None if result.ok else result.detail
    if result.ok:
        state.audit_verified_at = utcnow_iso()


def _audit_subsystem(state: AppState) -> dict[str, Any]:
    return {
        "status": "healthy" if state.audit_ok else "unhealthy",
        "verified_at": state.audit_verified_at,
        "detail": state.audit_detail,
    }


def _runners_subsystem(state: AppState) -> dict[str, Any]:
    mgr = state.runner_manager
    if mgr is None:
        return {"status": "healthy", "active": 0, "spawn_allowed": False,
                "detail": "not initialized"}
    available = bool(mgr.available)
    pressure = mgr.host_pressure_status()
    pressure_exceeded = bool(pressure.get("exceeded"))
    out: dict[str, Any] = {
        # Runner-infra unavailability OR host pressure refusing spawns is
        # "degraded", not "unhealthy": it pauses dispatch (queued tasks stay
        # queued) but must not make the whole service unhealthy or refuse intake.
        # Host pressure never affects already-running runners.
        "status": "healthy" if (available and not pressure_exceeded) else "degraded",
        "active": int(mgr.active_count),
        "spawn_allowed": bool(mgr.spawn_allowed()),
        # Artifact storage health is part of spawnability: a failed artifact
        # preflight or an unenforceable global cap shows here (never silently ok).
        "artifacts_ok": bool(mgr.artifacts_ok),
        # The host boot egress-firewall prerequisite (fail-closed): if the firewall
        # unit is not active, networked runners do not spawn and it shows here.
        "firewall_ok": bool(mgr.firewall_ok),
        "host_pressure": pressure,
    }
    if not available and mgr.detail:
        out["detail"] = mgr.detail
    elif pressure_exceeded and pressure.get("reason"):
        out["detail"] = pressure.get("reason")
    return out


def _planner_subsystem(state: AppState) -> dict[str, Any]:
    # Healthy by default; "degraded" (never unhealthy/503) once a fail-closed
    # persistence fault has been latched, so the stranded-task condition is visible
    # to the operator without taking the whole service down (availability > state
    # integrity, per priorities). It clears only on restart.
    if not state.planner_degraded:
        return {"status": "healthy"}
    return {"status": "degraded", "detail": state.planner_detail}


def _model_gateway_subsystem(state: AppState) -> dict[str, Any]:
    gw = state.model_gateway
    if gw is None:
        # No [models] configured: the planner feature is not enabled (M4-style
        # operation). Not a failure, so it never degrades overall health.
        return {"status": "unconfigured", "routes": {}}
    status: dict[str, Any] = gw.subsystem_status()
    return status


def _credentials_subsystem(state: AppState) -> dict[str, Any]:
    svc = state.credentials
    if svc is None or not svc.enabled:
        # No [broker] configured: the credential feature is not enabled. Not a
        # failure (never degrades overall health); fill_credential stays rejected.
        return {"status": "unconfigured"}
    # A reachable Broker with an open store is healthy; otherwise degraded (never a
    # 503) — fill_credential then fails closed with credentials_unavailable.
    return {"status": "healthy" if svc.broker_healthy() else "degraded"}


def _telegram_subsystem(state: AppState) -> dict[str, Any]:
    worker = state.telegram
    if worker is None:
        # No [telegram] enabled: the integration is not configured. Not a failure, so
        # it never degrades overall health.
        return {"status": "unconfigured"}
    status: dict[str, Any] = worker.subsystem_status()
    return status


def health_payload(state: AppState) -> tuple[dict[str, Any], int]:
    """Return the ``/v1/health`` body and the HTTP status code."""
    database = _database_subsystem(state)
    audit = _audit_subsystem(state)
    runners = _runners_subsystem(state)
    model_gateway = _model_gateway_subsystem(state)
    planner = _planner_subsystem(state)
    credentials = _credentials_subsystem(state)
    telegram = _telegram_subsystem(state)
    if state.phase is Phase.STARTING:
        status = "starting"
    elif state.phase is Phase.STOPPING:
        status = "stopping"
    elif database["status"] != "healthy" or audit["status"] != "healthy":
        status = "unhealthy"
    elif (runners["status"] != "healthy" or model_gateway["status"] == "degraded"
          or planner["status"] == "degraded" or credentials["status"] == "degraded"
          or telegram["status"] == "degraded"):
        # A model provider in use being unhealthy, a latched planner persistence
        # fault, the Broker being unreachable, or the Telegram worker being down
        # degrades (never 503s) the service (docs/04 § Health). "unconfigured"
        # does not degrade.
        status = "degraded"
    else:
        status = "healthy"
    body = {
        "status": status,
        "subsystems": {
            "config": {"status": "healthy"},
            "database": database,
            "audit_chain": audit,
            "runners": runners,
            "model_gateway": model_gateway,
            "planner": planner,
            "credentials": credentials,
            "telegram": telegram,
        },
        "version": state.app_version,
        "uptime_sec": state.uptime_sec(),
    }
    http_status = 503 if status == "unhealthy" else 200
    return body, http_status


def _task_counts(state: AppState) -> dict[str, int]:
    try:
        rows = state.db.query_all("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state")
    except Exception:  # noqa: BLE001 - status must not fail if tasks table absent
        return {}
    return {str(r["state"]): int(r["n"]) for r in rows}


def _pending_approvals(state: AppState) -> int:
    try:
        row = state.db.query_one("SELECT COUNT(*) AS n FROM approvals WHERE state = 'pending'")
    except Exception:  # noqa: BLE001 - status must not fail if the approvals table is absent
        return 0
    return int(row["n"]) if row else 0


def _lockdown_state(state: AppState) -> dict[str, Any]:
    # Defensive: system_state exists only from schema v9; a pre-v9 database (some
    # migration tests) must not make status/health fail.
    try:
        row = state.db.query_one(
            "SELECT lockdown, lockdown_changed_at, lockdown_reason FROM system_state WHERE id = 1")
    except Exception:  # noqa: BLE001
        return {"active": False, "changed_at": None, "reason": None}
    if row is None:
        return {"active": False, "changed_at": None, "reason": None}
    return {"active": bool(row["lockdown"]), "changed_at": row["lockdown_changed_at"],
            "reason": row["lockdown_reason"]}


def _integrations(state: AppState) -> dict[str, Any]:
    """Read-only Integrations snapshot (docs/05 § Integrations). Telegram and the
    webhook report their real status from M10; both are ``unconfigured`` when their
    section is absent. No secret value is ever included."""
    gw = _model_gateway_subsystem(state)
    telegram = (state.telegram.integration_status()
                if state.telegram is not None else {"status": "unconfigured"})
    webhook = state.webhook if state.webhook is not None else {"status": "unconfigured"}
    return {
        "model_routes": {"status": gw["status"], "routes": gw.get("routes", {})},
        "telegram": telegram,
        "webhook": webhook,
    }


def status_payload(state: AppState) -> dict[str, Any]:
    """Return the small ``/v1/status`` operational snapshot."""
    return {
        "version": state.app_version,
        "uptime_sec": state.uptime_sec(),
        "service_run_id": state.service_run_id,
        "schema_version": state.schema_version,
        "phase": state.phase.value,
        "previous_run_unclean": state.previous_run_unclean,
        "previous_run_id": state.previous_run_id,
        "audit_ok": state.audit_ok,
        "lockdown": _lockdown_state(state),
        "integrations": _integrations(state),
        "tasks": _task_counts(state),
        "approvals": {"pending": _pending_approvals(state)},
        "runners": {
            "available": bool(state.runner_manager.available) if state.runner_manager else False,
            "active": int(state.runner_manager.active_count) if state.runner_manager else 0,
            "spawn_allowed": (bool(state.runner_manager.spawn_allowed())
                              if state.runner_manager else False),
        },
    }
