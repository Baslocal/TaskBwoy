import { defineConfig, devices } from '@playwright/test'

// E2E against a LIVE backend in a later phase. No webServer is started here: the
// Coordinator (serving the built SPA) must already be running and reachable at
// E2E_BASE_URL. These specs are authored now and executed later.
const baseURL = process.env.E2E_BASE_URL ?? 'http://127.0.0.1:41245'

export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers: 1,
  // A live backend over TLS (real runner spawns, model gateway) is slower than a
  // local mock, so give each test and each assertion generous headroom.
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  use: {
    baseURL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    // Accept Caddy's internal-CA certificate when the acceptance runner does not
    // trust that CA (operator devices install the root; CI/acceptance opt in here).
    ignoreHTTPSErrors: process.env.E2E_INSECURE_TLS === '1',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
})
