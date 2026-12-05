"""Coordinator bootstrap and the FastAPI application with its lifespan.

``bootstrap`` performs the pre-serving startup sequence (open database, run
migrations, record the service run). ``create_app`` builds the HTTP app whose
lifespan marks the run ready, runs background checkpoint/watchdog tasks, and
performs the deterministic graceful-shutdown sequence.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from . import __version__, audit, auth, sdnotify
from .api import register_api
from .api_ui import register_ui_api
from .artifacts import ArtifactStore
from .authmw import AuthMiddleware
from .broker_client import BrokerClient
from .clock import utcnow_iso
from .config import Config
from .credentials import CredentialService
from .dispatcher import Dispatcher
from .health import (
    AppState,
    Phase,
    apply_audit_result,
    flag_planner_fault,
    health_payload,
    status_payload,
)
from .hostpressure import HostPressureMonitor
from .logging import log
from .migrations import run_migrations
from .observations import ObservationStore
from .planner import PlannerLoop
from .podman import PodmanAdapter
from .runners import RunnerManager
from .service_run import mark_clean_stop, mark_ready, start_run
from .skills import SkillService
from .tasks import TaskService
from .telegram import TelegramWorker  # core only; aiogram is imported lazily by the transport
from .webhook import register_webhook

RUNNER_RUNTIME_ROOT = "/run/taskbwoy/runners"


def _artifact_root(config: Config) -> str:
    """Artifacts live under the data directory: data/artifacts/<task_id>/."""
    return str(Path(config.database.path).parent / "artifacts")

_SUB = "coordinator"


def bootstrap(config: Config, migrations_dir: Path | None = None) -> AppState:
    """Open the database, apply migrations, and record the service run."""
    from .db import Database

    db = Database(config.database.path, config.database.busy_timeout_ms)
    log("db_opening", subsystem="database", msg="opening database", db_path=db.path)
    db.open()
    log("db_integrity_ok", subsystem="database", msg="integrity check passed", db_path=db.path)

    log("migration_start", subsystem="database", msg="checking migrations")
    result = run_migrations(db, migrations_dir)
    log(
        "migration_applied",
        subsystem="database",
        msg=f"migrations up to date (applied {len(result.applied)})",
        schema_version=result.schema_version,
        pending_count=len(result.applied),
        backup_path=result.backup_path,
    )

    # A3: verify the consequential audit chain at startup. A broken chain is not
    # fatal to boot, but health reports unhealthy and intake is refused.
    verify = db.readonly(audit.verify_chain)
    if verify.ok:
        db.execute("UPDATE audit_chain_head SET verified_at = ? WHERE id = 1", (utcnow_iso(),))
        log("audit_verified", subsystem="audit", msg="audit chain verified",
            schema_version=result.schema_version)
    else:
        log("audit_verification_failed", subsystem="audit", level="ERROR",
            msg=f"audit chain verification failed: {verify.detail}")

    run = start_run(db, __version__)
    if run.previous_run_unclean:
        log(
            "previous_run_unclean",
            subsystem=_SUB,
            level="WARNING",
            msg="previous service run ended without a clean stop",
            previous_run_id=run.previous_run_id,
        )
    log(
        "service_run_created",
        subsystem=_SUB,
        msg="service run recorded",
        service_run_id=run.id,
        previous_run_unclean=run.previous_run_unclean,
    )

    # M5 (A6) recovery: reconcile any in-flight action / unsettled model-call
    # reservation left by an unclean stop to outcome_unknown (never re-dispatched).
    # The owning tasks are aborted by the runner reconciliation during the lifespan.
    from . import dispatch

    recovered_actions, recovered_calls = dispatch.recover_interrupted(db)
    if recovered_actions or recovered_calls:
        log("m5_recovery", subsystem=_SUB,
            msg=f"reconciled {recovered_actions} in-flight action(s) and "
                f"{recovered_calls} unsettled model-call reservation(s) to outcome_unknown")
    # M8 (A6): a restart leaves durable grants open. The Broker is a SEPARATE process
    # that may still be running (Coordinator-only restart), so recovery ASKS the Broker
    # to revoke each affected session's grants and only settles the durable rows the
    # Broker confirms — a grant is never marked revoked while it could still be redeemed.
    recovery_broker = BrokerClient(config.broker.control_socket) if config.broker else None
    settled_grants, unresolved_grants = dispatch.recover_open_grants(db, recovery_broker)
    if settled_grants:
        log("m8_grant_recovery", subsystem=_SUB,
            msg=f"revoked {settled_grants} open credential grant(s) via the Broker on restart")
    if unresolved_grants:
        # Broker unreachable at startup: the rows stay open (not falsely revoked).
        # Credential use fails closed while the Broker is unreachable (Gate step 4);
        # a later restart with the Broker reachable settles them.
        log("m8_grant_recovery_unresolved", subsystem=_SUB, level="WARNING",
            msg=f"{unresolved_grants} open credential grant(s) could not be confirmed "
                "revoked (Broker unreachable); left open, credential use fails closed")

    state = AppState(
        db=db,
        app_version=__version__,
        schema_version=result.schema_version,
        service_run_id=run.id,
        previous_run_unclean=run.previous_run_unclean,
        previous_run_id=run.previous_run_id,
        started_monotonic=time.monotonic(),
        phase=Phase.STARTING,
    )
    apply_audit_result(state, verify)  # one shared path for all three verifications
    return state


def _watchdog_interval_sec() -> float | None:
    import os

    raw = os.environ.get("WATCHDOG_USEC")
    if not raw:
        return None
    try:
        usec = int(raw)
    except ValueError:
        return None
    if usec <= 0:
        return None
    return (usec / 1_000_000) / 2  # ping at half the deadline


async def _checkpoint_loop(state: AppState, interval_sec: int) -> None:
    while True:
        await asyncio.sleep(interval_sec)
        try:
            await asyncio.to_thread(state.db.checkpoint, "PASSIVE")
            log("db_checkpoint", subsystem="database", msg="passive wal checkpoint")
        except Exception as exc:  # noqa: BLE001 - loop must survive a transient error
            log(
                "db_checkpoint_error",
                subsystem="database",
                level="ERROR",
                msg="passive checkpoint failed",
                err_type=type(exc).__name__,
            )


async def _watchdog_loop(state: AppState, interval_sec: float) -> None:
    while True:
        await asyncio.sleep(interval_sec)
        if await asyncio.to_thread(state.db.health_ok):
            sdnotify.notify_watchdog()


async def _audit_verify_loop(state: AppState, interval_sec: int) -> None:
    while True:
        await asyncio.sleep(interval_sec)
        result = await asyncio.to_thread(state.db.readonly, audit.verify_chain)
        apply_audit_result(state, result)
        if result.ok:
            await asyncio.to_thread(
                state.db.execute,
                "UPDATE audit_chain_head SET verified_at = ? WHERE id = 1",
                (utcnow_iso(),),
            )
        else:
            log(
                "audit_verification_failed",
                subsystem="audit",
                level="ERROR",
                msg=f"periodic audit verification failed: {result.detail}",
            )


async def _graceful_shutdown(
    state: AppState, tasks: list[asyncio.Task[None]], runners_clean: bool = True
) -> None:
    """Run the full required shutdown sequence, fail-closed.

    ``state.clean_shutdown`` is set True only after owned runners were cleanly
    removed AND the final checkpoint succeeded AND the clean stop was durably
    recorded AND the database was closed. Any failure leaves it False (so the
    process exits non-zero and the next boot sees this run as unclean) and still
    closes the database.
    """
    if state.phase is not Phase.STOPPING:
        state.phase = Phase.STOPPING
        sdnotify.notify_stopping()
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    log("http_drain_complete", subsystem=_SUB, msg="http drain complete")

    try:
        await asyncio.to_thread(state.db.checkpoint, "TRUNCATE")
        log("db_checkpoint", subsystem="database", msg="truncating wal checkpoint")

        if not runners_clean:
            # Owned runner(s) not confirmed removed: do not record a clean stop.
            log("shutdown_not_clean", subsystem=_SUB, level="ERROR",
                msg="owned runner(s) not confirmed removed; shutdown is not clean", exit_code=1)
            state.db.close()
            return

        recorded = mark_clean_stop(state.db, state.service_run_id)
        # Establish durably that this run is now recorded as cleanly stopped,
        # whether this call made the change or a prior idempotent one did.
        row = state.db.query_one(
            "SELECT clean_stop_at FROM service_runs WHERE id = ?", (state.service_run_id,)
        )
        if row is None or row["clean_stop_at"] is None:
            raise RuntimeError("clean stop was not persisted")
        if recorded:
            log(
                "clean_stop_recorded",
                subsystem=_SUB,
                msg="clean stop recorded",
                service_run_id=state.service_run_id,
            )
    except Exception as exc:  # noqa: BLE001
        # A required shutdown step failed. Leave clean_shutdown False.
        log(
            "shutdown_not_clean",
            subsystem=_SUB,
            level="ERROR",
            msg="required shutdown step failed; shutdown is not clean",
            err_type=type(exc).__name__,
            exit_code=1,
        )
        state.db.close()
        return

    state.db.close()
    state.clean_shutdown = True  # the entire required sequence completed
    log("coordinator_stopped", subsystem=_SUB, msg="process exiting", exit_code=0)


def create_app(
    state: AppState, config: Config, *, ui_session_key: str | None = None,
    telegram_bot_token: str | None = None, webhook_hmac_key: str | None = None,
) -> FastAPI:
    # The UI session key (CSRF HMAC) is a required system secret in production;
    # server.main loads it (exit 78 if missing) and passes it here. When create_app
    # is constructed in-process without it (tests, tooling), a strong random
    # ephemeral key is generated so the auth middleware is always wired — never
    # omitted — and cookie CSRF is self-consistent within that instance.
    if ui_session_key is None:
        ui_session_key = auth.generate_token()
    # M7: the skill registry. A skill may only name routes the operator defined in
    # [models.routes], so route validation uses the configured route names (empty
    # when [models] is absent — any named route is then rejected at staging). Shared
    # by Intake (TaskService) and execution (PlannerLoop) and the /v1/skills routes.
    route_names = frozenset(config.models.routes) if config.models is not None else frozenset()
    # Durable skill staging lives at <coordinator-root>/skills/staging (docs/05): the
    # DB is <root>/data/<db>, so the root is the db path's grandparent.
    staging_dir = Path(config.database.path).resolve().parent.parent / "skills" / "staging"
    skills = SkillService(state.db, route_names=route_names, ceilings=config.budget.ceilings,
                          staging_dir=staging_dir)
    state.skills = skills

    # M8: the Credential Broker control-socket client + credential service. Present only
    # when a [broker] section is configured; otherwise credentials are not enabled and
    # fill_credential stays rejected `credentials_unavailable`.
    broker_client = BrokerClient(config.broker.control_socket) if config.broker else None
    credentials = CredentialService(state.db, broker_client)
    state.credentials = credentials

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks: list[asyncio.Task[None]] = []
        host_pressure: HostPressureMonitor | None = None
        telegram_worker: TelegramWorker | None = None
        try:
            # M3: construct + start the runner subsystem and complete its startup
            # decision (runtime root, Podman preflight, reconciliation) BEFORE
            # readiness is stamped. A degraded result (no Podman) is allowed; an
            # unexpected exception propagates and READY is never emitted.
            host_pressure = HostPressureMonitor(config.host_pressure)
            await host_pressure.start()
            artifacts = ArtifactStore(_artifact_root(config))
            manager = RunnerManager(
                state.db, PodmanAdapter(config.runner.podman_path), config.runner,
                config.shutdown, RUNNER_RUNTIME_ROOT, host_pressure, artifacts,
                # M8: each pod also runs the credential injector when a Broker is
                # configured; it needs the Broker redeem socket to bind-mount.
                credentials_enabled=config.broker is not None,
                redeem_socket=config.broker.redeem_socket if config.broker else "",
                injector_redeem_group_add=(
                    config.broker.injector_redeem_group_add if config.broker else 0),
            )
            state.runner_manager = manager
            state.observations = ObservationStore(state.db)
            state.artifacts = artifacts
            await manager.startup()
            dispatcher = Dispatcher(state.db, manager)
            # M5: the planner loop drives RUNNING tasks (plan → gate → execute →
            # observe → verify). It exists only when a model gateway is configured
            # (set in server.main() when [models] is present); otherwise running
            # tasks have no planner, exactly as in M4.
            planner_loop: PlannerLoop | None = None
            if state.model_gateway is not None and config.models is not None:
                planner_loop = PlannerLoop(
                    state.db, manager, state.model_gateway, config.models, artifacts,
                    state.observations, action_timeout_sec=config.runner.action_timeout_sec,
                    approval=config.approval,  # M6: Gate step 6 policy + approval expiry
                    skills=skills,  # M7: per-task skill execution context (routes/raises/results)
                    credentials=credentials,  # M8: fill_credential Gate step 4 + grant flow
                    grant_ttl_sec=config.broker.grant_ttl_sec if config.broker else 30,
                    # Fail-closed: an unpersistable terminal reconciliation latches the
                    # planner-degraded health signal instead of being swallowed.
                    on_persistence_fault=lambda detail: flag_planner_fault(state, detail),
                )

            # M10: start the Telegram worker if enabled (docs/04 startup step 9). It
            # builds its transport (no network) and connects in the background, so
            # readiness is never blocked on the Telegram API; a start/connect failure is
            # `degraded`, never fatal (start() never raises).
            if (config.telegram is not None and config.telegram.enabled
                    and telegram_bot_token):
                telegram_worker = TelegramWorker(
                    db=state.db, state=state, service=service, config=config.telegram,
                    bot_token=telegram_bot_token)
                state.telegram = telegram_worker
                await telegram_worker.start()

            # Only now is the service ready to serve.
            mark_ready(state.db, state.service_run_id)
            state.phase = Phase.RUNNING
            sdnotify.notify_ready()
            log(
                "coordinator_ready",
                subsystem=_SUB,
                msg="http server ready",
                bind_host=config.server.bind_host,
                bind_port=config.server.bind_port,
                service_run_id=state.service_run_id,
            )
            if config.database.checkpoint_interval_sec > 0:
                tasks.append(
                    asyncio.create_task(
                        _checkpoint_loop(state, config.database.checkpoint_interval_sec)
                    )
                )
            wd = _watchdog_interval_sec()
            if wd is not None:
                tasks.append(asyncio.create_task(_watchdog_loop(state, wd)))
            if config.audit.verify_interval_sec > 0:
                tasks.append(
                    asyncio.create_task(
                        _audit_verify_loop(state, config.audit.verify_interval_sec)
                    )
                )
            dispatcher_task = asyncio.create_task(dispatcher.loop())
            planner_task: asyncio.Task[None] | None = None
            if planner_loop is not None:
                planner_task = asyncio.create_task(planner_loop.loop())
        except BaseException as exc:
            # Startup failed: readiness is not real. Cancel anything started,
            # close the DB, and re-raise so the server does not begin serving.
            # clean_shutdown stays False -> the process exits non-zero.
            log(
                "startup_failed",
                subsystem=_SUB,
                level="ERROR",
                msg="lifespan startup failed",
                err_type=type(exc).__name__,
                exit_code=1,
            )
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if host_pressure is not None:  # stop its background loop even on this path
                with contextlib.suppress(Exception):
                    await host_pressure.stop()
            state.db.close()
            raise

        try:
            yield
        finally:
            # M10 (docs/04 graceful-shutdown step 4): stop Telegram polling first, so no
            # new command/callback is accepted once teardown begins.
            if telegram_worker is not None:
                with contextlib.suppress(Exception):
                    await telegram_worker.stop()
            # Shutdown order (M3): arm the ONE shared runner-shutdown deadline
            # first, so BOTH the in-flight provision cancellation/settlement and
            # stop_all draw down the same budget (never two private windows). Then
            # stop the dispatcher (cancels + bounded-settles any in-flight
            # provision), stop owned runners, and finally DB clean shutdown.
            manager.begin_shutdown()
            # M5: stop the planner loop first so no new action is gated/dispatched
            # once teardown begins; any in-flight dispatched action with an unknown
            # outcome stays 'dispatched' for next-boot recovery (never force-settled).
            if planner_loop is not None:
                planner_loop.stop()
                if planner_task is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await planner_task
            dispatcher.stop()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task
            # Fail closed: any exception, or any unconfirmed cleanup, means NOT
            # clean. Only an all-confirmed stop_all yields a clean lifecycle.
            runners_clean = False
            try:
                runners_clean = await manager.stop_all("shutdown")
            except Exception as exc:  # noqa: BLE001
                log("runner_shutdown_error", subsystem=_SUB, level="ERROR",
                    msg=f"runner shutdown failed: {exc}", err_type=type(exc).__name__)
            if host_pressure is not None:
                with contextlib.suppress(Exception):
                    await host_pressure.stop()
            await _graceful_shutdown(state, tasks, runners_clean)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    # M9: centralized authentication. Added as the outermost middleware so every
    # route — including any added later — is protected by default. Only /v1/health
    # and the login POST are exempt; non-/v1 (static SPA) paths carry no data.
    app.add_middleware(
        AuthMiddleware, db=state.db, ui_session_key=ui_session_key,
        session_ttl_days=config.ui.session_ttl_days)

    @app.get("/v1/health")
    async def health() -> JSONResponse:
        body, status = health_payload(state)
        return JSONResponse(content=body, status_code=status)

    @app.get("/v1/status")
    async def status() -> JSONResponse:
        return JSONResponse(content=status_payload(state))

    service = TaskService(state.db, config.budget, list(config.targets.system.entries),
                          skills=skills)
    register_api(app, state, service)
    register_ui_api(app, state, ui_session_key=ui_session_key,
                    session_ttl_days=config.ui.session_ttl_days)

    # M10: the signed iOS Shortcut webhook. Its runtime status feeds the Integrations
    # surface whenever [webhook] is configured; the route is served only when the
    # webhook is enabled AND its HMAC key is available (in production server.main loads
    # the key, exit 78 if an enabled webhook has none). The auth middleware exempts the
    # route from Bearer/session auth; the route itself verifies the HMAC.
    if config.webhook is not None:
        key_configured = bool(webhook_hmac_key)
        enabled = config.webhook.enabled
        state.webhook = {
            "status": "healthy" if (enabled and key_configured) else "disabled",
            "enabled": enabled, "hmac_key_configured": key_configured}
        if enabled and webhook_hmac_key:
            register_webhook(app, state, service, hmac_key=webhook_hmac_key,
                             config=config.webhook)

    _mount_ui_static(app, config)

    return app


def _mount_ui_static(app: FastAPI, config: Config) -> None:
    """Serve the built SPA bundle (ui/dist) with history-mode fallback, when
    configured. Non-/v1 paths are public (the shell exposes no data); a client
    route that is not a real file falls back to index.html. Absent/unbuilt → not
    served (Caddy may serve it, or this is an API-only run)."""
    if not config.ui.static_dir:
        return
    dist = Path(config.ui.static_dir)
    index = dist / "index.html"
    if not dist.is_dir() or not index.is_file():
        return
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{full_path:path}", response_model=None)
    async def spa(full_path: str) -> FileResponse | JSONResponse:
        if full_path == "v1" or full_path.startswith("v1/"):
            return JSONResponse(status_code=404,
                                content={"error": {"code": "not_found", "message": "no route"}})
        candidate = dist / full_path
        if full_path and candidate.is_file() and _within(dist, candidate):
            return FileResponse(str(candidate))
        return FileResponse(str(index))  # history-mode client route


def _within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False
