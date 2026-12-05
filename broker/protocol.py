"""Synchronous length-prefixed JSON framing for the Broker's UDS sockets.

Reuses the shared ``wire`` envelope (``{v,id,kind,method,params,ts}``) and its
4-byte-big-endian length prefix, so the Broker speaks the same frame format as the
Coordinator↔runner channel — but synchronously (the Broker and its clients are
simple blocking processes). Frames are bounded and validated before use.
"""

from __future__ import annotations

import socket
from typing import Any

import wire

MAX_FRAME_BYTES = 64 * 1024  # a credential value is small; keep frames tightly bounded
# Caps on individual fields (fail closed on anything larger).
MAX_VALUE_LEN = 8 * 1024
MAX_STR_LEN = 2048


class ProtocolError(Exception):
    """A frame was malformed, oversized, or carried invalid parameters."""


def send_frame(sock: socket.socket, msg: dict[str, Any]) -> None:
    sock.sendall(wire.encode(msg))


def recv_frame(sock: socket.socket, max_bytes: int = MAX_FRAME_BYTES) -> dict[str, Any]:
    header = _read_exactly(sock, 4)
    size = int.from_bytes(header, "big")
    if size <= 0 or size > max_bytes:
        raise ProtocolError(f"frame size {size} out of bounds (max {max_bytes})")
    body = _read_exactly(sock, size)
    try:
        import json
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(f"invalid frame JSON: {exc}") from exc
    try:
        return wire.validate_envelope(obj)
    except wire.FrameError as exc:
        raise ProtocolError(str(exc)) from exc


def _read_exactly(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ProtocolError("connection closed mid-frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return wire.message("request", method, params)


def response(req_id: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return wire.message("response", method, params, msg_id=req_id)


def req_str(params: dict[str, Any], key: str, *, max_len: int = MAX_STR_LEN) -> str:
    v = params.get(key)
    if not isinstance(v, str) or not v or len(v) > max_len:
        raise ProtocolError(f"missing or invalid string param {key!r}")
    return v


def req_int(params: dict[str, Any], key: str, *, lo: int = 1, hi: int = 10_000) -> int:
    v = params.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not (lo <= v <= hi):
        raise ProtocolError(f"missing or invalid int param {key!r}")
    return v
