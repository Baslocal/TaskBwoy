"""Systemd unit contract (M3 Rework 08).

Guards the rootless-Podman runtime-dir defect found in real-host acceptance: a
system service must NOT inject XDG_RUNTIME_DIR, because %U there is the manager
UID (root) and pointed Podman at /run/user/0 instead of the taskbwoy runtime
dir. Lingering provides /run/user/<taskbwoy-uid>; Podman locates it itself.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

UNIT = Path(__file__).resolve().parent.parent / "systemd" / "taskbwoy-coordinator.service"


def _active_lines() -> list[str]:
    """Directive lines only — comments (# ...) and blanks excluded."""
    return [ln.strip() for ln in UNIT.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


ACTIVE = "\n".join(_active_lines())


def test_unit_core_contract_preserved() -> None:
    assert "User=taskbwoy" in ACTIVE
    assert "Environment=HOME=/opt/taskbwoy" in ACTIVE
    assert "Delegate=yes" in ACTIVE
    assert any(ln.startswith("ExecStopPost=") and "orphan-cleanup" in ln
               for ln in _active_lines()), "ExecStopPost orphan-cleanup must remain"


def test_orders_after_nftables_for_boot_firewall() -> None:
    # M4: the runner egress policy is loaded at boot by nftables.service; the
    # Coordinator must order after it and pull it in, so a reboot cannot leave a
    # window where a runner spawns before the firewall is present.
    assert "After=nftables.service" in ACTIVE
    assert "Wants=nftables.service" in ACTIVE


def test_no_xdg_runtime_dir_injection() -> None:
    # The %U runtime-dir injection was a verified source defect; the fix removes
    # it entirely (Podman determines the runtime dir for the invoking UID).
    assert "XDG_RUNTIME_DIR=/run/user/%U" not in ACTIVE
    assert not re.search(r"XDG_RUNTIME_DIR\s*=", ACTIVE), \
        "the unit must not set XDG_RUNTIME_DIR at all"


def test_no_hardcoded_run_user_uid() -> None:
    # And it must not be replaced with a hard-coded /run/user/<numeric uid>.
    assert not re.search(r"/run/user/\d+", ACTIVE), "no hard-coded /run/user/<uid>"


def test_systemd_analyze_verify_no_syntax_errors() -> None:
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze not available on this host")
    res = subprocess.run(["systemd-analyze", "verify", str(UNIT)],
                         capture_output=True, text=True)
    out = res.stdout + res.stderr
    # A non-zero exit only because ExecStart paths are absent on the build host is
    # acceptable; genuine unit-syntax errors are not.
    syntax = [ln for ln in out.splitlines()
              if re.search(r"Unknown lvalue|Failed to parse|Invalid|unknown section", ln,
                           re.IGNORECASE)]
    assert not syntax, out
