import { describe, expect, it } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TaskDetail } from '../screens/TaskDetail'
import { ConfirmProvider } from '../components/ConfirmDialog'
import { installFetchMock, jsonResponse } from './testUtils'

// A two-cycle task: obs1 -> action1 (request_target, approved) -> obs2 -> action2.
const TASK = {
  id: 't1', state: 'running', state_reason: null, state_version: 5,
  title: 'Two cycle task', instructions: 'do', source_channel: 'web', submission_key: 'k',
  created_at: '2026-10-12T00:00:00Z', updated_at: '2026-10-12T00:00:03Z',
  started_at: '2026-10-12T00:00:00Z', finished_at: null, skill_version_id: null,
  budget: {
    max_wall_sec: 600, max_model_calls: 40, max_cost_micro_usd: 1000000, max_actions: 60,
    used_model_calls: 2, used_cost_micro_usd: 1200, used_actions: 2,
  },
  targets: [
    {
      target_ref: 'tgtA', kind: 'operator_provided', origin: 'https://example.com',
      path_prefix: '/', label: 'op', ordinal: 0, granted_at: '2026-10-12T00:00:00Z',
      revoked_at: null,
    },
  ],
  revoked_targets: [],
  observations: [
    {
      id: 'o1', url: 'https://example.com/', title: 'Home', covering_target_ref: 'tgtA',
      obs_seq: 1, action_id: null, created_at: '2026-10-12T00:00:00Z', sanitized: {},
      screenshot_url: null,
    },
    {
      id: 'o2', url: 'https://example.com/reports', title: 'Reports', covering_target_ref: 'tgtA',
      obs_seq: 2, action_id: 'a1', created_at: '2026-10-12T00:00:02Z', sanitized: {},
      screenshot_url: null,
    },
  ],
  actions: [
    {
      id: 'a1', seq: 1, action_type: 'request_target', gate_decision: 'approval_required',
      gate_reason: 'request_target', status: 'succeeded', target_authorization_id: null,
      observation_id: 'o1', params: { type: 'request_target', url: 'https://example.org/reports/' },
      proposed_at: '2026-10-12T00:00:01Z', finished_at: '2026-10-12T00:00:01Z',
    },
    {
      id: 'a2', seq: 2, action_type: 'extract', gate_decision: 'allowed', gate_reason: null,
      status: 'dispatched', target_authorization_id: 'tgtA', observation_id: 'o2',
      params: { ref: 'e9' }, proposed_at: '2026-10-12T00:00:03Z', finished_at: null,
    },
  ],
  approvals: [
    {
      approval_id: 'ap1', action_id: 'a1', kind: 'target', reason: 'needs target', state: 'approved',
      requested_origin: 'https://example.org', requested_prefix: '/reports/',
      requested_at: '2026-10-12T00:00:01Z', expires_at: '2026-10-13T00:00:00Z',
      decided_at: '2026-10-12T00:00:01Z', decided_via: 'web',
    },
  ],
  model_calls: [
    {
      id: 'm1', purpose: 'planner', route: 'default', provider: 'anthropic', model: 'x',
      outcome: 'ok', input_tokens: 10, output_tokens: 5, cost_micro_usd: 1200, latency_ms: 42,
      created_at: '2026-10-12T00:00:01Z', settled_at: '2026-10-12T00:00:01Z',
    },
  ],
  completion_checks: [],
  result: null,
}

function renderDetail() {
  installFetchMock({ 'GET /v1/tasks/t1': () => jsonResponse(TASK) })
  return render(
    <MemoryRouter initialEntries={['/tasks/t1']}>
      <ConfirmProvider>
        <Routes>
          <Route path="/tasks/:id" element={<TaskDetail />} />
        </Routes>
      </ConfirmProvider>
    </MemoryRouter>,
  )
}

function precedes(a: Element, b: Element): boolean {
  return Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
}

describe('TaskDetail loop timeline', () => {
  it('interleaves observations and actions in execution-cycle order', async () => {
    renderDetail()
    await waitFor(() => expect(screen.getByText('observation #1')).toBeInTheDocument())

    const obs1 = screen.getByText('observation #1')
    const act1 = screen.getByText('action #1 · request_target')
    const obs2 = screen.getByText('observation #2')
    const act2 = screen.getByText('action #2 · extract')

    // obs1 -> action1 -> obs2 -> action2 (NOT all observations before all actions).
    expect(precedes(obs1, act1)).toBe(true)
    expect(precedes(act1, obs2)).toBe(true)
    expect(precedes(obs2, act2)).toBe(true)
  })

  it('shows proposed action parameters, the linked approval, the gate reason, and outcome', async () => {
    renderDetail()
    await waitFor(() => expect(screen.getByText('action #1 · request_target')).toBeInTheDocument())

    // Proposed parameters of the action.
    expect(screen.getByText(/example\.org\/reports/)).toBeInTheDocument()
    // Gate reason (rendered parenthesized next to the Gate decision).
    expect(screen.getByText(/\(request_target\)/)).toBeInTheDocument()
    // The approval linked to action a1 (by action_id).
    expect(screen.getByText('approved')).toBeInTheDocument()
    expect(screen.getByText(/via web/)).toBeInTheDocument()
    // Outcomes of both actions.
    expect(screen.getByText('succeeded')).toBeInTheDocument()
    expect(screen.getByText('dispatched')).toBeInTheDocument()
  })

  it('preserves the model-call ledger', async () => {
    renderDetail()
    // 'planner' is the unique purpose cell from the model_calls projection.
    await waitFor(() => expect(screen.getByText('planner')).toBeInTheDocument())
  })
})
