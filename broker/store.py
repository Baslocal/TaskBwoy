"""Encrypted credential store (D5 = libsodium secretbox file).

The whole store is a small JSON object ``{broker_key: {"kind","value"}}`` sealed
with ``nacl.secret.SecretBox`` (XSalsa20-Poly1305 authenticated encryption) under
the Broker's unlock key. The on-disk layout is an explicitly versioned header line
followed by the base64 ciphertext, so the format can evolve without ambiguity.

Fail-closed by construction:
- a wrong key or any tamper raises (``nacl`` rejects the MAC) — the Broker then
  refuses to start rather than guessing;
- an existing-but-unreadable store is NEVER silently replaced with an empty one;
- durable writes are atomic (temp file + ``os.replace``) and never leave a plaintext
  temporary credential file.

Values are held only in this process's memory and the encrypted file. The store is
proportional to a single operator's handful of credentials — no database engine.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import tempfile
from pathlib import Path

import nacl.exceptions
import nacl.secret
import nacl.utils

_MAGIC = "taskbwoy-broker-store"
_VERSION = 1
KEY_SIZE = nacl.secret.SecretBox.KEY_SIZE  # 32


class StoreError(Exception):
    """The store could not be opened/decrypted, or a write failed. Fail closed."""


class CredentialStore:
    """An encrypted-at-rest map of ``broker_key -> {kind, value}``.

    ``value`` is the raw credential text (for ``totp`` it is the base32 seed; the
    current code is computed at redemption, never stored). The plaintext map lives
    only in memory while the Broker runs.
    """

    def __init__(self, path: str | Path, key: bytes) -> None:
        if len(key) != KEY_SIZE:
            raise StoreError(f"store key must be {KEY_SIZE} bytes, got {len(key)}")
        self._path = Path(path)
        self._box = nacl.secret.SecretBox(key)
        self._data: dict[str, dict[str, str]] = {}
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        """Load + decrypt the store, or create a fresh empty one if none exists.

        An existing file that cannot be decrypted/authenticated raises ``StoreError``
        — it is never overwritten with an empty store (that would silently destroy
        credentials and mask a wrong-key/corruption condition)."""
        if self._path.exists():
            try:
                raw = self._path.read_bytes()
                header, _, ct_b64 = raw.partition(b"\n")
                meta = json.loads(header.decode("utf-8"))
                if meta.get("magic") != _MAGIC or meta.get("v") != _VERSION:
                    raise StoreError(f"unrecognized store header: {meta!r}")
                plaintext = self._box.decrypt(base64.b64decode(ct_b64))
                loaded = json.loads(plaintext.decode("utf-8"))
                if not isinstance(loaded, dict):
                    raise StoreError("store payload is not an object")
                self._data = {str(k): dict(v) for k, v in loaded.items()}
            except (nacl.exceptions.CryptoError, ValueError, KeyError, OSError) as exc:
                # Wrong key, tampered ciphertext, or corruption. Do NOT replace it.
                raise StoreError(f"cannot open credential store: {type(exc).__name__}") from exc
        else:
            self._data = {}
            self._flush()  # create the encrypted empty store atomically
        self._open = True

    def _flush(self) -> None:
        """Encrypt + atomically replace the store file (no plaintext temp file)."""
        plaintext = json.dumps(self._data, separators=(",", ":")).encode("utf-8")
        nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
        ciphertext = self._box.encrypt(plaintext, nonce)
        header = json.dumps({"magic": _MAGIC, "v": _VERSION}, separators=(",", ":")).encode("utf-8")
        blob = header + b"\n" + base64.b64encode(ciphertext)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".store.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)  # atomic publish; never a plaintext temp
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def store(self, broker_key: str, kind: str, value: str) -> None:
        self._require_open()
        self._data[broker_key] = {"kind": kind, "value": value}
        self._flush()

    def get(self, broker_key: str) -> dict[str, str] | None:
        self._require_open()
        row = self._data.get(broker_key)
        return dict(row) if row is not None else None

    def delete(self, broker_key: str) -> bool:
        self._require_open()
        existed = self._data.pop(broker_key, None) is not None
        if existed:
            self._flush()
        return existed

    def _require_open(self) -> None:
        if not self._open:
            raise StoreError("store is not open")



def new_store_key() -> bytes:
    """A fresh 32-byte store key from the OS CSPRNG (for provisioning)."""
    return nacl.utils.random(KEY_SIZE)


def load_key_from_bytes(raw: bytes) -> bytes:
    """Interpret an unlock-key credential: 32 raw bytes, or 64 hex, or base64 of 32.

    systemd delivers the key file's bytes verbatim; accept the common encodings so
    provisioning can use whichever is convenient, and fail closed on anything else."""
    # A raw 32-byte key is used verbatim — NEVER stripped (a random byte could be a
    # whitespace value). Only the text encodings (hex / base64 from a file) are stripped.
    if len(raw) == KEY_SIZE:
        return raw
    raw = raw.strip()
    if len(raw) == KEY_SIZE:
        return raw
    try:
        if len(raw) == KEY_SIZE * 2:
            return bytes.fromhex(raw.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        pass
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) == KEY_SIZE:
            return decoded
    except Exception:  # noqa: BLE001 - any decode failure -> reject
        pass
    raise StoreError("unlock key must be 32 raw bytes, 64 hex chars, or base64 of 32 bytes")
