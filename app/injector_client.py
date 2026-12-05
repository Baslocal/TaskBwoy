"""Coordinator → per-runner Injector UDS client (M8).

A small synchronous client (called via ``asyncio.to_thread``). It connects to the
injector's per-runner socket and sends exactly one method — ``fill`` — carrying a
grant id and the element ref the executor assigned (``data-tb-ref``); the message
NEVER contains a credential value. The injector redeems the grant from the Broker,
fills via the pod-local CDP transport, and returns a typed ``filled|fill_failed``.
"""

from __future__ import annotations

import json
import socket
import time
from typing import Any

import wire

_MAX_FRAME = 8 * 1024 * 1024
_CONNECT_RETRIES = 20
_CONNECT_BACKOFF_SEC = 0.25


class InjectorUnavailableError(Exception):
    """The injector socket could not be reached or returned a malformed frame."""


class InjectorClient:
    def __init__(self, injector_socket: str, *, timeout_sec: float = 45.0) -> None:
        self._path = injector_socket
        self._timeout = timeout_sec

    def fill(self, *, grant_id: str, element: str) -> dict[str, Any]:
        """Ask the injector to fill ``element`` with the credential behind ``grant_id``.
        Returns ``{status: 'filled'|'fill_failed', error_code?: str}``."""
        try:
            with self._connect() as sock:
                sock.settimeout(self._timeout)
                sock.sendall(wire.encode(wire.message(
                    "request", "fill",
                    {"grant_id": grant_id, "element": element, "mode": "replace"})))
                res = self._recv(sock)
        except (OSError, wire.FrameError) as exc:
            raise InjectorUnavailableError(f"injector fill failed: {exc}") from exc
        out = res.get("params")
        if not isinstance(out, dict) or "status" not in out:
            raise InjectorUnavailableError("injector returned no status")
        return out

    def _connect(self) -> socket.socket:
        # The injector container may still be creating its socket; retry briefly.
        last: OSError | None = None
        for _ in range(_CONNECT_RETRIES):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(self._timeout)
                sock.connect(self._path)
                return sock
            except OSError as exc:
                last = exc
                sock.close()
                time.sleep(_CONNECT_BACKOFF_SEC)
        raise InjectorUnavailableError(f"cannot connect to injector {self._path}: {last}")

    def _recv(self, sock: socket.socket) -> dict[str, Any]:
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
