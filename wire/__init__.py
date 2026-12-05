"""Shared Coordinator↔runner wire protocol (standard library only).

A frame is a 4-byte big-endian unsigned length followed by that many bytes of
UTF-8 JSON. The length is checked against a cap BEFORE the body is read. The
JSON is the frozen envelope::

    {"v": 1, "id": "<ulid>", "kind": "request|response|event", "method": "...",
     "params": {}, "ts": "...Z"}

``read_frame`` fully validates the envelope (version, id shape, kind, method,
params) and fails closed otherwise. Imported by both the Coordinator and the
runner image entrypoint, so it depends only on the standard library.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import UTC, datetime
from typing import Any

PROTOCOL_VERSION = 1
KINDS = frozenset({"request", "response", "event"})
_ENVELOPE_KEYS = frozenset({"v", "id", "kind", "method", "params", "ts"})
# UTC millisecond timestamp, e.g. 2026-10-07T12:34:56.789Z (matches now_ts()).
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_LEN = 4
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD_SET = frozenset(_CROCKFORD)


class FrameError(Exception):
    """A frame was malformed, oversized, truncated, or failed envelope validation."""


def now_ts() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def new_id() -> str:
    """A 26-character ULID message id (self-contained; no app dependency)."""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    chars = ["0"] * 26
    for i in range(25, -1, -1):
        chars[i] = _CROCKFORD[value & 0x1F]
        value >>= 5
    return "".join(chars)


def is_ulid(value: object) -> bool:
    return isinstance(value, str) and len(value) == 26 and all(c in _CROCKFORD_SET for c in value)


def message(
    kind: str, method: str, params: dict[str, Any] | None = None, msg_id: str | None = None
) -> dict[str, Any]:
    """Build a frozen envelope. ``msg_id`` lets a response reuse a request's id."""
    return {
        "v": PROTOCOL_VERSION,
        "id": msg_id or new_id(),
        "kind": kind,
        "method": method,
        "params": params or {},
        "ts": now_ts(),
    }


def validate_envelope(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise FrameError("frame is not an object")
    extra = set(obj) - _ENVELOPE_KEYS
    if extra:
        raise FrameError(f"unexpected envelope keys: {sorted(extra)}")
    if obj.get("v") != PROTOCOL_VERSION:
        raise FrameError(f"unsupported protocol version: {obj.get('v')!r}")
    if not is_ulid(obj.get("id")):
        raise FrameError("invalid message id")
    if obj.get("kind") not in KINDS:
        raise FrameError(f"invalid kind: {obj.get('kind')!r}")
    method = obj.get("method")
    if not isinstance(method, str) or not method:
        raise FrameError("missing method")
    if not isinstance(obj.get("params"), dict):
        raise FrameError("params must be an object")
    ts = obj.get("ts")
    if not isinstance(ts, str) or not _TS_RE.match(ts):
        raise FrameError("missing or malformed ts")
    return obj


def encode(msg: dict[str, Any]) -> bytes:
    body = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return len(body).to_bytes(_LEN, "big") + body


async def read_frame(reader: asyncio.StreamReader, max_bytes: int) -> dict[str, Any]:
    """Read and fully validate one frame. Raises ``FrameError`` on any problem;
    lets EOF (``IncompleteReadError``) propagate as a closed connection."""
    header = await reader.readexactly(_LEN)
    size = int.from_bytes(header, "big")
    if size <= 0 or size > max_bytes:
        raise FrameError(f"frame size {size} out of bounds (max {max_bytes})")
    body = await reader.readexactly(size)
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FrameError(f"invalid frame JSON: {exc}") from exc
    return validate_envelope(obj)
