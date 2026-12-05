import { expect, test } from '@playwright/test'
import { abortTaskQuietly, apiGet, ensureUnlocked, login } from './helpers'

// Submits a task through the New Task form, asserts it appears on the board and
// that its detail page opens. The created task is aborted in afterEach so it does
// not linger (or incur runner/model cost) on the shared host.
test.describe('submit task', () => {
  let createdTaskId: string | null = null

  test.afterEach(async ({ request }) => {
    if (createdTaskId) {
      await abortTaskQuietly(request, createdTaskId)
      createdTaskId = null
    }
  })

  test('submit a task from the board', async ({ page, request }) => {
    await ensureUnlocked(request) // defensive: intake is refused under lockdown
    await login(page)
    await page.getByRole('link', { name: 'Task Board' }).click()

    const title = `E2E submit ${Date.now()}`
    await page.getByRole('button', { name: 'New Task' }).click()
    const dialog = page.getByRole('dialog', { name: 'New Task' })
    await expect(dialog).toBeVisible()
    await dialog.getByLabel('Title').fill(title)
    await dialog.getByLabel('Instructions').fill('Summarize the target page.')
    await dialog.getByLabel('Targets').fill('https://example.com/')
    await dialog.getByRole('button', { name: 'Create task' }).click()

    // The modal closes and the new task appears as a link in the board table.
    await expect(dialog).toBeHidden()
    const taskLink = page.getByRole('link', { name: title })
    await expect(taskLink).toBeVisible({ timeout: 15000 })

    // Opening it navigates to the detail page (header is the task title).
    await taskLink.click()
    await expect(page).toHaveURL(/\/tasks\/[0-9A-Za-z]+$/)
    createdTaskId = page.url().split('/tasks/')[1]
    await expect(page.getByRole('heading', { level: 1, name: title })).toBeVisible()

    // Provenance: a Web UI submission is persisted on the 'web' channel (not 'api').
    const record = (await (await apiGet(request, `/v1/tasks/${createdTaskId}`)).json()) as {
      source_channel: string
    }
    expect(record.source_channel, 'Web UI submissions use the web channel').toBe('web')
    // The detail page shows the channel too.
    await expect(page.getByText('web')).toBeVisible()
  })
})
