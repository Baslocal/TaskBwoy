"""End-to-end process lifecycle via subprocess.

Lifecycle A: fresh boot -> healthy -> graceful SIGTERM -> clean stop -> restart -> healthy.
Lifecycle B: boot -> SIGKILL -> restart -> previous unclean run detected -> healthy.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from conftest import auth_headers, free_port, provision_subprocess_env, write_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def _spawn(config_path: Path, env_extra: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env["TASKBWOY_CONFIG_PATH"] = str(config_path)
    env.update(provision_subprocess_env(config_path))  # M9: ui_session_key + operator
    if env_extra:
        env.update(env_extra)
    return subprocess.Popen(
        [sys.executable, "-m", "app"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _notify_receiver(path: Path) -> socket.socket:
    recv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    recv.bind(str(path))
    recv.settimeout(0.3)
    return recv


def _drain_notify(recv: socket.socket) -> list[str]:
    messages: list[str] = []
    try:
        while True:
            messages.append(recv.recv(4096).decode("utf-8"))
    except (TimeoutError, OSError):
        pass
    return messages


def _get(port: int, path: str) -> dict[str, object] | None:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", headers=auth_headers())  # M9: authenticate
        with urllib.request.urlopen(req, timeout=1) as resp:
            return json.loads(resp.read().decode("utf-8"))  # type: ignore[no-any-return]
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _wait_healthy(
    port: int, proc: subprocess.Popen[bytes], timeout: float = 20.0
) -> dict[str, object]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early with {proc.returncode}")
        body = _get(port, "/v1/health")
        if body is not None and body.get("status") in ("healthy", "degraded"):
            return body
        time.sleep(0.2)
    raise AssertionError("coordinator did not become healthy in time")


def _service_runs(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT id, ready_at, clean_stop_at, unclean_detected_at "
            "FROM service_runs ORDER BY started_at, id"
        ).fetchall()
    finally:
        conn.close()


def test_lifecycle_a_clean_restart(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    db_path = tmp_path / "taskbwoy.db"

    proc = _spawn(config)
    try:
        _wait_healthy(port, proc)
        status = _get(port, "/v1/status")
        assert status is not None and status["previous_run_unclean"] is False
    finally:
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0  # clean exit

    runs = _service_runs(db_path)
    assert len(runs) == 1
    assert runs[0]["clean_stop_at"] is not None
    assert runs[0]["unclean_detected_at"] is None
    # The required TRUNCATE checkpoint ran: the WAL is gone or empty on disk.
    wal = tmp_path / "taskbwoy.db-wal"
    assert (not wal.exists()) or wal.stat().st_size == 0

    # Restart: must come up healthy again, and NOT flag the prior clean run.
    proc2 = _spawn(config)
    try:
        _wait_healthy(port, proc2)
        status2 = _get(port, "/v1/status")
        assert status2 is not None and status2["previous_run_unclean"] is False
    finally:
        proc2.send_signal(signal.SIGTERM)
        assert proc2.wait(timeout=15) == 0


def test_lifecycle_b_unclean_restart_detected(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    db_path = tmp_path / "taskbwoy.db"

    proc = _spawn(config)
    _wait_healthy(port, proc)
    proc.send_signal(signal.SIGKILL)  # simulate crash: no clean stop
    proc.wait(timeout=15)

    runs = _service_runs(db_path)
    assert len(runs) == 1
    assert runs[0]["clean_stop_at"] is None  # crashed run left no clean stop

    # Restart on a new port (old socket may linger briefly).
    port2 = free_port()
    config2 = write_config(tmp_path, port=port2)
    proc2 = _spawn(config2)
    try:
        _wait_healthy(port2, proc2)
        status = _get(port2, "/v1/status")
        assert status is not None
        assert status["previous_run_unclean"] is True
    finally:
        proc2.send_signal(signal.SIGTERM)
        assert proc2.wait(timeout=15) == 0

    runs_after = _service_runs(db_path)
    assert len(runs_after) == 2
    crashed = next(r for r in runs_after if r["clean_stop_at"] is None and r["unclean_detected_at"])
    assert crashed["unclean_detected_at"] is not None


def test_ready_emitted_only_after_successful_boot(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    notify = tmp_path / "notify.sock"
    recv = _notify_receiver(notify)
    proc = _spawn(config, env_extra={"NOTIFY_SOCKET": str(notify)})
    try:
        _wait_healthy(port, proc)
        time.sleep(0.2)
        assert any("READY=1" in m for m in _drain_notify(recv))
        # ready_at is stamped on a successful boot.
        runs = _service_runs(tmp_path / "taskbwoy.db")
        assert runs[0]["ready_at"] is not None
    finally:
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
        stopping = _drain_notify(recv)
        recv.close()
    assert any("STOPPING=1" in m for m in stopping)


def test_bind_failure_never_ready(tmp_path: Path) -> None:
    port = free_port()
    occupier = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupier.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    occupier.bind(("127.0.0.1", port))
    occupier.listen(16)
    notify = tmp_path / "notify.sock"
    recv = _notify_receiver(notify)
    try:
        config = write_config(tmp_path, port=port)
        proc = _spawn(config, env_extra={"NOTIFY_SOCKET": str(notify)})
        rc = proc.wait(timeout=20)
        assert rc != 0  # bind failed -> non-zero exit
        assert not any("READY=1" in m for m in _drain_notify(recv))
        # Startup reached service-run recording, but readiness was never claimed.
        runs = _service_runs(tmp_path / "taskbwoy.db")
        assert len(runs) == 1
        assert runs[0]["ready_at"] is None
        assert runs[0]["clean_stop_at"] is None
    finally:
        recv.close()
        occupier.close()


def test_invalid_config_exits_78(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    # 0.0.0.0 violates loopback-only enforcement -> configuration failure path.
    bad.write_text(
        '[server]\nbind_host="0.0.0.0"\nbind_port=9000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    proc = _spawn(bad)
    assert proc.wait(timeout=20) == 78


def test_repeated_cycles(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    db_path = tmp_path / "taskbwoy.db"
    for _ in range(3):
        proc = _spawn(config)
        try:
            _wait_healthy(port, proc)
        finally:
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) == 0
    runs = _service_runs(db_path)
    assert len(runs) == 3
    assert all(r["clean_stop_at"] is not None for r in runs)
    assert all(r["unclean_detected_at"] is None for r in runs)
