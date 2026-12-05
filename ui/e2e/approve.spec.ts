import { expect, test } from '@playwright/test'
import { apiGet, apiPost, login } from './helpers'

// Approve the approval workflow through the REAL Approvals screen and backend.
//
// A pending approval cannot be created via the public API (it arises from the
// Gate during planning), so this spec runs against a DETERMINISTIC instance
// seeded by `tests/e2e_seed_approval.py` — a genuine kind='target'
// (request_target) pending approval created through the production
// `dispatch.gate_and_commit` Gate path (the same mechanism M6 uses), with no
// model call and no runner. See `ui/e2e/README-approval.md` for the exact run
// recipe. This test does NOT skip: the seeded approval must be present.
test('approve a pending approval through the UI', async ({ page, request }) => {
  // Precondition: exactly the seeded pending approval exists on this instance.
  const before = (await (await apiGet(request, '/v1/approvals?state=pending')).json()) as {
    approvals: Array<{ approval_id: string; task_id: string; kind: string }>
  }
  expect(before.approvals.length, 'seeded pending approval must exist').toBeGreaterThan(0)
  const seeded = before.approvals[0]

  // Operator logs in through the real Login screen (cookie session + CSRF).
  await login(page)
  // The Approvals nav link carries a pending-count badge, so its accessible name
  // is e.g. "Approvals1" — match by substring, not exact text.
  await page.getByRole('link', { name: /Approvals/ }).click()

  // The pending approval is visible with its correct task context.
  const card = page.locator('.tb-card').first()
  await expect(card).toBeVisible()
  await expect(card.getByText(seeded.task_id)).toBeVisible()

  // The approval surface shows sufficient decision context (docs/05 § Approvals):
  // the task title, the exact origin+prefix that will be authorized for a target
  // request, the current browser page, and Approve / Deny / Abort task controls.
  await expect(card.getByText('Release notes summary')).toBeVisible()
  await expect(card.getByText('Will authorize (exact scope)')).toBeVisible()
  await expect(card.getByText('https://example.org/reports/')).toBeVisible()
  await expect(card.getByText('https://example.com/')).toBeVisible() // current page
  await expect(card.getByRole('button', { name: 'Deny' })).toBeVisible()
  await expect(card.getByRole('button', { name: 'Abort task' })).toBeVisible()

  // Operator approves (cookie-authenticated + CSRF-protected POST, via the SPA).
  await card.getByLabel('Note (optional)').fill('approved via e2e')
  await card.getByRole('button', { name: 'Approve' }).click()

  // The decided approval leaves the pending list (SSE-driven refetch) → empty.
  await expect(page.getByText('No pending approvals.')).toBeVisible({ timeout: 15000 })

  // Authoritative backend state: the approval is no longer pending, and the
  // kind='target' settlement granted the discovered authorization (task left
  // awaiting_approval back to running).
  const after = (await (await apiGet(request, '/v1/approvals?state=pending')).json()) as {
    approvals: unknown[]
  }
  expect(after.approvals.length, 'approval must no longer be pending').toBe(0)

  const task = (await (await apiGet(request, `/v1/tasks/${seeded.task_id}`)).json()) as {
    state: string
    targets: Array<{ kind: string; origin: string }>
  }
  expect(task.state, 'task returns to running after a target approval').toBe('running')
  expect(
    task.targets.some((t) => t.kind === 'operator_approved_discovered'),
    'approving a request_target materializes an operator_approved_discovered authorization',
  ).toBe(true)

  // No duplicate decision/dispatch: re-approving the now-decided approval is
  // rejected by the backend (409 approval_not_pending).
  const dup = await apiPost(request, `/v1/approvals/${seeded.approval_id}/approve`, {})
  expect(dup.status(), 'a second approve must be rejected (no duplicate decision)').toBe(409)
})
