"""Host-pressure admission sampling (M4).

Samples CPU, memory, and IO-wait from ``/proc`` on a fixed interval. When any
configured threshold is exceeded, new runner spawns are refused — the dispatcher
reads :meth:`HostPressureMonitor.exceeded`. Running runners are never affected.

Pressure is **telemetry**: it appears on ``/v1/health`` and in logs, never in the
audit chain and never as an authoritative DB event. Sampling is fail-closed: if
the host state cannot be determined (a ``/proc`` read fails, or no CPU delta has
been measured yet), spawns are refused while intake stays available. This is a
concrete sampler, not a metrics framework; there are no tunable knobs beyond the
four documented thresholds.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass

from .config import HostPressureConfig
from .logging import log

_CPU_STAT = "/proc/stat"
_MEMINFO = "/proc/meminfo"


@dataclass(frozen=True)
class PressureReading:
    cpu_percent: float
    mem_percent: float
    io_wait_percent: float


@dataclass(frozen=True)
class _CpuSnapshot:
    total: int
    idle_all: int  # idle + iowait
    iowait: int


def _read_cpu_snapshot() -> _CpuSnapshot:
    with open(_CPU_STAT, encoding="ascii") as fh:
        first = fh.readline()
    parts = first.split()
    if not parts or parts[0] != "cpu":
        raise OSError("unexpected /proc/stat format")
    nums = [int(x) for x in parts[1:]]
    # user nice system idle iowait irq softirq steal [guest guest_nice]
    while len(nums) < 5:
        nums.append(0)
    idle, iowait = nums[3], nums[4]
    return _CpuSnapshot(total=sum(nums), idle_all=idle + iowait, iowait=iowait)


def _read_mem_percent() -> float:
    total = available = None
    with open(_MEMINFO, encoding="ascii") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                available = int(line.split()[1])
            if total is not None and available is not None:
                break
    if not total or available is None:
        raise OSError("could not read MemTotal/MemAvailable")
    return 100.0 * (1.0 - available / total)


# A reader produces the next reading given the previous CPU snapshot, returning
# (reading_or_None, new_snapshot). None means "no delta yet" (first call).
ReadFn = Callable[["_CpuSnapshot | None"], "tuple[PressureReading | None, _CpuSnapshot]"]


def _proc_read(prev: _CpuSnapshot | None) -> tuple[PressureReading | None, _CpuSnapshot]:
    cur = _read_cpu_snapshot()
    mem = _read_mem_percent()
    if prev is None:
        return None, cur
    dt_total = cur.total - prev.total
    if dt_total <= 0:
        return None, cur
    dt_idle = cur.idle_all - prev.idle_all
    dt_iowait = cur.iowait - prev.iowait
    cpu_pct = max(0.0, min(100.0, 100.0 * (1.0 - dt_idle / dt_total)))
    io_pct = max(0.0, min(100.0, 100.0 * dt_iowait / dt_total))
    return PressureReading(cpu_percent=cpu_pct, mem_percent=mem, io_wait_percent=io_pct), cur


class HostPressureMonitor:
    def __init__(self, config: HostPressureConfig, read_fn: ReadFn = _proc_read) -> None:
        self._cfg = config
        self._read = read_fn
        self._prev: _CpuSnapshot | None = None
        self._reading: PressureReading | None = None
        self._error: str | None = "no sample yet"
        self._task: asyncio.Task[None] | None = None

    def _evaluate(self) -> str | None:
        """Return a short reason string if a threshold is exceeded or the state is
        unknown (fail-closed), else None (healthy)."""
        if self._error is not None:
            return f"host pressure unknown: {self._error}"
        r = self._reading
        if r is None:
            return "host pressure unknown: no sample yet"
        if r.cpu_percent > self._cfg.cpu_percent_max:
            return f"cpu {r.cpu_percent:.0f}% > {self._cfg.cpu_percent_max}%"
        if r.mem_percent > self._cfg.mem_percent_max:
            return f"mem {r.mem_percent:.0f}% > {self._cfg.mem_percent_max}%"
        if r.io_wait_percent > self._cfg.io_wait_pct_max:
            return f"io_wait {r.io_wait_percent:.0f}% > {self._cfg.io_wait_pct_max}%"
        return None

    def exceeded(self) -> bool:
        """True if spawns must be refused (a threshold is exceeded OR the host
        state is unknown). Fail-closed by construction."""
        return self._evaluate() is not None

    def reason(self) -> str | None:
        return self._evaluate()

    def status(self) -> dict[str, object]:
        r = self._reading
        return {
            "exceeded": self.exceeded(),
            "reason": self._evaluate(),
            "cpu_percent": round(r.cpu_percent, 1) if r else None,
            "mem_percent": round(r.mem_percent, 1) if r else None,
            "io_wait_percent": round(r.io_wait_percent, 1) if r else None,
        }

    def _sample(self) -> None:
        try:
            reading, snapshot = self._read(self._prev)
        except Exception as exc:  # noqa: BLE001 - any read/parse failure → fail-closed, never kill the loop
            self._error = str(exc)
            return
        self._prev = snapshot
        if reading is not None:
            self._reading = reading
            self._error = None

    async def start(self) -> None:
        """Seed a first reading (two quick CPU snapshots) so admission has data
        immediately, then sample on the configured interval in the background."""
        self._sample()  # baseline snapshot (no delta yet)
        await asyncio.sleep(0.25)
        self._sample()  # first real delta
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._cfg.check_interval_s)
            before = self.exceeded()
            self._sample()
            after = self.exceeded()
            if after != before:
                log("host_pressure_changed", subsystem="runners",
                    level="WARNING" if after else "INFO",
                    msg=self._evaluate() or "host pressure cleared")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
