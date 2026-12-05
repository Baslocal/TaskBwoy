-- 0008_credentials.sql — M8 Credentials (metadata only; values live in the Broker).
-- The Coordinator database stores credential METADATA and grant OUTCOMES only. No
-- credential plaintext, TOTP seed, password, or secret text ever enters SQLite — the
-- values live solely in the Broker's encrypted store (D5 = libsodium secretbox file).
--   * credential_refs: one row per operator credential. `broker_key` is the opaque
--     Broker store identifier (not a secret on its own); `bound_origins_json` lists
--     the origins where filling is permitted; `deleted_at` soft-deletes (a deleted
--     credential can never receive a new grant). `name` and `broker_key` are UNIQUE.
--   * credential_grants: one one-use grant per fill_credential action (action_id
--     UNIQUE — a grant is never a reason to execute twice). Durable metadata only:
--     the grant id, its binding (credential/runner session/origin), issue/expiry, and
--     the terminal outcome. Never a value.
--   * actions.credential_ref_id: links a fill_credential action to the credential it
--     used (NULL for every other action type).
-- Forward-only; no table rebuild; preserves existing data and applied checksums.

CREATE TABLE credential_refs (
  id                    TEXT PRIMARY KEY,                     -- ULID
  name                  TEXT NOT NULL UNIQUE,
  kind                  TEXT NOT NULL CHECK (kind IN ('username','password','totp','secret_text')),
  bound_origins_json    TEXT NOT NULL CHECK (json_valid(bound_origins_json)),  -- origins where fill is permitted
  broker_key            TEXT NOT NULL UNIQUE,                 -- opaque Broker identifier (not a secret)
  created_at            TEXT NOT NULL,
  deleted_at            TEXT,
  last_used_at          TEXT
);

CREATE TABLE credential_grants (
  id                  TEXT PRIMARY KEY,                       -- Broker-issued grant id (not a secret on its own)
  action_id           TEXT NOT NULL UNIQUE REFERENCES actions(id),
  credential_ref_id   TEXT NOT NULL REFERENCES credential_refs(id),
  runner_session_id   TEXT NOT NULL REFERENCES runner_sessions(id),
  target_origin       TEXT NOT NULL,
  issued_at           TEXT NOT NULL,
  expires_at          TEXT NOT NULL,
  outcome             TEXT CHECK (outcome IN ('filled','fill_failed','expired','revoked')),
  finished_at         TEXT
);
CREATE INDEX idx_credential_grants_session ON credential_grants(runner_session_id);
CREATE INDEX idx_credential_grants_outcome ON credential_grants(outcome);

-- Link a fill_credential action to the credential it used (NULL for other actions).
ALTER TABLE actions ADD COLUMN credential_ref_id TEXT REFERENCES credential_refs(id);
