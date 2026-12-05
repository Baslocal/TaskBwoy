"""M3 Rework 07 regression: the forced-cleanup wait must not block past the
absolute deadline when a Podman cleanup coroutine SUPPRESSES cancellation.

The hard-deadline path uses asyncio.wait (not wait_for(gather(...))), which
returns at its timeout with a done/pending split and never awaits a child's
cancellation to complete."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from test_runners import FakePodman, _cfg, _db, _make_task, _manager, _st

import app.runners as runners_mod
from app.runners import RunnerService, _Active


class _FastChannel:
    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        return None


class _SuppressCancelRemovePodman(FakePodman):
    """pod_remove blocks and, when cancelled, SWALLOWS CancelledError and keeps
    running ~1s before returning — and never actually removes the pod."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        self.entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)  # resist/suppress the cancel for ~1s
            return  # swallow; pod is NOT removed


async def test_cleanup_does_not_block_on_cancellation_suppression(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.2)
    db = _db(tmp_path)
    fake = _SuppressCancelRemovePodman()
    mgr = _manager(db, fake, _cfg(max_concurrent=2))
    mgr._available = True  # type: ignore[attr-defined]
    svc = RunnerService(db)
    tid = _make_task(db, "a")
    session = svc.provision_intent(tid)
    fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                   "taskbwoy.runner_id": session.id,
                                   "taskbwoy.task_id": tid}
    mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
        channel=_FastChannel(), task_id=tid, pod_name=session.pod_name, monitor=None)

    mgr.begin_shutdown()
    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    # Returns within ~one shared deadline, NOT ~1.2s waiting for the suppressed cancel.
    assert elapsed < 0.6, f"stop_all took {elapsed:.2f}s (blocked on cancellation suppression)"
    assert clean is False
    # Removal was never confirmed → session open, task non-terminal, pod not absent.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"
    assert session.pod_name in fake.pods

    # Let the artificial stubborn coroutine drain (NOT part of the measured window).
    await asyncio.sleep(1.1)


# -- Rework 01–06 shutdown-bound regressions are preserved and still run ------


def test_prior_shutdown_regressions_present() -> None:
    import test_m3_rework4 as r4  # noqa: PLC0415
    import test_m3_rework5 as r5  # noqa: PLC0415
    import test_m3_rework6 as r6  # noqa: PLC0415

    assert hasattr(r4, "test_shared_deadline_covers_provision_and_runners")
    assert hasattr(r5, "test_slow_shutdown_send_bounded")
    assert hasattr(r5, "test_slow_monitor_cancel_bounded")
    assert hasattr(r5, "test_reap_reserve_within_budget")
    assert hasattr(r6, "test_many_stubborn_closes_share_one_window")
