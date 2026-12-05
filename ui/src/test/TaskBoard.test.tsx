import { describe, expect, it } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import type { Status } from '../api/types'
import { TaskBoard } from '../screens/TaskBoard'
import { StatusProvider } from '../auth/StatusContext'
import { installFetchMock, jsonResponse } from './testUtils'

function status(overrides: Partial<Status> = {}): Status {
  return {
    version: '9.0.0', uptime_sec: 10, service_run_id: 'r', schema_version: 9, phase: 'running',
    previous_run_unclean: false, previous_run_id: null, audit_ok: true,
    lockdown: { active: false, changed_at: null, reason: null },
    integrations: {
      model_routes: { status: 'healthy', routes: {} },
      telegram: { status: 'unconfigured' }, webhook: { status: 'unconfigured' },
    },
    tasks: {}, approvals: { pending: 0 },
    runners: { available: true, active: 1, spawn_allowed: true },
    ...overrides,
  }
}

function task(overrides: Record<string, unknown>) {
  return {
    id: 'x', state: 'queued', state_reason: null, state_version: 0, title: 'T', instructions: 'i',
    source_channel: 'web', submission_key: 'k', created_at: '2026-10-12T00:00:00Z',
    updated_at: '2026-10-12T00:00:00Z', started_at: null, finished_at: null, skill_version_id: null,
    budget: {
      max_wall_sec: 600, max_model_calls: 40, max_cost_micro_usd: 1000000, max_actions: 60,
      used_model_calls: 0, used_cost_micro_usd: 0, used_actions: 0,
    },
    targets: [], revoked_targets: [],
    ...overrides,
  }
}

function renderBoard(opts: {
  tasks?: Record<string, unknown>[]
  status?: Status
  onList?: (url: string) => void
}) {
  installFetchMock({
    'GET /v1/tasks': (url: string) => {
      opts.onList?.(url)
      return jsonResponse({ tasks: opts.tasks ?? [] })
    },
    'GET /v1/skills': () =>
      jsonResponse({ skills: [{ name: 'web_summarize', enabled: true, active_version: '1', active_version_id: 'v1', versions: [] }] }),
    'GET /v1/status': () => jsonResponse(opts.status ?? status()),
    'POST /v1/tasks': (_url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body)) as { source_channel: string }
      ;(renderBoard as unknown as { lastBody?: unknown }).lastBody = body
      return jsonResponse(task({ id: 'new1', title: 'created' }), 201)
    },
  })
  return render(
    <MemoryRouter>
      <StatusProvider>
        <TaskBoard />
      </StatusProvider>
    </MemoryRouter>,
  )
}

describe('TaskBoard screen', () => {
  it('renders the documented filters: state, channel, skill, date', async () => {
    renderBoard({})
    await waitFor(() => expect(screen.getByLabelText('State')).toBeInTheDocument())
    expect(screen.getByLabelText('Channel')).toBeInTheDocument()
    expect(screen.getByLabelText('Skill')).toBeInTheDocument()
    expect(screen.getByLabelText('Created on/after')).toBeInTheDocument()
    // The skill options come from /v1/skills.
    await waitFor(() =>
      expect(within(screen.getByLabelText('Skill')).getByText('web_summarize')).toBeInTheDocument(),
    )
  })

  it('filters are applied server-side (sent as query params)', async () => {
    const seen: string[] = []
    renderBoard({ onList: (url) => seen.push(url) })
    await waitFor(() => expect(screen.getByLabelText('Channel')).toBeInTheDocument())

    await userEvent.selectOptions(screen.getByLabelText('Channel'), 'web')
    await waitFor(() => expect(seen.some((u) => u.includes('channel=web'))).toBe(true))
  })

  it('shows a running task current page origin and that automation owns the browser', async () => {
    renderBoard({
      tasks: [task({ id: 'r1', title: 'Running', state: 'running', started_at: '2026-10-12T00:00:00Z', current_origin: 'https://example.com' })],
    })
    await waitFor(() => expect(screen.getByText('Running')).toBeInTheDocument())
    expect(screen.getByText('https://example.com')).toBeInTheDocument()
    expect(screen.getByText('automation')).toBeInTheDocument()
  })

  it('shows a queued task waiting reason derived from status (lockdown)', async () => {
    renderBoard({
      tasks: [task({ id: 'q1', title: 'Queued', state: 'queued' })],
      status: status({ lockdown: { active: true, changed_at: null, reason: 'stop' } }),
    })
    await waitFor(() => expect(screen.getByText('Queued')).toBeInTheDocument())
    await waitFor(() => expect(screen.getByText(/waiting — lockdown/)).toBeInTheDocument())
  })

  it('shows host pressure as the waiting reason when spawns are refused', async () => {
    renderBoard({
      tasks: [task({ id: 'q1', title: 'Queued', state: 'queued' })],
      status: status({ runners: { available: true, active: 1, spawn_allowed: false } }),
    })
    await waitFor(() => expect(screen.getByText(/waiting — host pressure/)).toBeInTheDocument())
  })

  it('submits a new task on the web channel (source_channel = web)', async () => {
    renderBoard({})
    await waitFor(() => expect(screen.getByRole('button', { name: 'New Task' })).toBeInTheDocument())
    await userEvent.click(screen.getByRole('button', { name: 'New Task' }))

    const dialog = await screen.findByRole('dialog', { name: 'New Task' })
    await userEvent.type(within(dialog).getByLabelText('Title'), 'My task')
    await userEvent.type(within(dialog).getByLabelText('Instructions'), 'do a thing')
    await userEvent.click(within(dialog).getByRole('button', { name: 'Create task' }))

    await waitFor(() => {
      const body = (renderBoard as unknown as { lastBody?: { source_channel: string } }).lastBody
      expect(body?.source_channel).toBe('web')
    })
  })
})
