import { expect, type APIRequestContext, type Page } from '@playwright/test'

// The operator API token for the live backend under test. Supplied by the
// environment when these specs run (never hard-coded).
export const OPERATOR_TOKEN = process.env.E2E_OPERATOR_TOKEN ?? ''

export function requireToken(): void {
  expect(OPERATOR_TOKEN, 'E2E_OPERATOR_TOKEN must be set').not.toBe('')
}

// Sign in through the real Login screen so the session cookie + CSRF are set
// exactly as a browser would.
export async function login(page: Page): Promise<void> {
  requireToken()
  await page.goto('/')
  await page.getByLabel('Operator API token').fill(OPERATOR_TOKEN)
  await page.getByRole('button', { name: /sign in/i }).click()
  // The app shell appears once authenticated.
  await expect(page.getByRole('navigation', { name: 'Primary' })).toBeVisible({ timeout: 20000 })
}

// --- Authenticated API helpers ---------------------------------------------
// These use the operator Bearer token, which is CSRF-exempt (app/authmw.py), and
// go through an APIRequestContext that honors the config's baseURL + TLS settings.
// Used to stage prerequisites and to clean up so re-runs are idempotent.

function authHeaders(): Record<string, string> {
  return { Authorization: `Bearer ${OPERATOR_TOKEN}`, 'Content-Type': 'application/json' }
}

export function apiGet(ctx: APIRequestContext, path: string) {
  return ctx.get(path, { headers: authHeaders() })
}

export function apiPost(ctx: APIRequestContext, path: string, data: unknown = {}) {
  return ctx.post(path, { headers: authHeaders(), data })
}

export function apiDelete(ctx: APIRequestContext, path: string) {
  return ctx.delete(path, { headers: authHeaders() })
}

// Lift lockdown unconditionally (idempotent). CRITICAL cleanup: other work runs
// against this host, so a lockdown test must always restore the unlocked state.
export async function ensureUnlocked(ctx: APIRequestContext): Promise<void> {
  await apiPost(ctx, '/v1/system/unlock', { token: OPERATOR_TOKEN })
}

// Abort a task (idempotent-ish) to avoid leaving a created test task running and
// incurring model/runner cost. Failures are swallowed — it is best-effort cleanup.
export async function abortTaskQuietly(ctx: APIRequestContext, taskId: string): Promise<void> {
  try {
    await apiPost(ctx, `/v1/tasks/${taskId}/abort`, {})
  } catch {
    /* best-effort */
  }
}
