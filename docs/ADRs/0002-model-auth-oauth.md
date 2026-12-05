# ADR 0002 — Offer an OAuth / subscription-based model-auth path (reduce raw-API-key blast radius)

- **Status**: PROPOSED — DEFERRED, NOT IMPLEMENTED (operator-raised 2026-10-12). Future enhancement; not in any frozen milestone.
- **Decision authority**: Operator. This amends the frozen M5 Model-Gateway auth boundary, so it requires explicit operator approval **and** a roadmap scope amendment before implementation (`CLAUDE.md § Boundaries You Must Not Violate`).

## Context

The Model Gateway (M5) authenticates to the model provider with a static console **API key** (`<provider>_api_key`, a system secret delivered via A1 systemd credentials). This is the sanctioned path for third-party/programmatic API use and works correctly.

But for TaskBwoy's primary audience — a single self-hosting operator, frequently an enthusiast — a raw API key is a dangerous default. If it leaks (pasted into a chat, committed to a repo, written to a log), the blast radius is an **uncapped pay-as-you-go bill** (potentially thousands of dollars) plus provider-side auto-revocation. This was observed first-hand during M10 staging acceptance: API keys exposed in a chat transcript were revoked by the provider within hours. A **subscription-style credential** (e.g. a $20 / $100 / $200 plan) fails safe: its cost is bounded by the plan, so an exposure is an inconvenience, not a financial disaster. The operator wants an additional authentication path so users can run TaskBwoy without carrying raw-API-key financial risk.

## Options

1. **Status quo — console API key only.** Simple, implemented, sanctioned for programmatic use. Risk: uncapped exposure blast radius, mitigated only by operator discipline (provision off-chat, rotate). Remains the default/fallback regardless of this ADR.
2. **Gateway OAuth/bearer mode (static token).** Add a per-provider auth mode so the gateway sends `Authorization: Bearer <token>` (via litellm, dropping `x-api-key`); the token is delivered as a system credential. Consumes any legitimate OAuth access token. Downside: access tokens are short-lived, so without refresh this still needs periodic manual re-provision.
3. **Gateway OAuth2 with auto-refresh.** Option 2 plus a stored refresh token + client credentials + token endpoint; the gateway mints/refreshes access tokens itself. Hands-off, no static long-lived secret at rest. Requires a **sanctioned** OAuth2 source (a registered/enterprise OAuth client, or provider-issued client credentials for API access).
4. **Subscription-based auth (the cost-capped credential the operator actually wants).** Attractive for blast radius. **Caveat:** a provider's subscription OAuth is typically a **first-party-client** credential; using it to drive a third-party application is a licensing matter for the operator to resolve against the provider's current terms. The implementation must **NOT reverse-engineer or clone the provider's first-party OAuth client** — that is circumvention of the access-control mechanism and is out of bounds for the implementation regardless of the licensing outcome. This path is viable only via a provider-sanctioned OAuth client source.

## Decision (deferred)

Plan to implement the provider-neutral gateway capability of options **(2) + (3)**: a `bearer`/OAuth auth mode with optional standard OAuth2 refresh, so TaskBwoy can consume any **legitimate** OAuth token source and operators are not forced onto raw API keys. The console API-key path remains the default and fallback. The **source** of the token (and any subscription/ToS question) is an operator-provided input; the implementation explicitly **excludes** cloning a provider's first-party OAuth client. Not implemented now; scoped as a dedicated future change with its own acceptance, because it amends the frozen Model-Gateway auth boundary.

## Implementation sketch (when promoted)

- **Config**: per-route/provider `auth = "api_key" | "bearer"` (default `api_key`), plus optional refresh settings (token endpoint, client id) for the OAuth2 path.
- **Credentials (A1)**: `<provider>_oauth_token` and/or refresh materials delivered as system credentials; never in config/logs/DB; the credential-opacity invariant is preserved.
- **Gateway**: `app/gateway.py:_complete()` sends `Authorization: Bearer` + any required provider beta header via litellm `extra_headers` and omits `api_key`; `load_model_api_keys()` is generalized to load whichever credential the selected mode needs; a small helper performs OAuth2 refresh.
- **Tests**: fake transport asserting header selection (bearer vs `x-api-key`), the refresh lifecycle, and fail-closed behavior when the required credential is absent (exit 78 parity with the current secret handling).

## Promotion rule

Requires a demonstrated sanctioned OAuth token source, an auth-boundary review (credential opacity preserved; no first-party-client cloning), explicit operator approval, and a roadmap scope amendment placing the work in a milestone. This entry creates no mandatory milestone; current deployments stay on API keys until then.
