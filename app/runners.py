"""Runner lifecycle: durable session state (WHY) and Podman mechanics (HOW).

``RunnerService`` owns the Coordinator-authoritative database changes — each one
transaction coupling a task transition, the ``runner_sessions`` row, and the
consequential audit event. ``RunnerManager`` owns the external Podman mechanics
and the side-effect ordering that keeps state deterministic across a Coordinator
crash. Destructive operations are ownership-verified; "confirmed absent" means
TaskBwoy actually established absence, never that a command merely failed. The
runner itself never writes the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import audit
from .artifacts import ArtifactStorageError, ArtifactStore
from .clock import utcnow_iso
from .config import RunnerConfig, ShutdownConfig
from .db import Database
from .errors import RunnerUnavailable
from .hostpressure import HostPressureMonitor
from .injector_client import InjectorClient
from .logging import log
from .observations import (
    ObservationSanitizationError,
    ObservationSanitizer,
    ObservationStore,
    RawObservation,
    initial_navigation_url,
    load_active_authorizations,
    select_initial_authorization,
)
from .podman import PodmanAdapter, PodmanError, RunnerLimits
from .state import TaskState, is_terminal
from .tasks import transition_task_tx
from .uds import ChannelError, RunnerChannel
from .ulid import new_ulid

_FAILURE_REASONS = frozenset({"spawn_failed", "ready_timeout", "heartbeat_lost", "oom"})
_CONFIRMED_GONE = frozenset({"absent", "removed"})
EXECUTOR_SOCK_IN_POD = "/run/taskbwoy/executor.sock"
# M8 injector container (same pod): the runner dir is bind-mounted so the injector
# creates its UDS there (the Coordinator connects to it on the host), and the Broker
# redeem socket is bind-mounted read-write into THIS container only. The injector
# reaches the executor's Chromium over the pod-local CDP port.
RUNNER_DIR_IN_POD = "/run/taskbwoy"
INJECTOR_SOCK_IN_POD = "/run/taskbwoy/injector.sock"
REDEEM_SOCK_IN_POD = "/run/taskbwoy-broker/redeem.sock"
INJECTOR_CDP_URL = "http://127.0.0.1:9222"
# Image runner user; pod-level keep-id maps the host taskbwoy uid/gid to it.
RUNNER_UID = 1000
RUNNER_GID = 1000
_PREFLIGHT_RETRY_SEC = 5.0
# One hard deadline for the whole forced external pod-removal phase, for
# NON-lifecycle callers (e.g. a direct stop_all with no shutdown in progress).
# A fixed M3 constant, deliberately NOT an operator config knob.
_FORCED_CLEANUP_DEADLINE_SEC = 30.0
# The single absolute budget for ALL of Coordinator runner shutdown once lifespan
# teardown begins: in-flight provision cancellation/settlement, graceful shutdown
# requests, the shared runner_grace wait, ownership verification, forced removal,
# confirmation, and reaping of outstanding Podman CLI processes — together, under
# ONE monotonic deadline. No phase resets it. With http_drain_sec <= 60, this
# keeps the whole stop inside the unit's TimeoutStopSec=120 with headroom for DB
# finalization and best-effort ExecStopPost. A fixed M3 constant, not a knob.
_RUNNER_SHUTDOWN_DEADLINE_SEC = 40.0
# A tail slice of that one budget (NOT added to it) held back from new external
# work so there is always time to cancel/reap outstanding Podman children and do
# local UDS teardown before the hard deadline. External-work waits use the budget
# MINUS this reserve; cancellation/reap/teardown use the absolute remaining.
_RUNNER_SHUTDOWN_RESERVE_FRAC = 0.15


@dataclass(frozen=True)
class RunnerSession:
    id: str
    task_id: str
    pod_name: str
    started_at: str
    ready_at: str | None
    ended_at: str | None
    exit_reason: str | None
    peak_mem_mb: int | None


def _row_to_session(row: Any) -> RunnerSession:
    return RunnerSession(
        id=row["id"], task_id=row["task_id"], pod_name=row["pod_name"],
        started_at=row["started_at"], ready_at=row["ready_at"], ended_at=row["ended_at"],
        exit_reason=row["exit_reason"], peak_mem_mb=row["peak_mem_mb"],
    )


class RunnerService:
    """Coordinator-authoritative runner-session persistence + audit coupling."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def provision_intent(self, task_id: str) -> RunnerSession:
        runner_id = new_ulid()
        pod_name = f"tb-{runner_id}"
        now = utcnow_iso()
        with self._db.transaction() as conn:
            transition_task_tx(conn, task_id=task_id, to=TaskState.STARTING, reason="provisioning")
            conn.execute(
                "INSERT INTO runner_sessions(id, task_id, pod_name, started_at) "
                "VALUES (?, ?, ?, ?)",
                (runner_id, task_id, pod_name, now),
            )
            audit.append(conn, event_type="runner_created", actor="system", task_id=task_id,
                         payload={"runner_id": runner_id, "pod_name": pod_name})
        got = self.get(runner_id)
        assert got is not None
        return got

    def mark_ready(self, runner_id: str) -> None:
        with self._db.transaction() as conn:
            session = conn.execute(
                "SELECT task_id FROM runner_sessions WHERE id = ? AND ended_at IS NULL",
                (runner_id,),
            ).fetchone()
            if session is None:
                return
            conn.execute(
                "UPDATE runner_sessions SET ready_at = ? WHERE id = ? AND ready_at IS NULL",
                (utcnow_iso(), runner_id),
            )
            audit.append(conn, event_type="runner_ready", actor="system",
                         task_id=session["task_id"], payload={"runner_id": runner_id})

    def close_session(
        self,
        runner_id: str,
        *,
        exit_reason: str,
        task_to: TaskState | None = None,
        task_reason: str | None = None,
        peak_mem_mb: int | None = None,
    ) -> bool:
        now = utcnow_iso()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT task_id, ended_at FROM runner_sessions WHERE id = ?", (runner_id,)
            ).fetchone()
            if row is None or row["ended_at"] is not None:
                return False
            conn.execute(
                "UPDATE runner_sessions SET ended_at = ?, exit_reason = ?, "
                "peak_mem_mb = COALESCE(?, peak_mem_mb) WHERE id = ?",
                (now, exit_reason, peak_mem_mb, runner_id),
            )
            event = "runner_failed" if exit_reason in _FAILURE_REASONS else "runner_stopped"
            audit.append(conn, event_type=event, actor="system", task_id=row["task_id"],
                         payload={"runner_id": runner_id, "exit_reason": exit_reason})
            if task_to is not None:
                state = conn.execute(
                    "SELECT state FROM tasks WHERE id = ?", (row["task_id"],)
                ).fetchone()
                if state is not None and not is_terminal(TaskState(state["state"])):
                    transition_task_tx(conn, task_id=row["task_id"], to=task_to,
                                       reason=task_reason or exit_reason)
        return True

    def get(self, runner_id: str) -> RunnerSession | None:
        row = self._db.query_one("SELECT * FROM runner_sessions WHERE id = ?", (runner_id,))
        return _row_to_session(row) if row is not None else None

    def open_sessions(self) -> list[RunnerSession]:
        rows = self._db.query_all("SELECT * FROM runner_sessions WHERE ended_at IS NULL")
        return [_row_to_session(r) for r in rows]

    def active_for_task(self, task_id: str) -> RunnerSession | None:
        row = self._db.query_one(
            "SELECT * FROM runner_sessions WHERE task_id = ? AND ended_at IS NULL", (task_id,)
        )
        return _row_to_session(row) if row is not None else None

    def orphan_reconciled(self, runner_id: str, pod_name: str, action: str) -> None:
        with self._db.transaction() as conn:
            audit.append(conn, event_type="runner_orphan_reconciled", actor="system",
                         task_id=None, payload={"runner_id": runner_id, "pod_name": pod_name,
                                                "action": action})


