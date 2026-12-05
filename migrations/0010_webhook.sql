-- 0010_webhook.sql — M10 Telegram & Webhook.
-- Replay protection for the signed iOS Shortcut webhook (POST /v1/webhook/shortcut).
-- The nonce is ALSO the task submission_key (docs/05 § Webhook), so a replayed nonce
-- cannot create a duplicate task; this table makes a replay an explicit, specific
-- rejection and is written in the SAME transaction as the task it admits — atomic, so
-- a failed task creation leaves no accepted nonce (and no accepted nonce lacks its
-- task). Rows are pruned after the replay window (the ±timestamp skew), so the table
-- stays bounded; pruning is safe because a replay with the original (now-stale) ts is
-- rejected by the timestamp window and a forged-ts replay cannot carry a valid HMAC.
--
-- Telegram operator enrollment reuses operators.telegram_user_id (added by 0009,
-- "set in M10") and Telegram approval decisions reuse approvals.decided_via='telegram'
-- (already permitted by the 0006 CHECK) — so M10 adds NO column to those tables.

CREATE TABLE webhook_nonces (
  nonce        TEXT PRIMARY KEY,
  received_at  TEXT NOT NULL                     -- pruned after the replay window
);

CREATE INDEX idx_webhook_nonces_received ON webhook_nonces(received_at);
