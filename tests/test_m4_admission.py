"""M4 fresh egress-admission prerequisite (supervisor-directed fix).

The firewall/network prerequisites are re-verified immediately before a NEW
networked runner is admitted — not just at startup. A network or firewall that
goes away AFTER startup must fail the fresh admission closed (task stays queued,
no session/pod/Chromium), while intake stays available and the same Coordinator
recovers without a restart once the prerequisite returns. The firewall probe is
injected so no real systemd is needed; Podman is faked.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path

from conftest import FakeHostPressure
from test_runners import FakePodman, _db, _make_task, _short_root, _st

from app.artifacts import ArtifactStore
from app.config import RunnerConfig, ShutdownConfig
from app.dispatcher import Dispatcher
from app.runners import RunnerManager, RunnerService


def _mgr(db: object, fake: FakePodman, *, firewall_probe: Callable[[str], bool],
         network: str = "tb-runner-net") -> RunnerManager:
    cfg = RunnerConfig(ready_timeout_sec=5, heartbeat_interval_sec=1, max_concurrent=2,
                       network=network)
    return RunnerManager(db, fake, cfg, ShutdownConfig(runner_grace_sec=1),  # type: ignore[arg-type]
                         _short_root(), FakeHostPressure(),  # type: ignore[arg-type]
                         ArtifactStore(tempfile.mkdtemp(prefix="tbadm")),
                         firewall_probe=firewall_probe)


async def test_firewall_inactive_after_startup_fails_fresh_admission(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fw = {"active": True}
    fake = FakePodman()
    mgr = _mgr(db, fake, firewall_probe=lambda u: fw["active"])
    await mgr.startup()
    assert mgr.available and mgr.spawn_allowed()  # (1) startup active -> spawn permitted

    fw["active"] = False  # firewall goes inactive WITHOUT a Coordinator restart
    disp = Dispatcher(db, mgr)
    claimed = await disp.run_once()

    assert claimed is False                                   # (2) fresh admission fails closed
    assert _st(db, tid) == "queued"                           # (3) task remains queued
    assert RunnerService(db).active_for_task(tid) is None     # (4) no runner_session
    assert fake.pods == {}                                    # (4) no pod / no Chromium
    assert mgr.firewall_ok is False and mgr.spawn_allowed() is False  # (5) health degraded

    # (6) firewall returns active -> SAME Coordinator recovers and dispatches.
    fw["active"] = True
    mgr._last_preflight = 0.0  # type: ignore[attr-defined]  # let ensure_ready re-probe now
    claimed2 = await disp.run_once()
    try:
        assert claimed2 is True and _st(db, tid) != "queued"
        assert mgr.firewall_ok is True
    finally:
        await mgr.stop_all("shutdown")


async def test_firewall_probe_exception_fails_fresh_admission(tmp_path: Path) -> None:  # (7)
    db = _db(tmp_path)
    tid = _make_task(db)

    def boom(unit: str) -> bool:
        raise OSError("systemctl unavailable")

    state: dict[str, Callable[[str], bool]] = {"fn": lambda u: True}
    mgr = _mgr(db, FakePodman(), firewall_probe=lambda u: state["fn"](u))
    await mgr.startup()
    assert mgr.spawn_allowed()
    state["fn"] = boom  # probe starts raising after startup
    assert await Dispatcher(db, mgr).run_once() is False
    assert _st(db, tid) == "queued"
    assert mgr.firewall_ok is False and mgr.spawn_allowed() is False


async def test_network_loss_after_startup_fails_fresh_admission(tmp_path: Path) -> None:  # (8)
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    fake.network_ok = True
    mgr = _mgr(db, fake, firewall_probe=lambda u: True)
    await mgr.startup()
    assert mgr.spawn_allowed()
    fake.network_ok = False  # dedicated runner network disappears after startup
    assert await Dispatcher(db, mgr).run_once() is False
    assert _st(db, tid) == "queued"
    assert RunnerService(db).active_for_task(tid) is None
    assert fake.pods == {}
    assert mgr._network_ok is False and mgr.spawn_allowed() is False  # type: ignore[attr-defined]


async def test_network_none_skips_firewall_prerequisite_on_admission(tmp_path: Path) -> None:  # (9)
    db = _db(tmp_path)
    _make_task(db)

    def must_not_run(unit: str) -> bool:
        raise AssertionError("firewall probe must not run for network=none")

    mgr = _mgr(db, FakePodman(), firewall_probe=must_not_run, network="none")
    await mgr.startup()
    assert mgr.firewall_ok is True
    # The fresh admission check also skips the firewall prerequisite (probe unused).
    assert await mgr.ensure_spawn_prerequisites() is True
