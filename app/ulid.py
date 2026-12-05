"""Minimal ULID generation.

Per ``docs/03_DATA_AND_CONTRACTS.md``, IDs are ULIDs: a 48-bit millisecond
timestamp followed by 80 bits of randomness, Crockford-base32 encoded to 26
characters, lexicographically sortable by creation time. M1 needs only
generation, so only generation is implemented.
"""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TIME_BITS = 48
_RANDOM_BITS = 80
_ULID_LEN = 26


def new_ulid(ts_ms: int | None = None) -> str:
    """Return a new 26-character ULID string.

    ``ts_ms`` overrides the timestamp (milliseconds since the Unix epoch); it
    exists for deterministic tests.
    """
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    if ts_ms < 0 or ts_ms >= (1 << _TIME_BITS):
        raise ValueError("timestamp out of ULID range")
    value = (ts_ms << _RANDOM_BITS) | int.from_bytes(os.urandom(_RANDOM_BITS // 8), "big")
    chars = ["0"] * _ULID_LEN
    for i in range(_ULID_LEN - 1, -1, -1):
        chars[i] = _CROCKFORD[value & 0x1F]
        value >>= 5
    return "".join(chars)
