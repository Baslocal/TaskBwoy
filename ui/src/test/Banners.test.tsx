import { describe, expect, it } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { Status } from '../api/types'
import { StatusProvider } from '../auth/StatusContext'
import { Banners } from '../components/Banners'
import { installFetchMock, jsonResponse } from './testUtils'

function makeStatus(overrides: Partial<Status>): Status {
  return {
    version: '9.0.0',
    uptime_sec: 10,
    service_run_id: 'run-1',
    schema_version: 9,
    phase: 'running',
    previous_run_unclean: false,
    previous_run_id: null,
    audit_ok: true,
    lockdown: { active: false, changed_at: null, reason: null },
    integrations: {
      model_routes: { status: 'healthy', routes: {} },
      telegram: { status: 'unconfigured' },
      webhook: { status: 'unconfigured' },
    },
    tasks: {},
    approvals: { pending: 0 },
    runners: { available: true, active: 0, spawn_allowed: true },
    ...overrides,
  }
}

function renderBanners(status: Status) {
  installFetchMock({ 'GET /v1/status': () => jsonResponse(status) })
  return render(
    <MemoryRouter>
      <StatusProvider>
        <Banners />
      </StatusProvider>
    </MemoryRouter>,
  )
}

describe('Banners', () => {
  it('renders the lockdown banner when status.lockdown.active', async () => {
    renderBanners(
      makeStatus({ lockdown: { active: true, changed_at: null, reason: 'manual stop' } }),
    )
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/Lockdown is ACTIVE/i))
    expect(screen.getByText(/manual stop/)).toBeInTheDocument()
  })

  it('renders a pending-approvals banner when approvals are pending', async () => {
    renderBanners(makeStatus({ approvals: { pending: 3 } }))
    await waitFor(() => expect(screen.getByText(/3 approvals pending/i)).toBeInTheDocument())
  })

  it('renders nothing when calm', async () => {
    const { container } = renderBanners(makeStatus({}))
    // Wait for the status fetch to settle, then assert no banner content.
    await waitFor(() => expect(container.querySelector('[role=alert]')).toBeNull())
    expect(screen.queryByText(/Lockdown is ACTIVE/i)).toBeNull()
    expect(screen.queryByText(/pending/i)).toBeNull()
  })
})
