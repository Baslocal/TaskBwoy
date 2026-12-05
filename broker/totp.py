"""TOTP computation (RFC 6238), performed INSIDE the Broker.

The stored credential value for ``kind='totp'`` is the base32 seed. The seed never
leaves the Broker; only the current 6-digit code is produced, at redemption time.
Standard library only (``hmac``/``hashlib``/``base64``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time


class TOTPError(Exception):
    """The seed was not valid base32."""


def _decode_seed(seed_b32: str) -> bytes:
    cleaned = seed_b32.strip().replace(" ", "").upper()
    cleaned += "=" * ((8 - len(cleaned) % 8) % 8)  # pad to a multiple of 8
    try:
        return base64.b32decode(cleaned, casefold=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is a bad seed
        raise TOTPError(f"invalid TOTP seed: {type(exc).__name__}") from exc


def totp_code(seed_b32: str, *, now: float | None = None, period: int = 30,
              digits: int = 6) -> str:
    """Return the current TOTP code for ``seed_b32`` (SHA-1, 30 s, 6 digits)."""
    key = _decode_seed(seed_b32)
    counter = int((now if now is not None else time.time()) // period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** digits)).zfill(digits)
