"""Real subprocess restart with durable queued tasks (M2)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from conftest import auth_headers, free_port, provision_subprocess_env, write_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def _spawn(config_path: Path) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env["TASKBWOY_CONFIG_PATH"] = str(config_path)
    env.update(provision_subprocess_env(config_path))  # M9: ui_session_key + operator
    return subprocess.Popen(
        [sys.executable, "-m", "app"], cwd=str(REPO_ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _req(port: int, method: str, path: str, body: dict | None = None):  # type: ignore[no-untyped-def]
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(auth_headers())  # M9: authenticate; /v1/health ignores it
    if data:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())
    except (urllib.error.URLError, OSError):
        return None, None


def _wait_healthy(port: int, proc: subprocess.Popen[bytes], timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"exited early {proc.returncode}")
        status, body = _req(port, "GET", "/v1/health")
        if body is not None and body.get("status") in ("healthy", "degraded"):
            return
        time.sleep(0.2)
    raise AssertionError("not healthy in time")


def _create_task(port: int, key: str) -> str:
    status, body = _req(port, "POST", "/v1/tasks", {
        "title": "t", "instructions": "i", "source_channel": "api",
        "submission_key": key, "targets": ["https://github.com/o/r"],
    })
    assert status == 201, (status, body)
    return body["id"]


def test_graceful_restart_preserves_queued(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    proc = _spawn(config)
    try:
        _wait_healthy(port, proc)
        tid = _create_task(port, "g1")
    finally:
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0

    proc2 = _spawn(config)
    try:
        _wait_healthy(port, proc2)
        status, body = _req(port, "GET", f"/v1/tasks/{tid}")
        assert status == 200 and body["state"] == "queued"
        vs, vb = _req(port, "POST", "/v1/audit/verify")
        assert vs == 200 and vb["ok"] is True
    finally:
        proc2.send_signal(signal.SIGTERM)
        assert proc2.wait(timeout=15) == 0


def test_sigkill_restart_preserves_queued_and_flags_unclean(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(tmp_path, port=port)
    proc = _spawn(config)
    _wait_healthy(port, proc)
    tid = _create_task(port, "k1")
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=15)

    port2 = free_port()
    config2 = write_config(tmp_path, port=port2)
    proc2 = _spawn(config2)
    try:
        _wait_healthy(port2, proc2)
        status, body = _req(port2, "GET", f"/v1/tasks/{tid}")
        assert status == 200 and body["state"] == "queued"  # queued persists after crash
        _, st = _req(port2, "GET", "/v1/status")
        assert st["previous_run_unclean"] is True
        vs, vb = _req(port2, "POST", "/v1/audit/verify")
        assert vs == 200 and vb["ok"] is True
    finally:
        proc2.send_signal(signal.SIGTERM)
        assert proc2.wait(timeout=15) == 0
