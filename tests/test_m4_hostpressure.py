"""M4 host-pressure admission: thresholds, fail-closed, spawn refusal, recovery."""

from __future__ import annotations

from pathlib import Path

from conftest import FakeHostPressure
from test_runners import FakePodman, _db, _make_task, _ready_manager

from app.config import HostPressureConfig
from app.hostpressure import HostPressureMonitor, PressureReading, _CpuSnapshot


def _monitor(reading: PressureReading | None, *, error: bool = False,
             cfg: HostPressureConfig | None = None) -> HostPressureMonitor:
    snap = _CpuSnapshot(total=1, idle_all=1, iowait=0)

    def read_fn(_prev: _CpuSnapshot | None) -> tuple[PressureReading | None, _CpuSnapshot]:
        if error:
            raise OSError("proc read failed")
        return reading, snap

    m = HostPressureMonitor(cfg or HostPressureConfig(), read_fn=read_fn)
    m._sample()  # one synchronous sample (no background loop)
    return m


def test_healthy_not_exceeded() -> None:
    m = _monitor(PressureReading(cpu_percent=10, mem_percent=20, io_wait_percent=1))
    assert m.exceeded() is False
    assert m.reason() is None
    assert m.status()["exceeded"] is False


def test_cpu_threshold() -> None:
    m = _monitor(PressureReading(cpu_percent=95, mem_percent=10, io_wait_percent=1))
    assert m.exceeded() is True
    assert "cpu" in (m.reason() or "")


def test_mem_threshold() -> None:
    m = _monitor(PressureReading(cpu_percent=10, mem_percent=99, io_wait_percent=1))
    assert m.exceeded() is True
    assert "mem" in (m.reason() or "")


def test_io_wait_threshold() -> None:
    m = _monitor(PressureReading(cpu_percent=10, mem_percent=10, io_wait_percent=55))
    assert m.exceeded() is True
    assert "io_wait" in (m.reason() or "")


def test_sampler_failure_is_fail_closed() -> None:
    m = _monitor(None, error=True)
    assert m.exceeded() is True  # unknown state → refuse spawns


def test_no_sample_yet_fail_closed() -> None:
    m = HostPressureMonitor(HostPressureConfig())  # never sampled
    assert m.exceeded() is True


def test_config_defaults() -> None:
    c = HostPressureConfig()
    assert (c.cpu_percent_max, c.mem_percent_max, c.io_wait_pct_max, c.check_interval_s) \
        == (80, 85, 20, 10)


# -- integration with RunnerManager -----------------------------------------


async def test_spawn_refused_under_pressure_but_available(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    hp = FakeHostPressure(exceeded=True, reason="cpu 95% > 80%")
    mgr = _ready_manager(db, fake, host_pressure=hp)
    # pressure does not change availability, only spawnability
    assert mgr.available is True
    assert mgr.spawn_allowed() is False
    status = mgr.host_pressure_status()
    assert status["exceeded"] is True


async def test_pressure_clears_restores_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    hp = FakeHostPressure(exceeded=True)
    mgr = _ready_manager(db, FakePodman(), host_pressure=hp)
    assert mgr.spawn_allowed() is False
    hp.set(False)
    assert mgr.spawn_allowed() is True  # dispatcher resumes automatically, no restart


async def test_running_runner_not_killed_by_pressure(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    hp = FakeHostPressure(exceeded=False)
    fake = FakePodman()
    mgr = _ready_manager(db, fake, host_pressure=hp)
    await mgr.provision(tid)
    try:
        assert mgr.active_count == 1
        hp.set(True, "mem 99% > 85%")  # pressure rises AFTER the runner is up
        assert mgr.spawn_allowed() is False  # no NEW spawns
        assert mgr.active_count == 1        # existing runner untouched
        assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "running"
    finally:
        await mgr.stop_all("shutdown")
