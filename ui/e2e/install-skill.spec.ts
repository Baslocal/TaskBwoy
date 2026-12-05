import { expect, test } from '@playwright/test'
import { login } from './helpers'

// The example skill `web_summarize` v0.2.0 is already installed on the host. We
// stage its EXACT manifest, which canonicalizes to the same sha256 — so confirm is
// idempotent (no new version row) and activate is a no-op. This exercises the full
// stage -> confirm -> activate UI flow while leaving NO stray skill behind and
// staying idempotent across re-runs.
const MANIFEST = `name: web_summarize
version: 0.2.0
description: Summarize a web page's main content.
targets:
  - { label: "Example domain", origin: "https://example.com", path_prefix: "/" }
routes:
  planner: default
  verifier: verify
approval:
  raise:
    action_types: [download]
    origins: ["https://example.com"]
budget:
  max_wall_sec: 300
  max_cost_micro_usd: 500000
result:
  required_fields: [summary]
`

test('install a skill: stage, confirm, activate', async ({ page }) => {
  await login(page)
  await page.getByRole('link', { name: 'Skills' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Skills' })).toBeVisible()

  // Stage the manifest.
  await page.getByLabel('Manifest (YAML)').fill(MANIFEST)
  await page.getByRole('button', { name: 'Stage', exact: true }).click()

  // The staged panel shows the identity and a diff against the active version.
  await expect(page.getByText(/Staged/)).toBeVisible({ timeout: 15000 })
  await expect(page.getByText('Diff vs active')).toBeVisible()

  // Confirm + activate.
  await page.getByRole('button', { name: 'Confirm & activate' }).click()
  await expect(
    page.getByText('Installed and activated web_summarize 0.2.0.'),
  ).toBeVisible({ timeout: 15000 })

  // The skill is listed as active at that version.
  await expect(page.getByText('web_summarize').first()).toBeVisible()
  await expect(page.getByText(/active: 0\.2\.0/).first()).toBeVisible()
})
