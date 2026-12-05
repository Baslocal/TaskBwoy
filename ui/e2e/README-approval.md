# Approval E2E — deterministic instance

`approve.spec.ts` exercises the approval workflow through the real Approvals
screen and backend. A pending approval cannot be created via the public API (it
arises from the Gate during planning), so this spec runs against a **deterministic
instance** seeded with a genuine `kind='target'` (`request_target`) approval — no
model call and no runner are needed, and the live staging database is never
touched.

The seed uses the production Gate path (`app.dispatch.gate_and_commit`, the same
mechanism the M6 tests use), not fabricated rows.

## Run

```sh
# 1. Seed a controlled DB (schema v9, operator, one pending target approval)
python tests/e2e_seed_approval.py /tmp/approval/taskbwoy.db

# 2. Start a local Coordinator serving the built SPA against that DB, with a
#    ui_session_key credential and [ui].static_dir = <repo>/ui/dist.
#      TASKBWOY_CONFIG_PATH=<cfg> CREDENTIALS_DIRECTORY=<creds> \
#        .venv/bin/python -m app        # degraded runners (no pod) is fine

# 3. Run the spec against it (operator token is the fixture's fixed value)
cd ui
E2E_BASE_URL=http://127.0.0.1:<port> \
E2E_OPERATOR_TOKEN=e2e-approval-fixture-operator-token \
  npx playwright test approve.spec.ts
```

## What it proves (real browser, real frontend + backend)

1. authenticated operator login (cookie session + CSRF);
2. the pending approval is visible on the Approvals screen with correct task context;
3. the operator clicks **Approve** → a cookie-authenticated, CSRF-protected POST;
4. the authoritative approval becomes approved (leaves the pending list);
5. M6 settlement: the `request_target` grants an `operator_approved_discovered`
   authorization and the task returns to `running`;
6. no duplicate decision: a second approve is rejected `409 approval_not_pending`.

The TLS/Caddy boundary and the five other Playwright workflows are demonstrated
separately against the live staging host over HTTPS (see the M9 handoff).
