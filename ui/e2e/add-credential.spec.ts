import { expect, test } from '@playwright/test'
import { apiDelete, login } from './helpers'

// Adds a disposable credential through the ingress form, asserts it appears as
// metadata (never a value), then deletes it through the UI. The afterEach deletes
// it via the API as a backstop so re-runs are idempotent and no stray credential
// is left on the host.
test.describe('add credential', () => {
  let credName: string | null = null

  test.afterEach(async ({ request }) => {
    if (credName) {
      await apiDelete(request, `/v1/credentials/${encodeURIComponent(credName)}`).catch(() => {})
      credName = null
    }
  })

  test('add and delete a credential (metadata only)', async ({ page }) => {
    await login(page)
    await page.getByRole('link', { name: 'Credentials' }).click()
    await expect(page.getByRole('heading', { level: 1, name: 'Credentials' })).toBeVisible()

    const name = `e2e-cred-${Date.now()}`
    credName = name
    const secret = 'e2e-secret-value-should-never-render'

    await page.getByLabel('Name').fill(name)
    await page.getByLabel('Kind').selectOption('password')
    await page.getByLabel('Bound origins').fill('https://example.com')
    await page.getByLabel('Value').fill(secret)
    await page.getByRole('button', { name: 'Add credential' }).click()

    // Metadata row appears; the submitted value is never rendered anywhere.
    await expect(page.getByRole('cell', { name })).toBeVisible({ timeout: 15000 })
    await expect(page.getByText(secret)).toHaveCount(0)
    // No reveal / show-value affordance exists.
    await expect(page.getByRole('button', { name: /reveal|show value|show secret/i })).toHaveCount(0)

    // Delete it through the UI (confirm dialog), then confirm the row is gone.
    const row = page.getByRole('row', { name: new RegExp(name) })
    await row.getByRole('button', { name: 'Delete' }).click()
    const confirmDialog = page.getByRole('dialog', { name: 'Delete credential' })
    await expect(confirmDialog).toBeVisible()
    await confirmDialog.getByRole('button', { name: 'Delete' }).click()

    await expect(page.getByRole('cell', { name })).toHaveCount(0, { timeout: 15000 })
    credName = null // deleted through the UI; afterEach has nothing to clean
  })
})
