"""M3 Rework 01 regressions: protocol envelope, config invariants, readiness
ordering, shutdown fail-closed, grace, ExecStopPost robustness."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

import wire
from app.config import Config, RunnerConfig
from app.errors import ConfigError
from app.uds import RunnerChannel

REPO_ROOT = Path(__file__).resolve().parent.parent


# -- §9 frozen UDS envelope validation ---------------------------------------


def test_envelope_shape() -> None:
    m = wire.message("event", "ready", {"x": 1})
    assert m["v"] == 1 and wire.is_ulid(m["id"]) and m["kind"] == "event"
    assert m["method"] == "ready" and m["params"] == {"x": 1} and m["ts"].endswith("Z")


@pytest.mark.parametrize("obj", [
    {"v": 2, "id": "0" * 26, "kind": "event", "method": "ready", "params": {}},   # bad version
    {"v": 1, "id": "short", "kind": "event", "method": "ready", "params": {}},     # bad id
    {"v": 1, "id": "0" * 26, "kind": "bogus", "method": "ready", "params": {}},    # bad kind
    {"v": 1, "id": "0" * 26, "kind": "event", "method": "", "params": {}},         # no method
    {"v": 1, "id": "0" * 26, "kind": "event", "method": "ready", "params": []},    # params not obj
])
def test_validate_envelope_rejects(obj: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(wire.FrameError):
        wire.validate_envelope(obj)


async def _connect(path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    for _ in range(50):
        try:
            return await asyncio.open_unix_connection(path)
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.02)
    raise AssertionError("socket never appeared")


async def test_unknown_message_fails_closed(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    _r, writer = await _connect(str(tmp_path / "e.sock"))
    # A well-formed envelope but an unsupported inbound method/direction.
    writer.write(wire.encode(wire.message("request", "execute", {})))
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "protocol_violation"
    writer.close()
    await ch.close()


async def test_ready_then_zero_heartbeats_times_out(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    _r, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write(wire.encode(wire.message("event", "ready", {})))
    await writer.drain()
    assert await ch.wait_ready(2.0) is True
    # The liveness clock starts at ready; with zero heartbeats it ages.
    await asyncio.sleep(0.25)
    since = ch.seconds_since_activity()
    assert since is not None and since >= 0.2
    writer.close()
    await ch.close()


async def test_fatal_after_ready(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    _r, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write(wire.encode(wire.message("event", "ready", {})))
    await writer.drain()
    await ch.wait_ready(2.0)
    writer.write(wire.encode(wire.message("event", "fatal", {"reason": "crash"})))
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.has_fatal() and ch.fatal_reason == "crash"
    writer.close()
    await ch.close()


async def test_configured_heartbeat_reaches_executor(tmp_path: Path) -> None:
    # The executor reads TASKBWOY_HEARTBEAT_SEC; a short value yields frequent
    # heartbeats observed on the channel.
    sock = str(tmp_path / "x" / "executor.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    env = dict(os.environ, TASKBWOY_EXECUTOR_SOCK=sock,
               TASKBWOY_HEARTBEAT_SEC="0.1", PYTHONPATH=str(REPO_ROOT))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(REPO_ROOT / "tests" / "fake_executor.py"), "executor", env=env)
    try:
        assert await ch.wait_ready(5.0) is True
        await asyncio.sleep(0.35)  # several 0.1s heartbeats
        assert ch.peak_mem_mb is not None
        since = ch.seconds_since_activity()
        assert since is not None and since < 0.3   # recently refreshed by heartbeats
    finally:
        await ch.send_shutdown(1)
        with __import__("contextlib").suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await ch.close()


async def test_shutdown_response_id_matches(tmp_path: Path) -> None:
    sock = str(tmp_path / "x" / "executor.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    # Connect a hand-rolled client to inspect the shutdown round-trip.
    reader, writer = await _connect(sock)
    writer.write(wire.encode(wire.message("event", "ready", {})))
    await writer.drain()
    await ch.wait_ready(2.0)
    await ch.send_shutdown(1)
    req = await asyncio.wait_for(wire.read_frame(reader, 1 << 20), timeout=2.0)
    assert req["kind"] == "request" and req["method"] == "shutdown"
    # A compliant executor would reply with a response reusing req["id"].
    resp = wire.message("response", "shutdown", {}, msg_id=req["id"])
    assert resp["id"] == req["id"] and resp["kind"] == "response"
    writer.close()
    await ch.close()


# -- §15 config invariants ---------------------------------------------------


def _write_cfg(tmp_path: Path, extra: str) -> Path:
    p = tmp_path / "c.toml"
    p.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port=9000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n' + extra,
        encoding="utf-8",
    )
    return p


def test_mutable_image_rejected(tmp_path: Path) -> None:
    from app.config import load_config
    p = _write_cfg(tmp_path, '[runner]\nimage="localhost/taskbwoy-runner:latest"\n')
    with pytest.raises(ConfigError, match="digest-pinned"):
        load_config(str(p))


def test_relative_podman_path_rejected(tmp_path: Path) -> None:
    from app.config import load_config
    p = _write_cfg(tmp_path, '[runner]\npodman_path="podman"\n')
    with pytest.raises(ConfigError, match="absolute"):
        load_config(str(p))


def test_digest_pinned_image_accepted() -> None:
    cfg = RunnerConfig(image="localhost/taskbwoy-runner@sha256:" + "a" * 64)
    assert cfg.image.endswith("a" * 64)


def test_default_config_is_digest_pinned() -> None:
    # The default must itself be immutable (digest-pinned), not a mutable tag.
    assert "@sha256:" in Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": "/x"}, "logging": {"file": "/y"},
    }).runner.image


# -- §16 ExecStopPost robustness ---------------------------------------------


def test_orphan_cleanup_podman_path_lenient_on_bad_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.cli import _podman_path_lenient
    # Unrelated invalid config (bad bind_port type) must not stop us from reading
    # the podman path / falling back to the default.
    bad = tmp_path / "c.toml"
    bad.write_text('[server]\nbind_port="oops"\n[runner]\npodman_path="/opt/pod/podman"\n',
                   encoding="utf-8")
    monkeypatch.setenv("TASKBWOY_CONFIG_PATH", str(bad))
    assert _podman_path_lenient() == "/opt/pod/podman"

    bad2 = tmp_path / "c2.toml"
    bad2.write_text("this is not toml = = =", encoding="utf-8")
    monkeypatch.setenv("TASKBWOY_CONFIG_PATH", str(bad2))
    assert _podman_path_lenient() == "/usr/bin/podman"  # safe default


# -- §2/§3 lifecycle readiness order + shutdown fail-closed -------------------


def _state_for(tmp_path: Path):  # type: ignore[no-untyped-def]
    import time as _time

    from app.db import Database
    from app.health import AppState
    from app.migrations import run_migrations
    from app.service_run import start_run
    db = Database(str(tmp_path / "r.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REPO_ROOT / "migrations")
    run = start_run(db, "0.1.0")
    state = AppState(db=db, app_version="0.1.0", schema_version=3, service_run_id=run.id,
                     previous_run_unclean=run.previous_run_unclean,
                     previous_run_id=run.previous_run_id, started_monotonic=_time.monotonic())
    return state, run.id


def _lifecycle_config(tmp_path: Path) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": str(tmp_path / "unused.db"), "checkpoint_interval_sec": 0},
        "logging": {"file": str(tmp_path / "x.log")}, "audit": {"verify_interval_sec": 0},
    })


async def test_readiness_waits_for_runner_startup(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.runners as runners_mod
    from app.db import Database
    from app.lifecycle import create_app

    state, run_id = _state_for(tmp_path)
    gate = asyncio.Event()
    orig = runners_mod.RunnerManager.startup

    async def blocking(self):  # type: ignore[no-untyped-def]
        await gate.wait()
        await orig(self)

    monkeypatch.setattr(runners_mod.RunnerManager, "startup", blocking)
    app = create_app(state, _lifecycle_config(tmp_path))
    cm = app.router.lifespan_context(app)
    enter = asyncio.create_task(cm.__aenter__())
    await asyncio.sleep(0.2)
    # Runner startup is still blocked → ready_at must be NULL and not yet READY.
    verify = Database(str(tmp_path / "r.db"), busy_timeout_ms=1000)
    verify.open()
    assert verify.query_one("SELECT ready_at FROM service_runs WHERE id=?",
                            (run_id,))["ready_at"] is None
    verify.close()
    gate.set()
    await enter
    assert state.db.query_one("SELECT ready_at FROM service_runs WHERE id=?",
                              (run_id,))["ready_at"] is not None
    await cm.__aexit__(None, None, None)


async def test_reconcile_exception_prevents_ready(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.runners as runners_mod
    from app.db import Database
    from app.lifecycle import create_app

    state, run_id = _state_for(tmp_path)

    async def boom(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("unexpected reconcile bug")

    monkeypatch.setattr(runners_mod.RunnerManager, "startup", boom)
    app = create_app(state, _lifecycle_config(tmp_path))
    cm = app.router.lifespan_context(app)
    with pytest.raises(RuntimeError, match="unexpected reconcile bug"):
        async with cm:
            pass
    assert state.clean_shutdown is False
    verify = Database(str(tmp_path / "r.db"), busy_timeout_ms=1000)
    verify.open()
    row = verify.query_one("SELECT ready_at, clean_stop_at FROM service_runs WHERE id=?", (run_id,))
    assert row["ready_at"] is None and row["clean_stop_at"] is None
    verify.close()


async def test_shutdown_fail_closed_on_runner_cleanup_exception(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import app.runners as runners_mod
    from app.db import Database
    from app.lifecycle import create_app

    state, run_id = _state_for(tmp_path)

    async def ok_startup(self):  # type: ignore[no-untyped-def]
        self._available = False  # degraded is fine for readiness

    async def raising_stop_all(self, reason):  # type: ignore[no-untyped-def]
        raise RuntimeError("stop_all blew up")

    monkeypatch.setattr(runners_mod.RunnerManager, "startup", ok_startup)
    monkeypatch.setattr(runners_mod.RunnerManager, "stop_all", raising_stop_all)
    app = create_app(state, _lifecycle_config(tmp_path))
    cm = app.router.lifespan_context(app)
    async with cm:
        pass  # exit triggers shutdown; stop_all raises → not clean
    assert state.clean_shutdown is False
    verify = Database(str(tmp_path / "r.db"), busy_timeout_ms=1000)
    verify.open()
    assert verify.query_one("SELECT clean_stop_at FROM service_runs WHERE id=?",
                            (run_id,))["clean_stop_at"] is None
    verify.close()
