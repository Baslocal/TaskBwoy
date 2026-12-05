"""Consequential audit: a single global, append-only, SHA-256 hash chain.

State is authoritative; the audit chain is tamper-evident evidence about
consequential events (task created, state changes, target authorized/revoked).
It is not event sourcing, and nothing is rebuilt from it.

An event is appended on the SAME connection/transaction as the state mutation it
describes: callers open a transaction via ``Database.transaction()`` and pass the
connection to ``append``. The chain hashes canonical event metadata and payload.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .clock import utcnow_iso
from .errors import AuditVerificationError

GENESIS_HASH = "0" * 64

# Actors permitted by the schema CHECK; M2 only ever uses 'operator'/'system'.
VALID_ACTORS: frozenset[str] = frozenset(
    {"operator", "system", "planner", "gate", "executor", "verifier"}
)


def _canonical(obj: Any) -> str:
    # Sorted keys, no insignificant whitespace, UTF-8, and NaN/Infinity rejected.
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _event_hash(
    prev_hash: str,
    *,
    event_id: int,
    created_at: str,
    task_id: str | None,
    event_type: str,
    actor: str,
    payload: dict[str, Any],
) -> str:
    """Authoritative hash: sha256(prev_hash_bytes || canonical_json(metadata+payload)).

    ``prev_hash`` is interpreted as a raw 32-byte digest (its hex decoded), and
    the canonical object includes the integer event ``id``.
    """
    material = _canonical(
        {
            "id": event_id,
            "created_at": created_at,
            "task_id": task_id,
            "event_type": event_type,
            "actor": actor,
            "payload": payload,
        }
    )
    return hashlib.sha256(bytes.fromhex(prev_hash) + material.encode("utf-8")).hexdigest()


def append(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    actor: str,
    payload: dict[str, Any],
    task_id: str | None = None,
) -> int:
    """Append one event within the caller's open transaction; return its id.

    The event id is derived from the authoritative chain head (so it is known
    before the hash is computed), the row is inserted with that explicit id, and
    ``audit_chain_head`` is advanced — all on ``conn`` so it commits (or rolls
    back) atomically with the state change the caller is making.
    """
    if actor not in VALID_ACTORS:
        raise ValueError(f"invalid audit actor: {actor}")
    head = conn.execute(
        "SELECT last_event_id, last_hash FROM audit_chain_head WHERE id = 1"
    ).fetchone()
    if head is None:
        last_id, prev_hash = 0, GENESIS_HASH
    else:
        last_id, prev_hash = int(head[0]), head[1]
    event_id = last_id + 1
    created_at = utcnow_iso()
    new_hash = _event_hash(
        prev_hash,
        event_id=event_id,
        created_at=created_at,
        task_id=task_id,
        event_type=event_type,
        actor=actor,
        payload=payload,
    )
    conn.execute(
        "INSERT INTO audit_events "
        "(id, created_at, task_id, event_type, actor, payload_json, prev_hash, hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, created_at, task_id, event_type, actor,
         _canonical(payload), prev_hash, new_hash),
    )
    conn.execute(
        "UPDATE audit_chain_head SET last_event_id = ?, last_hash = ? WHERE id = 1",
        (event_id, new_hash),
    )
    return event_id


class VerifyResult:
    def __init__(self, ok: bool, last_event_id: int, detail: str | None = None) -> None:
        self.ok = ok
        self.last_event_id = last_event_id
        self.detail = detail


def verify_chain(conn: sqlite3.Connection) -> VerifyResult:
    """Walk every event in id order, recomputing each hash and the running chain.

    Returns a result naming the first divergent id, if any, and confirms the
    recomputed head matches ``audit_chain_head``.
    """
    prev_hash = GENESIS_HASH
    last_id = 0
    for row in conn.execute(
        "SELECT id, created_at, task_id, event_type, actor, payload_json, prev_hash, hash "
        "FROM audit_events ORDER BY id"
    ):
        try:
            payload = json.loads(row[5])
        except json.JSONDecodeError:
            return VerifyResult(False, int(row[0]), f"event {row[0]}: payload not valid JSON")
        if row[6] != prev_hash:
            return VerifyResult(False, int(row[0]), f"event {row[0]}: prev_hash mismatch")
        expected = _event_hash(
            prev_hash,
            event_id=int(row[0]),
            created_at=row[1],
            task_id=row[2],
            event_type=row[3],
            actor=row[4],
            payload=payload,
        )
        if expected != row[7]:
            return VerifyResult(False, int(row[0]), f"event {row[0]}: hash mismatch")
        prev_hash = row[7]
        last_id = int(row[0])

    head = conn.execute(
        "SELECT last_event_id, last_hash FROM audit_chain_head WHERE id = 1"
    ).fetchone()
    if head is None:
        return VerifyResult(False, last_id, "audit_chain_head missing")
    if int(head[0]) != last_id or head[1] != prev_hash:
        return VerifyResult(False, last_id, "chain head does not match events")
    return VerifyResult(True, last_id)


def verify_or_raise(conn: sqlite3.Connection) -> int:
    result = verify_chain(conn)
    if not result.ok:
        raise AuditVerificationError(result.detail or "audit chain verification failed")
    return result.last_event_id
