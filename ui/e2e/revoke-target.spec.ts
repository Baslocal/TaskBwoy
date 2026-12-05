import { expect, test } from '@playwright/test'
import { abortTaskQuietly, ensureUnlocked, login } from './helpers'

// Submits a task WITH an operator-provided target, opens its detail, revokes that
// target through the in-app confirm dialog, and asserts it moves to the revoked set.
test.describe('revoke target', () => {
  let createdTaskId: string | null = null

  test.afterEach(async ({ request }) => {
    if (createdTaskId) {
      await abortTaskQuietly(request, createdTaskId)
      createdTaskId = null
    }
  })

  test('revoke a target authorization', async ({ page, request }) => {
    await ensureUnlocked(request)
    await login(page)
    await page.getByRole('link', { name: 'Task Board' }).click()

    const title = `E2E revoke ${Date.now()}`
    await page.getByRole('button', { name: 'New Task' }).click()
    const dialog = page.getByRole('dialog', { name: 'New Task' })
    await expect(dialog).toBeVisible()
    await dialog.getByLabel('Title').fill(title)
    await dialog.getByLabel('Instructions').fill('Visit the target.')
    await dialog.getByLabel('Targets').fill('https://example.com/')
    await dialog.getByRole('button', { name: 'Create task' }).click()
    await expect(dialog).toBeHidden()

    const taskLink = page.getByRole('link', { name: title })
    await expect(taskLink).toBeVisible({ timeout: 15000 })
    await taskLink.click()
    createdTaskId = page.url().split('/tasks/')[1]

    const targetsCard = page
      .locator('section', { has: page.getByRole('heading', { name: 'Target authorizations' }) })
    await expect(targetsCard).toBeVisible()

    // Revoke the first (operator-provided) authorization; confirm in the dialog.
    await targetsCard.getByRole('button', { name: 'Revoke' }).first().click()
    const confirmDialog = page.getByRole('dialog', { name: 'Revoke authorization' })
    await expect(confirmDialog).toBeVisible()
    await confirmDialog.getByRole('button', { name: 'Revoke' }).click()

    // The authorization now appears in the revoked set.
    await expect(targetsCard.getByText(/revoked/i).first()).toBeVisible({ timeout: 15000 })
  })
})
