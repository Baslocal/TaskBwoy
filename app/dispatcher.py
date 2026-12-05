"""Internal execution dispatch: move eligible ``queued`` tasks to ``starting``
by provisioning a runner. This is not user-facing scheduling (no cron, priority
queues, DAGs, or retry scheduler) — just the minimal loop M3 needs.

Provisioning is serial (one task fully provisioned before the next is claimed),
which bounds concurrency against ``max_concurrent`` without extra machinery.
Runner-infrastructure unavailability pauses dispatch; it never rejects intake
and never fails an untouched queued task.
"""

from __future__ import annotations

import asyncio
import contextlib

from . import lockdown
from .db import Database
from .logging import log
from .runners import RunnerManager

_POLL_SEC = 1.0


class Dispatcher:
    def __init__(self, db: Database, manager: RunnerManager, poll_sec: float = _POLL_SEC) -> None:
        self._db = db
        self._manager = manager
        self._poll = poll_sec
        self._stop = asyncio.Event()
        self._current: asyncio.Task[bool] | None = None

    async def run_once(self) -> bool:
        """Provision at most one eligible queued task. Returns True if it did."""
        # M9 lockdown: while engaged, admit nothing. Queued tasks stay queued (no
        # runner session is created), so unlock simply resumes dispatch. Checked
        # first, before any Podman work, so a lockdown immediately halts admission.
        if await asyncio.to_thread(lockdown.is_locked, self._db):
            return False
        # Bounded preflight/reconcile retry so a transient Podman outage recovers
        # without a restart. No-op when already available.
        await self._manager.ensure_ready()
        if not self._manager.spawn_allowed():
            return False
        row = self._db.query_one(
            "SELECT id FROM tasks WHERE state = 'queued' ORDER BY created_at, id LIMIT 1"
        )
        if row is None:
            return False
        # Fresh egress-prerequisite re-check immediately before claiming the task:
        # cached startup availability must not admit a networked runner onto a
        # network whose egress firewall (or the network itself) has since gone
        # away. On failure the task stays queued and health degrades fail-closed.
        if not await self._manager.ensure_spawn_prerequisites():
            return False
        # Re-check lockdown immediately before provisioning: it may have engaged
        # during the awaits above. There is no await between this check and
        # provision_intent's synchronous session-open transaction, so a lockdown
        # that set the flag and then ran stop_all cannot leave this session open.
        if await asyncio.to_thread(lockdown.is_locked, self._db):
            return False
        try:
            await self._manager.provision(row["id"])
        except Exception as exc:  # noqa: BLE001 - loop must survive a single bad provision
            log("dispatch_provision_error", subsystem="runners", level="ERROR",
                msg=f"provision failed for {row['id']}: {exc}", err_type=type(exc).__name__)
        return True

    async def loop(self) -> None:
        while not self._stop.is_set():
            self._current = asyncio.create_task(self.run_once())
            try:
                await self._current
            except asyncio.CancelledError:
                # stop() interrupted an in-flight provision; provision has already
                # run its bounded, shielded compensation before re-raising. End the
                # loop promptly instead of waiting out ready_timeout.
                break
            except Exception:  # noqa: BLE001 - run_once logs; the loop must survive
                pass
            finally:
                self._current = None
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll)

    def stop(self) -> None:
        """Signal the loop to end and cancel any in-flight provision so shutdown
        is bounded by the provision's compensation, not by ready_timeout."""
        self._stop.set()
        if self._current is not None and not self._current.done():
            self._current.cancel()
