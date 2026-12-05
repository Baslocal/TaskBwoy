"""Coordinator → Credential Broker control-socket client (M8).

A small synchronous UDS client (called from the event loop via ``asyncio.to_thread``,
like the model gateway's blocking work). It speaks the shared ``wire`` envelope over
the Broker's control socket and exposes exactly the control methods: ``store``,
``delete``, ``issue_grant``, ``revoke_grants``, ``health``. It can NEVER read a value
back — there is no redeem here; redemption is the Injector's separate socket.

Any connection failure raises :class:`BrokerUnavailableError`, so callers fail closed:
``fill_credential`` is rejected with ``credentials_unavailable`` and the health
surface reports ``credentials: degraded`` (never a silent fallback).
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass

import wire

_MAX_FRAME = 64 * 1024
_TIMEOUT_SEC = 5.0


class BrokerError(Exception):
    """The Broker returned a typed error for a control call."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class BrokerUnavailableError(Exception):
    """The Broker control socket could not be reached or spoke malformed frames."""


@dataclass(frozen=True)
class GrantHandle:
    grant_id: str
    expires_at: str


class BrokerClient:
    def __init__(self, control_socket: str, *, timeout_sec: float = _TIMEOUT_SEC) -> None:
        self._path = control_socket
        self._timeout = timeout_sec

    # -- control methods -----------------------------------------------------

    def store(self, *, kind: str, value: str) -> str:
        """Forward a credential value to the Broker; return the opaque broker_key.
        The value is transient here — never persisted, logged, or returned again."""
        return str(self._call("store", {"kind": kind, "value": value})["broker_key"])

    def delete(self, broker_key: str) -> bool:
        return bool(self._call("delete", {"broker_key": broker_key}).get("ok"))

    def issue_grant(self, *, broker_key: str, task_id: str, runner_session_id: str,
                    origin: str, ttl_sec: int) -> GrantHandle:
        res = self._call("issue_grant", {
            "broker_key": broker_key, "task_id": task_id,
            "runner_session_id": runner_session_id, "origin": origin, "ttl_sec": ttl_sec})
        return GrantHandle(grant_id=str(res["grant_id"]), expires_at=str(res["expires_at"]))

    def revoke_grants(self, runner_session_id: str) -> int:
        v = self._call("revoke_grants", {"runner_session_id": runner_session_id}).get("revoked")
        return v if isinstance(v, int) else 0

    def health(self) -> dict[str, object]:
        """Return the Broker health dict, or raise BrokerUnavailableError if unreachable."""
        return self._call("health", {})

    def is_healthy(self) -> bool:
        try:
            res = self.health()
            return bool(res.get("ok")) and bool(res.get("store_open"))
        except (BrokerUnavailableError, BrokerError):
            return False

    # -- transport -----------------------------------------------------------

    def _call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self._timeout)
                sock.connect(self._path)
                sock.sendall(wire.encode(wire.message("request", method, params)))
                res = self._recv(sock)
        except (OSError, wire.FrameError) as exc:
            raise BrokerUnavailableError(f"broker control call {method!r} failed: {exc}") from exc
        out = res.get("params")
        if not isinstance(out, dict):
            raise BrokerUnavailableError(f"broker returned no params for {method!r}")
        if "error" in out:
            raise BrokerError(str(out["error"]))
        return out

    def _recv(self, sock: socket.socket) -> dict[str, object]:
        header = self._read_exactly(sock, 4)
        size = int.from_bytes(header, "big")
        if size <= 0 or size > _MAX_FRAME:
            raise wire.FrameError(f"frame size {size} out of bounds")
        body = self._read_exactly(sock, size)
        return wire.validate_envelope(json.loads(body.decode("utf-8")))

    @staticmethod
    def _read_exactly(sock: socket.socket, n: int) -> bytes:
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                raise wire.FrameError("connection closed mid-frame")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
