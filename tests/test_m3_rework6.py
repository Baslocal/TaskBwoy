"""M3 Rework 06 regression: the 40s runner-shutdown deadline is truly absolute.

With N runners whose local channel close resists cancellation, Phase-D teardown
must share ONE remaining window — total ≈ one deadline, NOT deadline + N×(a
per-operation 50ms floor). Pod-absence truth is unaffected by local teardown."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

from test_runners import FakePodman, _cfg, _db, _make_task, _manager, _st

import app.runners as runners_mod
from app.runners import RunnerService, _Active


class _StubbornCloseChannel:
    """Local UDS close that resists cancellation briefly (simulating a socket
    teardown that will not return promptly). Instant send/wait."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.1)  # resist the cancel briefly, then give up
            return


async def test_many_stubborn_closes_share_one_window(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.2)
    db = _db(tmp_path)
    fake = FakePodman()  # pod removal itself is instant → absence established fast
    mgr = _manager(db, fake, _cfg(max_concurrent=20))
    mgr._available = True  # type: ignore[attr-defined]
    svc = RunnerService(db)

    tids: list[str] = []
    for i in range(12):  # >= 10 active runner sessions
        tid = _make_task(db, f"r{i}")
        session = svc.provision_intent(tid)
        fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                       "taskbwoy.runner_id": session.id,
                                       "taskbwoy.task_id": tid}
        mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
            channel=_StubbornCloseChannel(), task_id=tid, pod_name=session.pod_name,
            monitor=None)
        tids.append(tid)

    mgr.begin_shutdown()
    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    # One shared window (~0.2s), NOT 0.2 + 12×0.05 (= 0.8s) of per-runner floors.
    assert elapsed < 0.5, f"stop_all took {elapsed:.2f}s (per-runner tail floors crept back in)"
    # Local teardown was incomplete → not a clean runner shutdown...
    assert clean is False
    # ...but external truth stands: every pod was confirmed gone, so every session
    # is durably closed and its task aborted (local close never changes absence).
    assert fake.pods == {}
    for tid in tids:
        assert RunnerService(db).active_for_task(tid) is None
        assert _st(db, tid) == "aborted"

    await asyncio.sleep(0.25)  # let the resisting closes drain before loop teardown
