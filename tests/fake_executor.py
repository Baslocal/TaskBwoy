"""Browserless fake executor for Coordinator-side tests (tests/ only).

Speaks the exact M4 wire protocol the real ``runner/entrypoint.py`` speaks —
``ready`` (with executor/Chromium versions), ``heartbeat``, and correlated
``observe``/``execute``/``shutdown`` responses — but returns synthetic
observations instead of driving a real browser. This lets the RunnerManager and
UDS tests exercise provision → initial observation → ``running`` and the
failure-classification paths without a container runtime or Chromium. The real
browser executor is validated by the Debian 12 host acceptance.

Env knobs (all optional):
  TASKBWOY_FAKE_NO_READY=1     never send ready (simulate ready timeout)
  TASKBWOY_FAKE_NAV_FAIL=1     answer execute(navigate) with status=failed
  TASKBWOY_FAKE_DIE_ON_EXEC=1  exit before answering execute (simulate browser loss)
  TASKBWOY_FAKE_BAD_OBS=1      answer execute with a malformed observation
  TASKBWOY_FAKE_SCREENSHOT_B64 base64 screenshot bytes to include in observations
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import sys

import wire

SOCKET_PATH = os.environ.get("TASKBWOY_EXECUTOR_SOCK", "/run/taskbwoy/executor.sock")
HEARTBEAT = float(os.environ.get("TASKBWOY_HEARTBEAT_SEC", "5"))


def _canned_observation(url: str) -> dict[str, object]:
    shot = os.environ.get("TASKBWOY_FAKE_SCREENSHOT_B64")
    if shot is None:
        # a 1x1 PNG so a screenshot artifact is produced by default
        shot = base64.b64encode(bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000a49444154789c6360000002000154a24f5f0000000049454e44ae42"
            "6082")).decode("ascii")
    return {
        "url": url, "title": "Fake Page",
        "text": "fake body text", "text_truncated": False,
        "elements": [
            {"ref": "e1", "tag": "a", "type": None, "text": "a link",
             "name": None, "href": "/next", "value": None, "is_password": False},
            {"ref": "e2", "tag": "input", "type": "password", "text": "",
             "name": "pw", "href": None, "value": None, "is_password": True},
        ],
        "elements_truncated": False,
        "screenshot_b64": shot, "screenshot_omitted": False,
    }


async def _hb(writer: asyncio.StreamWriter, lock: asyncio.Lock) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT)
        async with lock:
            writer.write(wire.encode(wire.message("event", "heartbeat", {"mem_mb": 1})))
            await writer.drain()


async def _run() -> int:
    try:
        reader, writer = await asyncio.open_unix_connection(SOCKET_PATH)
    except OSError:
        return 1
    lock = asyncio.Lock()
    if os.environ.get("TASKBWOY_FAKE_NO_READY") != "1":
        async with lock:
            writer.write(wire.encode(wire.message("event", "ready", {
                "executor_version": "fake", "chromium_version": "fake-chromium/1"})))
            await writer.drain()
    hb = asyncio.create_task(_hb(writer, lock))
    try:
        while True:
            try:
                frame = await wire.read_frame(reader, 8 * 1024 * 1024)
            except (asyncio.IncompleteReadError, ConnectionError):
                return 0
            except wire.FrameError:
                return 1
            method, params, mid = frame["method"], frame["params"], frame["id"]
            if method == "shutdown":
                async with lock:
                    writer.write(wire.encode(
                        wire.message("response", "shutdown", {"ok": True}, msg_id=mid)))
                    await writer.drain()
                return 0
            if method == "observe":
                async with lock:
                    writer.write(wire.encode(wire.message(
                        "response", "observe",
                        {"observation": _canned_observation("about:blank")}, msg_id=mid)))
                    await writer.drain()
                continue
            if method == "execute":
                if os.environ.get("TASKBWOY_FAKE_DIE_ON_EXEC") == "1":
                    return 1  # simulate browser/runner loss mid-action
                action = params.get("action", {}) if isinstance(params, dict) else {}
                url = str(action.get("url", "about:blank"))
                if os.environ.get("TASKBWOY_FAKE_NAV_FAIL") == "1":
                    resp = {"status": "failed", "error_code": "navigation_failed",
                            "final_url": url, "observation": None}
                elif os.environ.get("TASKBWOY_FAKE_BAD_OBS") == "1":
                    resp = {"status": "succeeded", "final_url": url, "observation": "not-a-dict"}
                else:
                    resp = {"status": "succeeded", "final_url": url,
                            "observation": _canned_observation(url)}
                async with lock:
                    writer.write(wire.encode(
                        wire.message("response", "execute", resp, msg_id=mid)))
                    await writer.drain()
                continue
            return 1
    finally:
        hb.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb
        writer.close()
        with contextlib.suppress(OSError, ConnectionError):
            await writer.wait_closed()


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] != "executor":
        sys.stderr.write("usage: fake_executor executor\n")
        sys.exit(2)
    sys.exit(asyncio.run(_run()))