@dataclass
class _Active:
    channel: RunnerChannel
    task_id: str
    pod_name: str
    monitor: asyncio.Task[None] | None = None


class _InitialObservationError(Exception):
    """The runner is alive but the initial navigation/observation did not succeed
    (e.g. the first target failed to load). The task fails; it is NOT runner loss."""


class _RunnerLostError(Exception):
    """The runner channel closed/went fatal while capturing the initial
    observation — a genuine runner loss."""


def ensure_runtime_root(root: str) -> None:
    """Create and lock down the runner runtime root. Raises OSError on failure."""
    Path(root).mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)


def _systemctl_unit_active(unit: str) -> bool:
    """True iff ``unit`` is an active systemd unit. A plain read-only
    ``systemctl is-active`` query — no privilege, no firewall-policy inspection;
    it is the Coordinator's fail-closed proxy for "the boot egress firewall
    loaded". Any failure to determine the state is treated as NOT active."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=5.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == "active"


class RunnerManager:
    """External Podman mechanics + side-effect ordering. Owns no task policy."""

    def __init__(
        self,
        db: Database,
        podman: PodmanAdapter,
        config: RunnerConfig,
        shutdown: ShutdownConfig,
        runtime_root: str,
        host_pressure: HostPressureMonitor,
        artifacts: ArtifactStore,
        firewall_probe: Callable[[str], bool] | None = None,
        credentials_enabled: bool = False,
        redeem_socket: str = "",
        injector_redeem_group_add: int = 0,
    ) -> None:
        self._db = db
        self._podman = podman
        self._cfg = config
        self._shutdown = shutdown
        self._root = runtime_root
        self._host_pressure = host_pressure
        self._artifacts = artifacts
        # M8: when credentials are enabled, each pod also runs an injector container
        # (with the Broker redeem socket bind-mounted) alongside the executor.
        self._credentials_enabled = credentials_enabled
        self._redeem_socket = redeem_socket
        # Container gid the injector is given via --group-add; the rootless userns maps
        # it to the host subgid that group-owns the Broker redeem socket (see
        # BrokerConfig.injector_redeem_group_add). 0 => not configured (no group-add).
        self._injector_redeem_group_add = injector_redeem_group_add
        # Injectable so unit tests need no real systemd; production uses the
        # unprivileged `systemctl is-active` probe.
        self._firewall_probe = firewall_probe or _systemctl_unit_active
        self._service = RunnerService(db)
        self._observations = ObservationStore(db)
        self._sanitizer = ObservationSanitizer()
        self._active: dict[str, _Active] = {}
        self._available = False  # may we SPAWN? (podman + image + runtime + network + no cleanup)
        self._detail: str | None = "not initialized"
        self._runtime_ok = False
        self._podman_ok = False  # can we QUERY/MANAGE podman? (decoupled from spawnability)
        self._image_ok = False
        self._network_ok = False  # dedicated runner egress network present (fail-closed)
        self._firewall_ok = False  # host boot egress-firewall unit active (fail-closed)
        self._artifacts_ok = False  # artifact root writable + global cap enforceable
        self._pending_cleanup = False  # a session/pod could not be reconciled yet
        self._last_preflight = 0.0
        self._shutdown_deadline: float | None = None  # monotonic; the one shared budget
        self._shutdown_reserve = 0.0  # tail of the budget kept for reap/teardown

    # -- status --------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._available

    @property
    def detail(self) -> str | None:
        return self._detail

    @property
    def artifacts_ok(self) -> bool:
        """Artifact storage is writable and its global cap is enforceable. Folds
        into spawnability (no artifact storage → no new browser runner)."""
        return self._artifacts_ok

    @property
    def firewall_ok(self) -> bool:
        """The host boot egress-firewall unit is active (or the check is not
        applicable). Folds into spawnability so a runner never spawns onto the
        browser network while the egress policy is absent."""
        return self._firewall_ok

    @property
    def active_count(self) -> int:
        return len(self._active)

    def spawn_allowed(self) -> bool:
        """May we start a NEW runner now? Requires the subsystem available, room
        under max_concurrent, and host pressure below thresholds. Host pressure
        never affects already-running runners."""
        return (self._available and len(self._active) < self._cfg.max_concurrent
                and not self._host_pressure.exceeded())

    def host_pressure_status(self) -> dict[str, object]:
        return self._host_pressure.status()

    def active_session(self, task_id: str) -> RunnerSession | None:
        return self._service.active_for_task(task_id)

    def has_live_session(self, task_id: str) -> bool:
        """True only when the task has an open runner session AND a live in-process
        executor channel. After an unclean restart the DB session row may persist
        (ended_at NULL) with no ``_active`` channel until reconciliation settles it;
        the M5 planner loop must not resume such a task (it is pending A6 abort by
        runner reconciliation), so it keys readiness off this, not the DB row alone."""
        session = self._service.active_for_task(task_id)
        return session is not None and session.id in self._active

    def _injector_sock_path(self, runner_id: str) -> str:
        return os.path.join(self._root, runner_id, "injector.sock")

    async def _spawn_injector(
        self, session: RunnerSession, task_id: str, labels: dict[str, str]
    ) -> None:
        try:
            await self._podman.run_injector(
                pod_name=session.pod_name, container_name=f"{session.pod_name}-injector",
                image_ref=self._cfg.image,
                limits=RunnerLimits(self._cfg.cpus, self._cfg.memory_limit_mb,
                                    self._cfg.pids_limit),
                runner_dir_host=os.path.join(self._root, session.id),
                runner_dir_container=RUNNER_DIR_IN_POD,
                redeem_host_path=self._redeem_socket,
                redeem_container_path=REDEEM_SOCK_IN_POD,
                labels=labels,
                group_add=([str(self._injector_redeem_group_add)]
                           if self._injector_redeem_group_add else None),
                env={"TASKBWOY_INJECTOR_SOCK": INJECTOR_SOCK_IN_POD,
                     "TASKBWOY_REDEEM_SOCK": REDEEM_SOCK_IN_POD,
                     "TASKBWOY_RUNNER_SESSION_ID": session.id,
                     "TASKBWOY_CDP_URL": INJECTOR_CDP_URL,
                     "TASKBWOY_MAX_FRAME_BYTES": str(self._cfg.max_frame_bytes)})
        except PodmanError as exc:
            log("injector_spawn_failed", subsystem="runners", level="WARNING",
                msg=f"injector container did not start: {exc}", task_id=task_id)

    async def fill_credential(
        self, task_id: str, *, grant_id: str, element: str
    ) -> dict[str, Any]:
        """Ask the task's injector to fill ``element`` against ``grant_id`` (no value
        in the request). Raises ChannelError if the task has no live session."""
        session = self.active_session(task_id)
        if session is None:
            raise ChannelError(f"no active runner session for task {task_id}")
        client = InjectorClient(self._injector_sock_path(session.id))
        return await asyncio.to_thread(client.fill, grant_id=grant_id, element=element)

    async def observe(self, task_id: str, *, timeout: float) -> dict[str, Any]:
        """Request a fresh executor observation of the current page (used to capture
        the page after an injector credential fill)."""
        session = self.active_session(task_id)
        if session is None:
            raise ChannelError(f"no active runner session for task {task_id}")
        active = self._active.get(session.id)
        if active is None:
            raise ChannelError(f"no live executor channel for task {task_id}")
        return await active.channel.observe(timeout)

    async def execute_action(
        self, task_id: str, action_id: str, action: dict[str, Any], *, action_timeout_sec: float
    ) -> dict[str, Any]:
        """Send one gated browser action to the task's live executor and return the
        raw executor response (``{status, error_code?, final_url, observation}``).

        The executor is given ``action_timeout_sec`` as its own bound; the
        Coordinator waits strictly longer so the executor's bound wins. Raises
        :class:`ChannelError` if the task has no live channel (treated as runner
        loss by the caller) or the channel dies. The one-in-flight-action invariant
        is enforced by the caller via the ``actions`` table, not here."""
        session = self.active_session(task_id)
        if session is None:
            raise ChannelError(f"no active runner session for task {task_id}")
        active = self._active.get(session.id)
        if active is None:
            raise ChannelError(f"no live executor channel for task {task_id}")
        return await active.channel.execute(
            action_id, action, float(action_timeout_sec),
            timeout=float(action_timeout_sec) + 15.0,
        )

    # -- shared shutdown deadline -------------------------------------------

    def begin_shutdown(self) -> None:
        """Arm the single absolute monotonic budget covering ALL of runner
        shutdown. Idempotent: once armed it is never reset, so no later phase
        (provision settlement, grace wait, forced removal) can extend it."""
        if self._shutdown_deadline is None:
            self._shutdown_deadline = time.monotonic() + _RUNNER_SHUTDOWN_DEADLINE_SEC
            self._shutdown_reserve = _RUNNER_SHUTDOWN_DEADLINE_SEC * _RUNNER_SHUTDOWN_RESERVE_FRAC

    def _remaining(self) -> float | None:
        """Seconds left in the shared shutdown budget, or None when not shutting
        down (callers then fall back to their own standalone bound)."""
        if self._shutdown_deadline is None:
            return None
        return self._shutdown_deadline - time.monotonic()

    def _work_budget(self) -> float | None:
        """Budget for new EXTERNAL work (shutdown requests, grace wait, ownership
        verification/removal): the shared remaining MINUS the reserve, so external
        work always stops early enough to leave the reserve for cancellation,
        Podman reaping, and local teardown. None when not shutting down."""
        remaining = self._remaining()
        if remaining is None:
            return None
        return max(0.0, remaining - self._shutdown_reserve)

    async def _bounded(self, aw: Awaitable[Any], budget: float | None) -> bool:
        """Await ``aw`` but never block past ``budget`` seconds (None → not
        shutting down, so await fully). On expiry, cancel it — a Podman op then
        reaps its child via ``_default_run`` — and reap WITHIN the absolute shared
        remaining (the reserve), never past the hard deadline. Returns True iff it
        completed. A self-raised error counts as completed (callers treat UDS
        teardown and shutdown sends as best-effort)."""
        if budget is None:
            with contextlib.suppress(Exception):
                await aw
            return True
        task: asyncio.Task[Any] = asyncio.ensure_future(aw)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max(0.0, budget))
            return True
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            task.cancel()
            # Reap within whatever of the ONE shared budget is actually left — the
            # reserve in the normal case, but NEVER a manufactured floor once the
            # absolute deadline has passed (tail <= 0 → an immediate, non-blocking
            # poll, not a fresh 50ms window).
            tail = self._remaining()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(task),
                                       timeout=None if tail is None else max(0.0, tail))
            return False
        except Exception:  # noqa: BLE001 - best-effort teardown/send; its own failure
            return True

    def _force_pending_cleanup(self, session: RunnerSession, why: str) -> None:
        """Leave the authoritative session OPEN and the subsystem unavailable/
        pending-cleanup. Used when settlement could not confirm absence (a raised
        compensation or an expired shared deadline) — never a false close."""
        self._available = False
        self._pending_cleanup = True
        self._detail = f"runner {session.id} {why}"

    # -- startup / recovery --------------------------------------------------

    def _prepare_runtime_root(self) -> bool:
        try:
            ensure_runtime_root(self._root)
        except OSError as exc:
            self._runtime_ok = False
            self._detail = f"runtime root unavailable: {exc}"
            return False
        self._runtime_ok = True
        return True

    def _prepare_artifacts(self) -> bool:
        """Artifact-storage preflight: the root is writable, stale temp files are
        cleared, and the global cap is enforceable (a prune succeeds). A failure
        here is a DEGRADED condition — reflected in availability/health, never
        silently swallowed — but is NOT fatal to the HTTP service. It is re-run by
        ``ensure_ready``/``_refresh`` so storage recovers without a restart."""
        try:
            self._artifacts.ensure_root()
            self._artifacts.cleanup_temp()
        except OSError as exc:
            self._artifacts_ok = False
            self._detail = f"artifact storage unavailable: {exc}"
            return False
        result = self._artifacts.prune()
        if result.error is not None:
            self._artifacts_ok = False
            self._detail = f"artifact cap not enforceable: {result.error}"
            return False
        self._artifacts_ok = True
        return True

    def _mark_artifacts_degraded(self, why: str) -> None:
        """Flip artifact storage (and thus spawnability) to degraded after a
        hard-cap failure during a live write. Running work is untouched; new
        spawns pause until ``_prepare_artifacts`` passes again (no restart)."""
        self._artifacts_ok = False
        self._available = False
        self._detail = f"artifact storage degraded: {why}"

    async def _probe_podman(self) -> bool:
        try:
            await self._podman.version()
        except PodmanError as exc:
            self._podman_ok = False
            self._detail = f"podman unavailable: {exc}"
            return False
        self._podman_ok = True
        return True

    async def _check_image(self) -> bool:
        try:
            return await self._podman.image_exists(self._cfg.image)
        except PodmanError as exc:
            self._podman_ok = False
            self._detail = f"podman unavailable: {exc}"
            return False

    async def _check_network(self) -> bool:
        """Fail-closed egress prerequisite the Coordinator CAN verify: the
        dedicated runner network exists. (The host nftables egress policy is
        operator-installed host setup — see docs/04 — and cannot be verified from
        a rootless, non-root Coordinator.) ``network == "none"`` needs no network."""
        if self._cfg.network == "none":
            return True
        try:
            return await self._podman.network_exists(self._cfg.network)
        except PodmanError as exc:
            self._podman_ok = False
            self._detail = f"podman unavailable: {exc}"
            return False

    def _check_firewall(self) -> bool:
        """Fail-closed egress prerequisite, parallel to ``_check_network``: the
        host systemd unit that loads the runner egress policy at boot is active.

        A rootless, non-root Coordinator cannot read nft rules, but it CAN observe
        whether the boot firewall unit activated — an ordinary ``systemctl
        is-active`` query (no privilege, no policy inspection, no tamper defense).
        This closes the gap where the host comes up with the runner network but
        WITHOUT the egress policy (e.g. ``nftables.service`` failed activation): a
        networked runner must not spawn then. ``network == "none"`` (no egress)
        needs no firewall; otherwise the prerequisite is mandatory
        (``egress_firewall_unit`` is validated non-empty — there is no config
        bypass; tests inject ``firewall_probe`` instead)."""
        if self._cfg.network == "none":
            return True
        try:
            return self._firewall_probe(self._cfg.egress_firewall_unit)
        except Exception:  # noqa: BLE001 - any probe failure is fail-closed
            return False

    def _recompute_available(self) -> None:
        """Spawnability = Podman reachable AND image present AND runtime root
        writable AND the dedicated runner network present AND the boot egress
        firewall active AND artifact storage healthy AND nothing pending cleanup.
        Podman reachability alone (used for reconciliation) is tracked separately
        in ``_podman_ok``."""
        self._available = (self._podman_ok and self._image_ok and self._network_ok
                           and self._firewall_ok and self._runtime_ok
                           and self._artifacts_ok and not self._pending_cleanup)
        if self._available:
            self._detail = None
        elif (not self._podman_ok or not self._runtime_ok or not self._artifacts_ok
                or self._pending_cleanup):
            pass  # detail already set by the probe / runtime root / artifacts / reconcile
        elif not self._image_ok:
            self._detail = "runner image not found"
        elif not self._network_ok:
            self._detail = f"runner egress network '{self._cfg.network}' not found"
        elif not self._firewall_ok:
            self._detail = (f"runner egress firewall unit "
                            f"'{self._cfg.egress_firewall_unit}' not active")

    async def _refresh(self) -> None:
        """Probe the environment and reconcile. "Can query/manage Podman" is
        deliberately decoupled from "can spawn": whenever Podman is reachable we
        reconcile open sessions and stale pods even if the configured image is
        missing or the runtime root is unwritable. Only spawning is gated on
        those. Unexpected (non-PodmanError, non-RunnerUnavailable) exceptions
        propagate so startup does not falsely signal READY."""
        self._prepare_runtime_root()
        self._prepare_artifacts()
        # Firewall preflight is independent of Podman (offloaded so the brief
        # systemctl query never blocks the event loop).
        self._firewall_ok = await asyncio.to_thread(self._check_firewall)
        if await self._probe_podman():
            try:
                await self.reconcile()
                self._pending_cleanup = False
            except RunnerUnavailable:
                self._pending_cleanup = True  # detail set by reconcile
            self._image_ok = await self._check_image()
            self._network_ok = await self._check_network() if self._podman_ok else False
        else:
            self._image_ok = False
            self._network_ok = False
        self._recompute_available()

    async def startup(self) -> None:
        """Runner-subsystem startup, BEFORE readiness is signalled.

        Degraded conditions (runtime root unwritable, artifact storage
        unavailable or cap not enforceable, Podman/image/network unavailable, open
        sessions pending cleanup) leave spawning disabled but let the HTTP service
        become ready. Any other (unexpected) exception propagates so the process
        does NOT signal READY.
        """
        await self._refresh()

    async def ensure_ready(self) -> None:
        """Bounded probe/reconcile retry so a transient Podman outage recovers
        without a Coordinator restart. Called by the dispatcher each tick."""
        if self._available:
            return
        now = time.monotonic()
        if now - self._last_preflight < _PREFLIGHT_RETRY_SEC:
            return
        self._last_preflight = now
        await self._refresh()

    async def ensure_spawn_prerequisites(self) -> bool:
        """Freshly re-verify the egress prerequisites immediately before admitting
        a NEW networked runner — the dedicated runner network still exists AND the
        boot firewall unit is still active — never relying on cached startup state.

        ``ensure_ready`` short-circuits while available, so a network or firewall
        that went away AFTER startup would otherwise leave ``spawn_allowed`` stale-
        true and admit a runner with no egress boundary. This re-probes exactly
        those two prerequisites (admission-time only — not continuous monitoring),
        folds the result into availability/health, and returns whether a spawn may
        proceed now. A ``network == "none"`` runner needs neither prerequisite and
        is unaffected (both checks return True without probing). When a prerequisite
        has returned, the same Coordinator process recovers via ``ensure_ready``'s
        retry with no restart."""
        if not self._available:
            return False
        if self._podman_ok:
            self._network_ok = await self._check_network()
            self._firewall_ok = await asyncio.to_thread(self._check_firewall)
        else:
            self._network_ok = False
            self._firewall_ok = False
        self._recompute_available()
        return self.spawn_allowed()

    # -- ownership-verified cleanup -----------------------------------------

    async def _verify_and_remove(self, pod_name: str, runner_id: str, task_id: str) -> str:
        """Return 'absent' | 'removed' | 'mismatch' | 'unconfirmed'.

        Removes the pod only if it exists AND its labels prove it is this exact
        TaskBwoy runner. A same-named but unowned/mismatched pod is never removed.
        """
        try:
            if not await self._podman.pod_exists(pod_name):
                return "absent"
            labels = await self._podman.pod_labels(pod_name)
        except PodmanError:
            return "unconfirmed"
        if labels is None:
            return "absent"
        expected = {"taskbwoy.managed": "true", "taskbwoy.runner_id": runner_id,
                    "taskbwoy.task_id": task_id}
        if any(labels.get(k) != v for k, v in expected.items()):
            return "mismatch"
        try:
            await self._podman.pod_remove(pod_name)
            gone = not await self._podman.pod_exists(pod_name)
        except PodmanError:
            return "unconfirmed"
        return "removed" if gone else "unconfirmed"

    async def _remove_orphan(self, pod_name: str) -> str:
        try:
            if not await self._podman.pod_exists(pod_name):
                return "absent"
            labels = await self._podman.pod_labels(pod_name)
        except PodmanError:
            return "unconfirmed"
        if labels is None:
            return "absent"
        runner_id = labels.get("taskbwoy.runner_id")
        if (labels.get("taskbwoy.managed") != "true" or not runner_id
                or not labels.get("taskbwoy.task_id") or pod_name != f"tb-{runner_id}"):
            return "mismatch"
        try:
            await self._podman.pod_remove(pod_name)
            gone = not await self._podman.pod_exists(pod_name)
        except PodmanError:
            return "unconfirmed"
        return "removed" if gone else "unconfirmed"

    # -- provision -----------------------------------------------------------

    async def provision(self, task_id: str) -> RunnerSession:
        session = self._service.provision_intent(task_id)  # Transaction A
        channel = RunnerChannel(self._sock_path(session.id), self._cfg.max_frame_bytes)
        try:
            await channel.start()
            labels = self._labels(session.id, task_id)
            await self._podman.pod_create(
                session.pod_name, labels,
                userns=f"keep-id:uid={RUNNER_UID},gid={RUNNER_GID}",
                network=self._cfg.network, dns=self._cfg.dns,
            )
            await self._podman.run_executor(
                pod_name=session.pod_name, container_name=f"{session.pod_name}-executor",
                image_ref=self._cfg.image,
                limits=RunnerLimits(self._cfg.cpus, self._cfg.memory_limit_mb,
                                    self._cfg.pids_limit),
                sock_host_path=self._sock_path(session.id),
                sock_container_path=EXECUTOR_SOCK_IN_POD, labels=labels,
                env={"TASKBWOY_HEARTBEAT_SEC": str(self._cfg.heartbeat_interval_sec),
                     "TASKBWOY_MAX_FRAME_BYTES": str(self._cfg.max_frame_bytes)},
                shm_size_mb=self._cfg.shm_size_mb,
            )
            ready = await channel.wait_ready(self._cfg.ready_timeout_sec)
            running = await self._podman.pod_running(session.pod_name)
            if not (ready and running):
                reason = "ready_timeout" if channel.fatal_reason is None else "spawn_failed"
                await self._fail_after_pod(session, channel, reason)
                return self._reload(session.id)
            # mark_ready is a synchronous DB transaction; no await, so no
            # cancellation window before the initial observation below.
            self._service.mark_ready(session.id)
            # M8: start the per-runner credential injector (best effort; a failure does
            # not fail the task — a later fill_credential then fails injector_unavailable).
            if self._credentials_enabled and self._redeem_socket:
                await self._spawn_injector(session, task_id, labels)
            # M4: drive the initial authorized navigation, store the sanitized
            # observation, and transition starting -> running ATOMICALLY. Failure
            # here is classified (runner loss vs. an initial-action failure) and
            # never leaves the task `running` without its stored observation.
            try:
                await self._initial_observation(session, channel, task_id)
            except _InitialObservationError as exc:
                log("runner_initial_observation_failed", subsystem="runners", level="WARNING",
                    msg=str(exc), task_id=task_id)
                await self._settle(session, channel, exit_reason="spawn_failed",
                                   task_to=TaskState.FAILED,
                                   task_reason="initial_observation_failed")
                return self._reload(session.id)
            except _RunnerLostError as exc:
                log("runner_lost_during_init", subsystem="runners", level="WARNING",
                    msg=str(exc), task_id=task_id)
                await self._fail_after_pod(session, channel, "heartbeat_lost")
                return self._reload(session.id)
            active = _Active(channel=channel, task_id=task_id, pod_name=session.pod_name)
            active.monitor = asyncio.create_task(self._monitor(session.id, active))
            self._active[session.id] = active
            return self._reload(session.id)
        except asyncio.CancelledError:
            # Any cancellation at ANY await after Transaction A settles through the
            # SAME cancellation-safe path, then the cancellation propagates. Never
            # an open session + possibly-live pod + untracked _active + spawnable.
            await self._settle(session, channel, exit_reason="shutdown",
                               task_to=TaskState.ABORTED, task_reason="shutdown")
            raise
        except Exception as exc:  # noqa: BLE001 - deterministic settlement below
            log("runner_spawn_error", subsystem="runners", level="ERROR",
                msg=f"provision failed: {exc}", err_type=type(exc).__name__)
            await self._fail_after_pod(session, channel, "spawn_failed")
            return self._reload(session.id)

    async def _initial_observation(
        self, session: RunnerSession, channel: RunnerChannel, task_id: str
    ) -> None:
        """Navigate the executor to the task's first authorized target, sanitize
        the observation, and commit it with ``starting -> running`` atomically.

        Raises ``_RunnerLostError`` if the channel dies (genuine runner loss)
        or ``_InitialObservationError`` if the runner is alive but the navigation/
        observation did not succeed. ``asyncio.CancelledError`` propagates to the
        caller's cancellation-safe settlement."""
        auths = load_active_authorizations(self._db, task_id)
        initial = select_initial_authorization(auths)
        if initial is None:  # intake guarantees >= 1 authorization; defensive
            raise _InitialObservationError("no active authorization for initial navigation")
        url = initial_navigation_url(initial)
        try:
            resp = await channel.execute(
                new_ulid(), {"type": "navigate", "url": url},
                float(self._cfg.ready_timeout_sec),
                timeout=float(self._cfg.ready_timeout_sec) + 15.0,
            )
        except ChannelError as exc:
            raise _RunnerLostError(str(exc)) from exc
        if resp.get("status") != "succeeded" or not isinstance(resp.get("observation"), dict):
            raise _InitialObservationError(
                f"initial navigate to {url} failed: {resp.get('error_code', 'unknown')}")
        raw = RawObservation.model_validate(resp["observation"])
        try:
            result = self._sanitizer.sanitize(raw)
        except ObservationSanitizationError as exc:
            # An authority-critical field (e.g. an implausibly long final URL)
            # cannot be stored truthfully; fail the task rather than persist a
            # misleading/truncated observation. Not a runner loss.
            raise _InitialObservationError(f"observation rejected: {exc}") from exc
        obs_id = new_ulid()
        screenshot_path: str | None = None
        if result.screenshot_bytes is not None:
            try:
                # Offload the blocking artifact write (fsync + retention walk) so
                # it never stalls the event loop / the UDS heartbeat reader.
                screenshot_path = await asyncio.to_thread(
                    self._artifacts.write_screenshot, task_id, obs_id,
                    result.screenshot_bytes)
            except (ArtifactStorageError, OSError) as exc:
                # Hard-cap OR ordinary storage I/O failure: store the observation
                # WITHOUT the screenshot (still truthful) and degrade artifact
                # storage so new spawns pause until a later preflight recovers.
                # Running work is not killed; recovery needs no restart. A
                # ValueError here would mean an invalid Coordinator-minted ULID
                # artifact path — an invariant/programming failure, NOT a routine
                # storage outage — so it is deliberately NOT caught and propagates.
                log("artifact_write_degraded", subsystem="runners", level="ERROR",
                    msg=f"screenshot not stored; artifact storage degraded: {exc}",
                    task_id=task_id, err_type=type(exc).__name__)
                self._mark_artifacts_degraded(str(exc))
        sanitized = result.observation
        if screenshot_path is None and sanitized.has_screenshot:
            sanitized = sanitized.model_copy(update={"has_screenshot": False})
        try:
            self._observations.promote_running(
                obs_id=obs_id, task_id=task_id, runner_session_id=session.id,
                sanitized=sanitized, element_href_urls=result.element_href_urls,
                cited_target_ref=initial.id, screenshot_path=screenshot_path)
        except BaseException:
            # The observation+transition transaction rolled back (e.g. an abort
            # raced the init window making starting->running illegal). Do not let
            # the already-written screenshot outlive its missing row.
            if screenshot_path is not None:
                self._artifacts.remove(screenshot_path)
            raise

    async def _compensate(
        self,
        session: RunnerSession,
        channel: RunnerChannel,
        *,
        exit_reason: str,
        task_to: TaskState,
        task_reason: str,
    ) -> None:
        """The actual settlement work: prove the owned pod gone and close the
        session + task, OR (if removal cannot be confirmed) leave the session
        open, the task non-terminal, and spawning disabled so reconcile retries.
        Never a live untracked pod paired with a vanished session. Always invoked
        through ``_settle`` so it runs to completion across cancellation."""
        outcome = await self._verify_and_remove(session.pod_name, session.id, session.task_id)
        await channel.close()
        if outcome in _CONFIRMED_GONE:
            self._service.close_session(session.id, exit_reason=exit_reason,
                                        task_to=task_to, task_reason=task_reason)
        else:
            self._available = False
            self._pending_cleanup = True
            self._detail = f"runner {session.id} cleanup {outcome}"
            log("runner_cleanup_unconfirmed", subsystem="runners", level="ERROR",
                msg=f"pod {session.pod_name} cleanup {outcome}; session left open")

    async def _settle(
        self,
        session: RunnerSession,
        channel: RunnerChannel,
        *,
        exit_reason: str,
        task_to: TaskState,
        task_reason: str,
    ) -> None:
        """The single cancellation-safe settlement mechanism for a provision after
        Transaction A. Drives ``_compensate`` in a shielded task — so there is no
        cancellation window during readiness/spawn/mark_ready failure handling,
        channel closure, or ownership verification/removal — and re-raises an
        absorbed cancellation only after the external truth is settled.

        When a shared shutdown deadline is armed (``begin_shutdown``), settlement
        is additionally bounded by the REMAINING budget, never a fresh window: if
        the deadline expires first, the in-flight Podman op is cancelled and
        reaped, the session is left OPEN, and the subsystem is forced
        unavailable/pending-cleanup. Absence is never inferred from expiry. When no
        deadline is armed, settlement runs to completion as before. If compensation
        itself raises, the subsystem is forced unavailable/pending-cleanup with the
        session left open — never merely logged-and-spawnable."""
        comp = asyncio.ensure_future(self._compensate(
            session, channel, exit_reason=exit_reason, task_to=task_to, task_reason=task_reason))
        cancelled = False
        deadline_hit = False
        while not comp.done():
            budget = self._work_budget()
            if budget is not None and budget <= 0:
                deadline_hit = True
                break
            try:
                if budget is None:
                    await asyncio.shield(comp)
                else:
                    await asyncio.wait_for(asyncio.shield(comp), timeout=budget)
            except asyncio.CancelledError:
                cancelled = True
            except TimeoutError:
                continue  # re-check the work budget; the <=0 branch ends the wait
            except Exception:  # noqa: BLE001 - surfaced via comp.exception() below
                break
        if deadline_hit:
            comp.cancel()  # cancels the in-flight Podman op → _default_run reaps it
            tail = self._remaining()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(comp),
                                       timeout=None if tail is None else max(0.0, tail))
            self._force_pending_cleanup(session, "shutdown deadline expired")
        elif not comp.cancelled() and comp.exception() is not None:
            self._force_pending_cleanup(session, "settlement error")
            log("runner_settlement_error", subsystem="runners", level="ERROR",
                msg=f"settlement raised: {comp.exception()}")
        if cancelled:
            raise asyncio.CancelledError

    async def _fail_after_pod(
        self, session: RunnerSession, channel: RunnerChannel, reason: str
    ) -> None:
        task_reason = "runner_lost" if reason in ("heartbeat_lost", "oom") else reason
        await self._settle(session, channel, exit_reason=reason,
                           task_to=TaskState.FAILED, task_reason=task_reason)

    # -- monitor / loss ------------------------------------------------------

    async def _monitor(self, runner_id: str, active: _Active) -> None:
        interval = self._cfg.heartbeat_interval_sec
        while True:
            await asyncio.sleep(interval)
            if active.channel.is_closed() or active.channel.has_fatal():
                await self._handle_runner_loss(runner_id, active)
                return
            since = active.channel.seconds_since_activity()
            if since is not None and since > 3 * interval:
                await self._handle_runner_loss(runner_id, active)
                return

    async def _handle_runner_loss(self, runner_id: str, active: _Active) -> None:
        reason = "heartbeat_lost"
        with contextlib.suppress(PodmanError):
            exit_info = await self._podman.container_exit(f"{active.pod_name}-executor")
            if exit_info is not None and exit_info[1]:
                reason = "oom"
        outcome = await self._verify_and_remove(active.pod_name, runner_id, active.task_id)
        peak = active.channel.peak_mem_mb
        await active.channel.close()
        self._active.pop(runner_id, None)
        if outcome in _CONFIRMED_GONE:
            self._service.close_session(runner_id, exit_reason=reason, task_to=TaskState.FAILED,
                                        task_reason="runner_lost", peak_mem_mb=peak)
        else:
            self._available = False
            self._detail = f"runner {runner_id} cleanup {outcome}"

    # -- abort / stop --------------------------------------------------------

    async def abort(self, task_id: str) -> None:
        session = self._service.active_for_task(task_id)
        if session is None:
            return
        active = self._active.pop(session.id, None)
        await self._cancel_monitor(active)
        peak = active.channel.peak_mem_mb if active else None
        outcome = await self._stop_runner(session, active)
        if outcome in _CONFIRMED_GONE:
            self._service.close_session(
                session.id, exit_reason="operator_abort", task_to=TaskState.ABORTED,
                task_reason="operator_abort", peak_mem_mb=peak)
            return
        self._available = False
        self._detail = f"abort of {session.id} cleanup {outcome}"
        raise RunnerUnavailable(f"could not confirm removal of pod {session.pod_name}")

    async def release(self, task_id: str) -> None:
        """Release the runner of a task the planner has already driven to a terminal
        state (completed / failed / gave-up): stop the pod and close the session with
        ``task_finished`` WITHOUT changing task state (the planner already set it).
        Idempotent / no-op when the task has no open runner session. Mirrors ``abort``
        but never transitions the task, so a finished task does not strand an idle
        runner holding a ``max_concurrent`` slot."""
        session = self._service.active_for_task(task_id)
        if session is None:
            return
        active = self._active.pop(session.id, None)
        await self._cancel_monitor(active)
        peak = active.channel.peak_mem_mb if active else None
        outcome = await self._stop_runner(session, active)
        if outcome in _CONFIRMED_GONE:
            self._service.close_session(
                session.id, exit_reason="task_finished", task_to=None, peak_mem_mb=peak)
            return
        self._available = False
        self._detail = f"release of {session.id} cleanup {outcome}"
        raise RunnerUnavailable(f"could not confirm removal of pod {session.pod_name}")

    async def stop_all(self, exit_reason: str) -> bool:
        """Stop every OPEN runner session (DB-authoritative). Returns True iff all
        owned pods were confirmed absent and all sessions closed.

        Globally bounded, in four phases:

        A. send ``shutdown`` to every active runner concurrently;
        B. wait ONE grace window for them all — ``min(runner_grace_sec, remaining
           shared budget)`` when a shutdown deadline is armed;
        C. ownership-verify/remove/confirm all remaining pods CONCURRENTLY under
           whatever budget remains (the shared shutdown deadline when armed by
           ``begin_shutdown``, else the standalone ``_FORCED_CLEANUP_DEADLINE_SEC``);
        D. once external outcomes are known, apply the authoritative SQLite
           session/task closures serially (single writer).

        A pod whose removal is not confirmed — including any still outstanding when
        the budget expires (its Podman command is cancelled and reaped, never read
        as absence) — leaves its session OPEN, its task non-terminal, the subsystem
        unavailable/pending-cleanup, and ``all_clean`` False."""
        sessions = self._service.open_sessions()
        actives = {s.id: self._active.pop(s.id, None) for s in sessions}
        live = [a for a in actives.values() if a is not None]
        all_clean = True

        # Cancelling monitors can involve an in-flight Podman call; bound it by the
        # external-work budget (a cancelled monitor's Podman op is reaped). If the
        # budget is spent here, shutdown is not clean (§2) — and the drained budget
        # then leaves removal unconfirmed, so sessions stay open for reconciliation.
        if not await self._bounded(
                asyncio.gather(*(self._cancel_monitor(a) for a in live)), self._work_budget()):
            all_clean = False

        # PHASE A + B: send the configured grace to runners, but the SEND and the
        # WAIT both draw only on the shared work budget (never a fresh window). A
        # cut/failed graceful send does not by itself block forced cleanup — if
        # budget remains, Phase C still runs; if not, Phase C reports unconfirmed.
        grace = self._shutdown.runner_grace_sec
        await self._bounded(
            asyncio.gather(*(a.channel.send_shutdown(grace) for a in live)), self._work_budget())
        wb = self._work_budget()
        grace_wait = float(grace) if wb is None else max(0.0, min(float(grace), wb))
        await asyncio.gather(*(a.channel.wait_closed(grace_wait) for a in live))

        # PHASE C: concurrent forced removal under the remaining work budget
        # (or the standalone fixed deadline for non-lifecycle callers).
        wb = self._work_budget()
        cleanup_deadline = _FORCED_CLEANUP_DEADLINE_SEC if wb is None else wb
        outcomes = await self._force_remove_all(sessions, cleanup_deadline)

        # PHASE D (local teardown): close ALL runner channels CONCURRENTLY, sharing
        # ONE absolute-remaining window — never a per-runner wait that compounds
        # into deadline + N×tail. Local UDS teardown is best-effort and cannot
        # change pod-absence truth; if any required close does not finish inside
        # the shared deadline, the shutdown is reported not-clean (conservative).
        if live and not await self._bounded(
                asyncio.gather(*(a.channel.close() for a in live), return_exceptions=True),
                self._remaining()):
            all_clean = False

        # PHASE D (authoritative): serial DB closures. Confirmed-gone is what
        # permits closure; an unconfirmed pod leaves its session open/non-terminal.
        for session in sessions:
            active = actives[session.id]
            peak = active.channel.peak_mem_mb if active else None
            outcome = outcomes.get(session.id, "unconfirmed")
            if outcome in _CONFIRMED_GONE:
                self._service.close_session(
                    session.id, exit_reason=exit_reason, task_to=TaskState.ABORTED,
                    task_reason=exit_reason, peak_mem_mb=peak)
            else:
                all_clean = False
                self._available = False
                self._pending_cleanup = True
                self._detail = f"runner {session.id} cleanup {outcome}"
        return all_clean

    async def _force_remove_all(
        self, sessions: list[RunnerSession], deadline_sec: float
    ) -> dict[str, str]:
        """Concurrently ownership-verify/remove/confirm every session's pod, bounded
        by ``deadline_sec`` (the caller's remaining work budget). Returns
        ``runner_id -> outcome``; any pod not settled within the budget has its
        outstanding Podman command cancelled and reaped and is recorded
        ``unconfirmed`` (a timeout is NEVER confirmed absence).

        Uses ``asyncio.wait`` (NOT ``wait_for(gather(...))``): ``wait`` returns at
        the timeout with its done/pending split WITHOUT awaiting any child's
        cancellation, so a coroutine that suppresses ``CancelledError`` cannot
        stretch the absolute shared deadline. Pending tasks are cancelled as a
        GROUP and given only the actual absolute remaining reserve; once that is
        gone they are abandoned (their late result/exception is consumed by a done
        callback so no warning is raised)."""
        if not sessions:
            return {}
        # Zero/negative budget: do not begin any new external cleanup.
        if deadline_sec <= 0:
            return {s.id: "unconfirmed" for s in sessions}

        def _consume(task: asyncio.Task[Any]) -> None:
            if not task.cancelled():  # retrieve so an abandoned task never warns
                with contextlib.suppress(Exception):
                    task.exception()

        tasks: dict[asyncio.Task[str], RunnerSession] = {}
        for session in sessions:
            task = asyncio.ensure_future(self._verify_and_remove(
                session.pod_name, session.id, session.task_id))
            task.add_done_callback(_consume)
            tasks[task] = session

        _done, pending = await asyncio.wait(set(tasks), timeout=max(0.0, deadline_sec))
        if pending:
            for task in pending:
                task.cancel()  # Podman op → _default_run kills+reaps the child
            # Reap the whole group within only the actual absolute remaining
            # reserve. asyncio.wait returns at its timeout and never manufactures
            # time; at zero remaining we abandon them rather than wait further.
            tail = self._remaining()
            if tail is None:
                await asyncio.wait(pending)  # non-shutdown caller: reap fully
            elif tail > 0:
                await asyncio.wait(pending, timeout=tail)
            log("runner_forced_cleanup_deadline", subsystem="runners", level="ERROR",
                msg=f"forced cleanup exceeded {deadline_sec:.1f}s budget; "
                    "unsettled runners left open")

        outcomes: dict[str, str] = {}
        for task, session in tasks.items():
            if task.done() and not task.cancelled() and task.exception() is None:
                outcomes[session.id] = task.result()
            else:
                outcomes[session.id] = "unconfirmed"  # timeout is NEVER confirmed absence
        return outcomes

    async def reconcile(self) -> None:
        """Startup/recovery reconciliation. Raises RunnerUnavailable if any open
        session or stale orphan could not be safely reconciled."""
        try:
            managed = await self._podman.list_managed_pods()
        except PodmanError as exc:
            self._available = False
            self._detail = f"cannot list pods: {exc}"
            raise RunnerUnavailable(str(exc)) from exc

        open_sessions = self._service.open_sessions()
        open_pods = {s.pod_name for s in open_sessions}
        failures = 0

        for session in open_sessions:
            outcome = await self._verify_and_remove(session.pod_name, session.id, session.task_id)
            if outcome in _CONFIRMED_GONE:
                self._service.close_session(
                    session.id, exit_reason="unexpected_shutdown",
                    task_to=TaskState.ABORTED, task_reason="unexpected_shutdown")
            else:
                failures += 1  # leave open, task non-terminal, no false removal audit

        for pod in managed:
            name = str(pod.get("Name") or pod.get("name") or "")
            if not name or name in open_pods:
                continue
            outcome = await self._remove_orphan(name)
            if outcome == "removed":
                self._service.orphan_reconciled(name.removeprefix("tb-"), name, "removed")
            elif outcome in ("unconfirmed", "mismatch"):
                failures += 1

        if failures:
            self._available = False
            self._detail = f"{failures} runner session(s)/pod(s) pending cleanup"
            raise RunnerUnavailable(self._detail)

    # -- helpers -------------------------------------------------------------

    async def _stop_runner(self, session: RunnerSession, active: _Active | None) -> str:
        if active is not None:
            await active.channel.send_shutdown(self._shutdown.runner_grace_sec)
            await active.channel.wait_closed(self._shutdown.runner_grace_sec)
        outcome = await self._verify_and_remove(session.pod_name, session.id, session.task_id)
        if active is not None:
            await active.channel.close()
        return outcome

    @staticmethod
    async def _cancel_monitor(active: _Active | None) -> None:
        if active is not None and active.monitor is not None:
            active.monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await active.monitor

    def _labels(self, runner_id: str, task_id: str) -> dict[str, str]:
        return {"taskbwoy.managed": "true", "taskbwoy.runner_id": runner_id,
                "taskbwoy.task_id": task_id}

    def _sock_path(self, runner_id: str) -> str:
        return os.path.join(self._root, runner_id, "executor.sock")

    def _reload(self, runner_id: str) -> RunnerSession:
        got = self._service.get(runner_id)
        assert got is not None
        return got


