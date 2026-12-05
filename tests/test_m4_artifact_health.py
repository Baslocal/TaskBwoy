"""M4 artifact-storage health (directive §5).

A failed artifact preflight (root unwritable, temp cleanup failure) or an
unenforceable global cap must degrade spawnability and show on runner health —
never report healthy/spawnable silently. Intake continues, already-running work
is not killed, and storage recovers without a Coordinator restart.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import FakeHostPressure
from test_runners import FakePodman, _cfg, _db, _make_task, _short_root

from app.artifacts import ArtifactStore, PruneResult
from app.config import ShutdownConfig
from app.runners import RunnerManager


class _FlakyRootArtifacts(ArtifactStore):
    """ensure_root fails until ``heal()`` — models a transiently unwritable root."""

    def __init__(self, root: str) -> None:
        super().__init__(root)
        self._broken = True

    def heal(self) -> None:
        self._broken = False

    def ensure_root(self) -> None:
        if self._broken:
            raise OSError("artifact root unavailable")
        super().ensure_root()


class _PruneFailArtifacts(ArtifactStore):
    def prune(self) -> PruneResult:
        return PruneResult(removed=0, freed_bytes=0, error="cap unenforceable")


class _CleanupFailArtifacts(ArtifactStore):
    def cleanup_temp(self) -> int:
        raise OSError("cannot enumerate temp files")


def _mgr(db: object, fake: FakePodman, artifacts: ArtifactStore) -> RunnerManager:
    # Mandatory boot-firewall prerequisite: inject a passing probe (the artifact
    # health these tests exercise is independent of the firewall gate).
    return RunnerManager(db, fake, _cfg(),  # type: ignore[arg-type]
                         ShutdownConfig(runner_grace_sec=1), _short_root(),
                         FakeHostPressure(), artifacts,  # type: ignore[arg-type]
                         firewall_probe=lambda unit: True)


async def test_artifact_root_failure_degrades_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mgr = _mgr(db, FakePodman(), _FlakyRootArtifacts(str(tmp_path / "art")))
    await mgr.startup()
    assert mgr.available is False
    assert mgr.spawn_allowed() is False
    assert mgr.artifacts_ok is False
    assert mgr.detail is not None and "artifact" in mgr.detail.lower()


async def test_prune_failure_degrades_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mgr = _mgr(db, FakePodman(), _PruneFailArtifacts(str(tmp_path / "art")))
    await mgr.startup()
    assert mgr.artifacts_ok is False and mgr.available is False
    assert mgr.detail is not None and "cap" in mgr.detail.lower()


async def test_temp_cleanup_failure_degrades_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mgr = _mgr(db, FakePodman(), _CleanupFailArtifacts(str(tmp_path / "art")))
    await mgr.startup()
    assert mgr.artifacts_ok is False and mgr.available is False


async def test_artifact_storage_recovers_without_restart(tmp_path: Path) -> None:
    db = _db(tmp_path)
    art = _FlakyRootArtifacts(str(tmp_path / "art"))
    mgr = _mgr(db, FakePodman(), art)
    await mgr.startup()
    assert mgr.available is False and mgr.artifacts_ok is False
    art.heal()  # storage becomes healthy again
    mgr._last_preflight = 0.0  # type: ignore[attr-defined]  # bypass retry backoff
    await mgr.ensure_ready()
    assert mgr.artifacts_ok is True
    assert mgr.available is True and mgr.spawn_allowed() is True


async def test_write_hardcap_degrades_but_running_work_survives(tmp_path: Path) -> None:
    """A live-write hard-cap failure stores a truthful screenshot-less observation,
    degrades future spawns, and does NOT kill the already-running runner."""
    db = _db(tmp_path)
    tid = _make_task(db)
    art = ArtifactStore(str(tmp_path / "art"), max_total_bytes=10)  # screenshot > cap
    art.ensure_root()
    mgr = _mgr(db, FakePodman(), art)
    # drive provision directly (preflight bypassed, like _ready_manager)
    mgr._available = True  # type: ignore[attr-defined]
    mgr._runtime_ok = True  # type: ignore[attr-defined]
    mgr._network_ok = True  # type: ignore[attr-defined]
    mgr._artifacts_ok = True  # type: ignore[attr-defined]
    await mgr.provision(tid)
    try:
        assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "running"
        obs = db.query_one("SELECT screenshot_path FROM observations WHERE task_id=?", (tid,))
        assert obs is not None and obs["screenshot_path"] is None  # truthful: no screenshot
        assert mgr.artifacts_ok is False          # storage degraded
        assert mgr.spawn_allowed() is False        # new spawns paused
        assert mgr.active_count == 1               # running runner untouched
    finally:
        await mgr.stop_all("shutdown")


# -- §2: a real screenshot-write OSError degrades truthfully ------------------

def _ready(mgr: RunnerManager) -> RunnerManager:
    mgr._available = True  # type: ignore[attr-defined]
    mgr._runtime_ok = True  # type: ignore[attr-defined]
    mgr._network_ok = True  # type: ignore[attr-defined]
    mgr._firewall_ok = True  # type: ignore[attr-defined]
    mgr._artifacts_ok = True  # type: ignore[attr-defined]
    return mgr


async def test_screenshot_write_oserror_degrades_and_recovers(tmp_path: Path) -> None:
    """A real OSError from the actual screenshot write (root made unwritable) must
    store the observation without a screenshot, keep the task truthful, degrade
    artifact storage (artifacts_ok/spawn_allowed false), and recover without
    restart. Not simulated by overriding write_screenshot — the REAL write fails."""
    if os.geteuid() == 0:
        pytest.skip("permission-based failure injection requires a non-root euid")
    db = _db(tmp_path)
    tid = _make_task(db)
    art = ArtifactStore(str(tmp_path / "art"))
    art.ensure_root()
    mgr = _ready(_mgr(db, FakePodman(), art))
    os.chmod(art.root, 0o500)  # read-only root: real write_screenshot raises OSError
    try:
        await mgr.provision(tid)
        assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "running"
        row = db.query_one("SELECT screenshot_path FROM observations WHERE task_id=?", (tid,))
        assert row is not None and row["screenshot_path"] is None  # truthful: no screenshot
        assert mgr.artifacts_ok is False and mgr.spawn_allowed() is False
        assert mgr.active_count == 1  # running runner untouched
    finally:
        os.chmod(art.root, 0o700)
        await mgr.stop_all("shutdown")
    mgr._last_preflight = 0.0  # type: ignore[attr-defined]
    await mgr.ensure_ready()
    assert mgr.artifacts_ok is True and mgr.available is True


async def test_screenshot_write_valueerror_propagates_not_degraded(tmp_path: Path) -> None:
    """An invalid Coordinator-minted artifact path (ValueError) is an invariant
    breach, NOT a routine storage outage: it must NOT be swallowed as artifact
    degradation. It propagates (task fails) and artifact health stays truthful."""
    db = _db(tmp_path)
    tid = _make_task(db)

    class _BadIdArtifacts(ArtifactStore):
        def write_screenshot(self, task_id: str, obs_id: str, data: bytes) -> str:
            raise ValueError("invalid internal ULID artifact path")

    art = _BadIdArtifacts(str(tmp_path / "art"))
    art.ensure_root()
    mgr = _ready(_mgr(db, FakePodman(), art))
    await mgr.provision(tid)
    # the ValueError propagated (spawn failed); it was NOT folded into a storage
    # degradation, so artifacts_ok is unchanged.
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "failed"
    assert mgr.artifacts_ok is True


# -- §3: a real stale-temp cleanup failure degrades preflight -----------------

async def test_real_temp_cleanup_failure_degrades_and_recovers(tmp_path: Path) -> None:
    """A genuine unlink failure during temp cleanup (read-only directory) must
    propagate to artifact preflight and degrade spawnability — using the REAL
    ArtifactStore.cleanup_temp, not a subclass that overrides it to raise."""
    if os.geteuid() == 0:
        pytest.skip("permission-based failure injection requires a non-root euid")
    db = _db(tmp_path)
    art = ArtifactStore(str(tmp_path / "art"))
    art.ensure_root()
    sub = art.root / ("0" * 26)  # a task-dir-shaped subdirectory
    sub.mkdir()
    (sub / "stale.png.tmp").write_bytes(b"partial")
    os.chmod(sub, 0o500)  # read-only dir: non-root unlink of the stale temp fails
    mgr = _mgr(db, FakePodman(), art)
    try:
        await mgr.startup()
        assert mgr.artifacts_ok is False and mgr.available is False
        assert mgr.detail is not None and "artifact" in mgr.detail.lower()
    finally:
        os.chmod(sub, 0o700)
    mgr._last_preflight = 0.0  # type: ignore[attr-defined]
    await mgr.ensure_ready()
    assert mgr.artifacts_ok is True and mgr.available is True
