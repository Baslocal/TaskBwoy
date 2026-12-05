"""M8 Credential Broker: encrypted store (D5 secretbox), one-use grants, TOTP, and
the two-socket method boundary (control vs redemption), exercised over real UDS."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import nacl.utils
import pytest

from broker.grants import GrantTable
from broker.protocol import recv_frame, request, send_frame
from broker.server import BrokerCore, _Server
from broker.store import KEY_SIZE, CredentialStore, StoreError, new_store_key
from broker.totp import totp_code

# --------------------------------------------------------------------------- #
# Encrypted store (D5 = libsodium secretbox file)
# --------------------------------------------------------------------------- #


def test_store_create_reopen_roundtrip(tmp_path: Path) -> None:
    key = new_store_key()
    path = tmp_path / "store.sb"
    s = CredentialStore(path, key)
    s.open()
    s.store("bk1", "password", "s3cret")
    assert path.exists()
    # Reopen with the same key -> same content.
    s2 = CredentialStore(path, key)
    s2.open()
    assert s2.get("bk1") == {"kind": "password", "value": "s3cret"}
    # The on-disk bytes must not contain the plaintext value.
    assert b"s3cret" not in path.read_bytes()


def test_store_wrong_key_fails_closed_and_preserves_file(tmp_path: Path) -> None:
    key = new_store_key()
    path = tmp_path / "store.sb"
    s = CredentialStore(path, key)
    s.open()
    s.store("bk1", "username", "alice")
    before = path.read_bytes()
    with pytest.raises(StoreError):
        CredentialStore(path, new_store_key()).open()  # wrong key -> fail closed
    assert path.read_bytes() == before  # NOT replaced with an empty store
    # The original key still opens it.
    again = CredentialStore(path, key)
    again.open()
    assert again.get("bk1") == {"kind": "username", "value": "alice"}


def test_store_tamper_detected(tmp_path: Path) -> None:
    key = new_store_key()
    path = tmp_path / "store.sb"
    s = CredentialStore(path, key)
    s.open()
    s.store("bk1", "secret_text", "x")
    raw = bytearray(path.read_bytes())
    raw[-2] ^= 0x01  # flip a ciphertext bit
    path.write_bytes(bytes(raw))
    with pytest.raises(StoreError):
        CredentialStore(path, key).open()


def test_store_delete(tmp_path: Path) -> None:
    s = CredentialStore(tmp_path / "s.sb", new_store_key())
    s.open()
    s.store("bk1", "password", "p")
    assert s.delete("bk1") is True
    assert s.get("bk1") is None
    assert s.delete("bk1") is False


def test_bad_key_size_rejected(tmp_path: Path) -> None:
    with pytest.raises(StoreError):
        CredentialStore(tmp_path / "s.sb", b"tooshort")
    assert KEY_SIZE == 32


# --------------------------------------------------------------------------- #
# TOTP
# --------------------------------------------------------------------------- #


def test_totp_rfc6238_vector() -> None:
    # RFC 6238 SHA-1 test seed ("12345678901234567890" base32) at T=59 -> 94287082.
    seed = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_code(seed, now=59) == "287082"       # 6-digit truncation of 94287082
    assert totp_code(seed, now=1111111109) == "081804"


# --------------------------------------------------------------------------- #
# Grants: one-use, expiry, mismatch, revoke, TOTP-at-redeem
# --------------------------------------------------------------------------- #


def _store_with(tmp_path: Path, **creds: tuple[str, str]) -> CredentialStore:
    s = CredentialStore(tmp_path / "s.sb", new_store_key())
    s.open()
    for bk, (kind, val) in creds.items():
        s.store(bk, kind, val)
    return s


def test_grant_single_use_and_binding(tmp_path: Path) -> None:
    clock = [1000.0]
    s = _store_with(tmp_path, bk=("password", "pw"))
    g = GrantTable(s, now=lambda: clock[0])
    gid, exp = g.issue(broker_key="bk", task_id="t1", runner_session_id="rs1",
                       origin="https://x", ttl_sec=30)
    assert exp == 1030.0
    r = g.redeem(grant_id=gid, runner_session_id="rs1")
    assert r.error is None and r.value == "pw" and r.origin == "https://x"
    # Second redemption refused (one-use).
    assert g.redeem(grant_id=gid, runner_session_id="rs1").error == "consumed"


def test_grant_expiry_wrong_runner_and_unknown(tmp_path: Path) -> None:
    clock = [1000.0]
    s = _store_with(tmp_path, bk=("password", "pw"))
    g = GrantTable(s, now=lambda: clock[0])
    gid, _ = g.issue(broker_key="bk", task_id="t1", runner_session_id="rs1",
                     origin="https://x", ttl_sec=30)
    assert g.redeem(grant_id=gid, runner_session_id="rsOTHER").error == "mismatch"
    assert g.redeem(grant_id="NOPE", runner_session_id="rs1").error == "invalid"
    clock[0] = 1031.0  # past expiry
    assert g.redeem(grant_id=gid, runner_session_id="rs1").error == "expired"


def test_grant_revoke_by_session(tmp_path: Path) -> None:
    s = _store_with(tmp_path, bk=("password", "pw"))
    g = GrantTable(s)
    gid, _ = g.issue(broker_key="bk", task_id="t1", runner_session_id="rs1",
                     origin="https://x", ttl_sec=30)
    assert g.revoke_by_session("rs1") == 1
    assert g.redeem(grant_id=gid, runner_session_id="rs1").error == "consumed"


def test_grant_totp_computed_at_redeem(tmp_path: Path) -> None:
    s = _store_with(tmp_path, bk=("totp", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"))
    g = GrantTable(s)
    gid, _ = g.issue(broker_key="bk", task_id="t1", runner_session_id="rs1",
                     origin="https://x", ttl_sec=30)
    code = g.redeem(grant_id=gid, runner_session_id="rs1").value
    assert code is not None and code.isdigit() and len(code) == 6


def test_grant_deleted_credential_refused(tmp_path: Path) -> None:
    s = _store_with(tmp_path, bk=("password", "pw"))
    g = GrantTable(s)
    gid, _ = g.issue(broker_key="bk", task_id="t1", runner_session_id="rs1",
                     origin="https://x", ttl_sec=30)
    s.delete("bk")
    assert g.redeem(grant_id=gid, runner_session_id="rs1").error == "invalid"


# --------------------------------------------------------------------------- #
# Two-socket server: method boundary (control vs redemption) over real UDS
# --------------------------------------------------------------------------- #


@pytest.fixture
def broker(tmp_path: Path) -> Iterator[dict[str, str]]:
    store = CredentialStore(tmp_path / "s.sb", new_store_key())
    store.open()
    core = BrokerCore(store, GrantTable(store))
    control = _Server(str(tmp_path / "control.sock"), core, redemption=False, gid=None)
    redeem = _Server(str(tmp_path / "redeem.sock"), core, redemption=True, gid=None)
    tc = threading.Thread(target=control.serve_forever, daemon=True)
    tc.start()
    tr = threading.Thread(target=redeem.serve_forever, daemon=True)
    tr.start()
    time.sleep(0.05)
    yield {"control": str(tmp_path / "control.sock"), "redeem": str(tmp_path / "redeem.sock")}
    control.shutdown()
    redeem.shutdown()


def _call(sock_path: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        send_frame(s, request(method, params))
        return recv_frame(s)["params"]


def test_server_store_issue_redeem_flow(broker: dict[str, str]) -> None:
    bk = _call(broker["control"], "store", {"kind": "password", "value": "hunter2"})["broker_key"]
    g = _call(broker["control"], "issue_grant", {
        "broker_key": bk, "task_id": "t1", "runner_session_id": "rs1",
        "origin": "https://x", "ttl_sec": 30})
    assert "grant_id" in g and "expires_at" in g
    r = _call(broker["redeem"], "redeem", {"grant_id": g["grant_id"], "runner_session_id": "rs1"})
    assert r == {"value": "hunter2", "origin": "https://x"}
    # Single-use: second redeem refused.
    r2 = _call(broker["redeem"], "redeem", {"grant_id": g["grant_id"], "runner_session_id": "rs1"})
    assert r2 == {"error": "consumed"}
    assert _call(broker["control"], "health", {}) == {"ok": True, "store_open": True}


def test_server_socket_method_boundary(broker: dict[str, str]) -> None:
    # Injector (redeem socket) cannot invoke control methods.
    assert _call(broker["redeem"], "store",
                 {"kind": "password", "value": "x"}) == {"error": "method_not_permitted"}
    assert _call(broker["redeem"], "issue_grant",
                 {"broker_key": "b", "task_id": "t", "runner_session_id": "r",
                  "origin": "o"}) == {"error": "method_not_permitted"}
    # Coordinator (control socket) cannot redeem.
    assert _call(broker["control"], "redeem",
                 {"grant_id": "g", "runner_session_id": "r"}) == {"error": "method_not_permitted"}


def test_server_issue_for_unknown_credential_refused(broker: dict[str, str]) -> None:
    g = _call(broker["control"], "issue_grant", {
        "broker_key": "does-not-exist", "task_id": "t1", "runner_session_id": "rs1",
        "origin": "https://x", "ttl_sec": 30})
    assert g == {"error": "unknown_credential"}


def test_server_delete_then_no_value(broker: dict[str, str]) -> None:
    bk = _call(broker["control"], "store", {"kind": "username", "value": "alice"})["broker_key"]
    assert _call(broker["control"], "delete", {"broker_key": bk}) == {"ok": True}
    g = _call(broker["control"], "issue_grant", {
        "broker_key": bk, "task_id": "t1", "runner_session_id": "rs1", "origin": "https://x"})
    assert g == {"error": "unknown_credential"}  # deleted credential blocks new grants


def test_store_key_from_bytes_encodings() -> None:
    from broker.store import load_key_from_bytes
    raw = nacl.utils.random(KEY_SIZE)
    assert load_key_from_bytes(raw) == raw
    assert load_key_from_bytes(raw.hex().encode()) == raw
    import base64
    assert load_key_from_bytes(base64.b64encode(raw)) == raw
    with pytest.raises(StoreError):
        load_key_from_bytes(b"short")