async def orphan_cleanup_external(podman: PodmanAdapter) -> int:
    """Remove TaskBwoy-labelled pods via Podman only (no DB writes).

    For ``ExecStopPost`` after the Coordinator has stopped; the next startup
    reconciles the database. A pod is removed only when its own labels fully
    prove TaskBwoy ownership — ``taskbwoy.managed=="true"`` AND a non-empty
    ``taskbwoy.runner_id`` AND a non-empty ``taskbwoy.task_id`` AND
    ``Name == "tb-" + runner_id``. Anything else (a mislabelled, partially
    labelled, or same-named-but-unowned pod) is left untouched, and a removal is
    counted only once absence is actually confirmed.
    """
    pods = await podman.list_managed_pods()
    removed = 0
    for pod in pods:
        name = str(pod.get("Name") or pod.get("name") or "")
        labels = pod.get("Labels")
        if not name or not isinstance(labels, dict):
            continue
        runner_id = str(labels.get("taskbwoy.runner_id") or "")
        task_id = str(labels.get("taskbwoy.task_id") or "")
        if (labels.get("taskbwoy.managed") != "true" or not runner_id or not task_id
                or name != f"tb-{runner_id}"):
            continue
        try:
            await podman.pod_remove(name)
            if not await podman.pod_exists(name):  # confirm absence; never assume
                removed += 1
        except PodmanError:
            continue
    return removed
