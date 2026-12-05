"""RunnerManager lifecycle: provision, readiness, abort, loss, recovery, orphans,
ownership-verified destruction, fail-closed cleanup.

Podman is faked. The fake's ``run_executor`` launches the REAL runner entrypoint
as a local subprocess pointed at the per-runner UDS, so provisioning exercises
the real channel + executor without a container runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS, FakeHostPressure

from app.artifacts import ArtifactStore
from app.config import BudgetConfig, RunnerConfig, ShutdownConfig
from app.db import Database
from app.errors import RunnerUnavailable
from app.migrations import run_migrations
from app.podman import PodmanError, RunnerLimits
from app.runners import RunnerManager, RunnerService
from app.tasks import TaskService, TaskSubmission

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_EXECUTOR = REPO_ROOT / "tests" / "fake_executor.py"


class FakePodman:
    """Simulates Podman by launching the real executor as a local process and
    tracking pods + their ownership labels."""

    def __init__(self, *, ready: bool = True) -> None:
        self._ready = ready
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.pods: dict[str, dict[str, str]] = {}  # name -> labels
        self.remove_fails = False
        self.list_fails = False
        self.exists_fails = False
        self.network_ok = True
        self.exec_env: dict[str, str] = {}  # extra env for the fake executor (failure modes)

    async def version(self, timeout: float = 10.0) -> str:
        return "fake-1.0"

    async def image_exists(self, image_ref: str, timeout: float = 10.0) -> bool:
        return True

    async def network_exists(self, network: str, timeout: float = 10.0) -> bool:
        return self.network_ok

    async def pod_create(self, pod_name: str, labels: dict[str, str], *,
                         userns: str | None = None, network: str = "none",
                         dns: list[str] | None = None, timeout: float = 30.0) -> None:
        self.pods[pod_name] = dict(labels)

    async def run_executor(self, *, pod_name: str, container_name: str, image_ref: str,
                           limits: RunnerLimits, sock_host_path: str, sock_container_path: str,
                           labels: dict[str, str], env: dict[str, str] | None = None,
                           shm_size_mb: int = 256,
                           entrypoint_arg: str = "executor", timeout: float = 30.0) -> None:
        if not self._ready:
            return
        child_env = dict(os.environ, TASKBWOY_EXECUTOR_SOCK=sock_host_path,
                         TASKBWOY_HEARTBEAT_SEC="0.2", PYTHONPATH=str(REPO_ROOT),
                         **self.exec_env)
        self.procs[pod_name] = await asyncio.create_subprocess_exec(
            sys.executable, str(FAKE_EXECUTOR), "executor", env=child_env
        )

    async def pod_exists(self, pod_name: str, timeout: float = 10.0) -> bool:
        if self.exists_fails:
            raise PodmanError("exists runtime failure")
        return pod_name in self.pods

    async def pod_labels(self, pod_name: str, timeout: float = 10.0) -> dict[str, str] | None:
        return dict(self.pods[pod_name]) if pod_name in self.pods else None

    async def pod_running(self, pod_name: str, timeout: float = 10.0) -> bool:
        return pod_name in self.pods

    async def container_exit(  # type: ignore[no-untyped-def]
        self, container_name: str, timeout: float = 10.0
    ):
        return (0, False)

    async def list_managed_pods(self, timeout: float = 10.0):  # type: ignore[no-untyped-def]
        if self.list_fails:
            raise PodmanError("podman down")
        return [{"Name": n, "Labels": lbls} for n, lbls in sorted(self.pods.items())
                if lbls.get("taskbwoy.managed") == "true"]

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        if self.remove_fails:
            raise PodmanError("rm failed")
        proc = self.procs.pop(pod_name, None)
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        self.pods.pop(pod_name, None)


def _db(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _cfg(**kw: object) -> RunnerConfig:
    base: dict[str, object] = {"ready_timeout_sec": 5, "heartbeat_interval_sec": 1,
                               "max_concurrent": 2}
    base.update(kw)
    return RunnerConfig(**base)  # type: ignore[arg-type]


def _short_root() -> str:
    return tempfile.mkdtemp(prefix="tbr")  # keep AF_UNIX path within sun_path


def _manager(
    db: Database, fake: FakePodman, cfg: RunnerConfig | None = None,
    host_pressure: FakeHostPressure | None = None,
) -> RunnerManager:
    # The boot-firewall prerequisite is now mandatory (no config bypass); these
    # tests inject a passing probe seam rather than a real systemctl query. The
    # firewall gate itself is covered by tests/test_m4_firewall.py.
    return RunnerManager(db, fake, cfg or _cfg(),  # type: ignore[arg-type]
                         ShutdownConfig(runner_grace_sec=1), _short_root(),
                         host_pressure or FakeHostPressure(),  # type: ignore[arg-type]
                         ArtifactStore(tempfile.mkdtemp(prefix="tba")),
                         firewall_probe=lambda unit: True)


def _make_task(db: Database, key: str = "k") -> str:
    svc = TaskService(db, BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=key, targets=["https://github.com/o/r"]))
    return task.id


def _st(db: Database, task_id: str) -> str:
    return db.query_one("SELECT state FROM tasks WHERE id=?", (task_id,))["state"]


def _ready_manager(
    db: Database, fake: FakePodman, cfg: RunnerConfig | None = None,
    host_pressure: FakeHostPressure | None = None,
) -> RunnerManager:
    mgr = _manager(db, fake, cfg, host_pressure)
    mgr._available = True  # type: ignore[attr-defined]  # bypass preflight; drive directly
    mgr._runtime_ok = True  # type: ignore[attr-defined]
    mgr._network_ok = True  # type: ignore[attr-defined]
    mgr._firewall_ok = True  # type: ignore[attr-defined]
    mgr._artifacts_ok = True  # type: ignore[attr-defined]
    return mgr


async def _drop_active(mgr: RunnerManager) -> None:
    """Simulate a Coordinator restart: cancel monitors, close channels, forget
    in-memory tracking (the DB session stays authoritative)."""
    for active in list(mgr._active.values()):  # type: ignore[attr-defined]
        if active.monitor is not None:
            active.monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await active.monitor
        await active.channel.close()
    mgr._active.clear()  # type: ignore[attr-defined]


async def test_provision_reaches_running_with_initial_observation(tmp_path: Path) -> None:
    # M4: after ready, the Coordinator navigates to the first authorization,
    # stores the sanitized observation, and transitions starting -> running
    # atomically. The runner stays tracked and running.
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    try:
        assert session.ready_at is not None
        assert _st(db, tid) == "running"
        assert mgr.active_count == 1
        obs = db.query_one("SELECT * FROM observations WHERE task_id = ?", (tid,))
        assert obs is not None
        assert obs["runner_session_id"] == session.id
        assert obs["covering_target_ref"] is not None  # github.com/o/r covers the initial URL
        # the single transition to running wrote exactly one task_state_changed to running
        rows = db.query_all(
            "SELECT payload_json FROM audit_events WHERE task_id = ? AND event_type = "
            "'task_state_changed'", (tid,))
        assert any('"to":"running"' in r["payload_json"] for r in rows)
        assert fake.pods[session.pod_name]["taskbwoy.runner_id"] == session.id
    finally:
        await mgr.stop_all("shutdown")


async def test_ready_timeout_fails_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman(ready=False)
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=1))
    session = await mgr.provision(tid)
    assert session.exit_reason == "ready_timeout" and session.ended_at is not None
    assert _st(db, tid) == "failed"
    assert mgr.active_count == 0 and fake.pods == {}


async def test_abort_ready_runner(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    await mgr.provision(tid)
    await mgr.abort(tid)
    assert _st(db, tid) == "aborted"
    assert RunnerService(db).active_for_task(tid) is None and fake.pods == {}


async def test_abort_cleanup_failure_not_terminal(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    await mgr.provision(tid)
    fake.remove_fails = True
    with pytest.raises(RunnerUnavailable):
        await mgr.abort(tid)
    assert _st(db, tid) == "running"  # M4: provision reaches running
    assert RunnerService(db).active_for_task(tid) is not None
    assert mgr.available is False
    fake.remove_fails = False
    await mgr.abort(tid)
    assert _st(db, tid) == "aborted" and fake.pods == {}


async def test_open_session_not_in_active_is_handled(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    await mgr.provision(tid)
    await _drop_active(mgr)
    assert await mgr.stop_all("shutdown") is True
    assert _st(db, tid) == "aborted" and fake.pods == {}


async def test_ownership_mismatch_pod_survives(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    fake.pods[session.pod_name] = {"someone": "else"}  # same name, not ours
    with pytest.raises(RunnerUnavailable):
        await mgr.abort(tid)
    assert session.pod_name in fake.pods
    assert _st(db, tid) == "running"  # M4: provision reaches running
    await _drop_active(mgr)


async def test_unrelated_same_name_pod_untouched_by_reconcile(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    fake.pods["tb-stranger"] = {"not": "ours"}
    await mgr.reconcile()
    assert "tb-stranger" in fake.pods


async def test_reconcile_removal_failure_leaves_open(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    await _drop_active(mgr)
    fake.remove_fails = True
    with pytest.raises(RunnerUnavailable):
        await mgr.reconcile()
    assert db.query_one("SELECT ended_at FROM runner_sessions WHERE id=?",
                        (session.id,))["ended_at"] is None
    assert _st(db, tid) == "running"  # M4: provision reaches running
    assert db.query_one(
        "SELECT COUNT(*) c FROM audit_events WHERE event_type='runner_orphan_reconciled'")["c"] == 0


async def test_reconcile_aborts_open_and_removes_orphans(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    await _drop_active(mgr)
    fake.pods["tb-orphan"] = {"taskbwoy.managed": "true", "taskbwoy.runner_id": "orphan",
                              "taskbwoy.task_id": "x"}
    await mgr.reconcile()
    assert _st(db, tid) == "aborted"
    assert session.pod_name not in fake.pods and "tb-orphan" not in fake.pods


async def test_pod_exists_runtime_error_not_absence(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    await _drop_active(mgr)
    fake.exists_fails = True
    with pytest.raises(RunnerUnavailable):
        await mgr.reconcile()
    assert db.query_one("SELECT ended_at FROM runner_sessions WHERE id=?",
                        (session.id,))["ended_at"] is None
    assert _st(db, tid) == "running"  # M4: provision reaches running


async def test_mark_ready_failure_no_untracked_live_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake)
    from app import runners as runners_mod

    def boom(self: object, rid: str) -> None:
        raise RuntimeError("db fail")

    monkeypatch.setattr(runners_mod.RunnerService, "mark_ready", boom)
    session = await mgr.provision(tid)
    assert mgr.active_count == 0
    if session.pod_name in fake.pods:
        assert mgr.spawn_allowed() is False
    else:
        assert _st(db, tid) == "failed"


async def test_runner_loss_fails_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    mgr = _ready_manager(db, fake, _cfg(heartbeat_interval_sec=1))
    session = await mgr.provision(tid)
    fake.procs[session.pod_name].kill()
    await fake.procs[session.pod_name].wait()
    for _ in range(40):
        await asyncio.sleep(0.2)
        if _st(db, tid) == "failed":
            break
    assert db.query_one("SELECT state_reason FROM tasks WHERE id=?",
                        (tid,))["state_reason"] == "runner_lost"
    assert mgr.active_count == 0


async def test_transient_podman_recovery(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    mgr = _manager(db, fake)
    mgr._runtime_ok = True  # type: ignore[attr-defined]
    assert mgr.spawn_allowed() is False
    await mgr.ensure_ready()
    assert mgr.available is True and mgr.spawn_allowed() is True


async def test_runtime_root_failure_blocks_dispatch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    blocker = tmp_path / "blocker"
    blocker.write_text("x")  # a file, so mkdir of a child path fails
    mgr = RunnerManager(db, fake, _cfg(), ShutdownConfig(),  # type: ignore[arg-type]
                        str(blocker / "sub"), FakeHostPressure(),  # type: ignore[arg-type]
                        ArtifactStore(tempfile.mkdtemp(prefix="tba")))
    await mgr.startup()
    assert mgr.available is False and mgr.spawn_allowed() is False
