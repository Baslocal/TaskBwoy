"""M4 boot-firewall prerequisite (directive §4).

When a browser network is configured, the Coordinator must not spawn a networked
runner unless the host boot egress-firewall unit is active — an ordinary
unprivileged check, folded into runner spawnability like the dedicated-network
check. If it is not active, runner spawning is degraded (shown on health) while
intake stays available, and it recovers without a restart. The probe is injected
here so no real systemd/nftables is needed.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from conftest import FakeHostPressure
from pydantic import ValidationError
from test_runners import FakePodman, _db, _short_root

from app.artifacts import ArtifactStore
from app.config import RunnerConfig, ShutdownConfig
from app.runners import RunnerManager


def _mgr(db: object, fake: FakePodman, *, network: str = "tb-runner-net",
         unit: str = "nftables.service", probe=None) -> RunnerManager:  # type: ignore[no-untyped-def]
    cfg = RunnerConfig(ready_timeout_sec=5, heartbeat_interval_sec=1, max_concurrent=2,
                       network=network, egress_firewall_unit=unit)
    return RunnerManager(db, fake, cfg, ShutdownConfig(runner_grace_sec=1),  # type: ignore[arg-type]
                         _short_root(), FakeHostPressure(),  # type: ignore[arg-type]
                         ArtifactStore(tempfile.mkdtemp(prefix="tbfw")), firewall_probe=probe)


async def test_firewall_inactive_degrades_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mgr = _mgr(db, FakePodman(), probe=lambda u: False)  # boot firewall unit not active
    await mgr.startup()
    assert mgr.firewall_ok is False
    assert mgr.available is False and mgr.spawn_allowed() is False
    assert mgr.detail is not None and "firewall" in mgr.detail.lower()


async def test_firewall_active_allows_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    seen: list[str] = []

    def probe(unit: str) -> bool:
        seen.append(unit)
        return True

    mgr = _mgr(db, FakePodman(), probe=probe)
    await mgr.startup()
    assert mgr.firewall_ok is True and mgr.available is True and mgr.spawn_allowed() is True
    assert seen == ["nftables.service"]  # the configured unit was the one probed


async def test_firewall_recovers_without_restart(tmp_path: Path) -> None:
    db = _db(tmp_path)
    state = {"active": False}
    mgr = _mgr(db, FakePodman(), probe=lambda u: state["active"])
    await mgr.startup()
    assert mgr.available is False and mgr.firewall_ok is False
    state["active"] = True  # the boot firewall unit becomes active
    mgr._last_preflight = 0.0  # type: ignore[attr-defined]  # bypass retry backoff
    await mgr.ensure_ready()
    assert mgr.firewall_ok is True and mgr.available is True and mgr.spawn_allowed() is True


async def test_firewall_probe_failure_is_fail_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)

    def boom(unit: str) -> bool:
        raise OSError("systemctl unavailable")

    mgr = _mgr(db, FakePodman(), probe=boom)
    await mgr.startup()
    assert mgr.firewall_ok is False and mgr.spawn_allowed() is False  # fail-closed


async def test_firewall_check_skipped_for_network_none(tmp_path: Path) -> None:
    db = _db(tmp_path)

    def must_not_run(unit: str) -> bool:
        raise AssertionError("firewall probe must not run when network=none")

    mgr = _mgr(db, FakePodman(), network="none", probe=must_not_run)
    await mgr.startup()
    assert mgr.firewall_ok is True  # no egress network -> no firewall prerequisite


def test_firewall_unit_default_accepted() -> None:
    assert RunnerConfig().egress_firewall_unit == "nftables.service"


@pytest.mark.parametrize("bad", ["", "   ", "\t", "\n"])
def test_firewall_unit_empty_or_whitespace_rejected(bad: str) -> None:
    # systemd is the supported v1 runtime: the firewall prerequisite cannot be
    # disabled from config. An empty/whitespace unit is an invalid configuration.
    with pytest.raises(ValidationError):
        RunnerConfig(egress_firewall_unit=bad)


def test_firewall_unit_is_stripped() -> None:
    assert RunnerConfig(egress_firewall_unit=" nftables.service ").egress_firewall_unit == \
        "nftables.service"
