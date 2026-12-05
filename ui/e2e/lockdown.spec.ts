import { expect, test } from '@playwright/test'
import { ensureUnlocked, login, OPERATOR_TOKEN } from './helpers'

// Engages lockdown (with a reason) through the UI, asserts the banner/state, then
// lifts it via the token re-entry field.
//
// CRITICAL: the afterEach unlocks the host unconditionally through the API so that
// a failure mid-test can never leave the shared host locked for other work.
test.describe('lockdown', () => {
  test.afterEach(async ({ request }) => {
    await ensureUnlocked(request)
  })

  test('engage and lift lockdown', async ({ page, request }) => {
    // Start from a known-unlocked state so the engage control is present.
    await ensureUnlocked(request)

    await login(page)
    await page.getByRole('link', { name: 'Lockdown' }).click()
    await expect(page.getByRole('heading', { level: 1, name: 'Lockdown' })).toBeVisible()

    // Engage: page button opens the in-app confirm dialog; confirm inside it.
    await page.getByRole('button', { name: 'Engage lockdown' }).click()
    const confirmDialog = page.getByRole('dialog')
    await expect(confirmDialog).toBeVisible()
    await confirmDialog.getByRole('button', { name: 'Engage lockdown' }).click()

    // The global lockdown banner reflects the active state.
    await expect(page.getByText(/Lockdown is ACTIVE/i).first()).toBeVisible({ timeout: 15000 })

    // Unlock requires re-entering the operator token even while signed in.
    await page.getByLabel('Operator API token').fill(OPERATOR_TOKEN)
    await page.getByRole('button', { name: 'Unlock' }).click()

    await expect(page.getByText('Lockdown is inactive')).toBeVisible({ timeout: 15000 })
  })
})
