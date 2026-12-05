import { describe, expect, it } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { Approvals } from '../screens/Approvals'
import { ConfirmProvider } from '../components/ConfirmDialog'
import { installFetchMock, jsonResponse } from './testUtils'

const TARGET_APPROVAL = {
  approval_id: 'ap1',
  task_id: 't1',
  action_id: 'act1',
  kind: 'target',
  action_type: 'request_target',
  reason: 'Discovered a reports page that must be authorized.',
  state: 'pending',
  requested_origin: 'https://example.org',
  requested_prefix: '/reports/',
  requested_at: '2026-10-12T00:00:00Z',
  expires_at: '2026-10-13T00:00:00Z',
  decided_at: null,
  decided_via: null,
}

const TASK_T1 = {
  id: 't1',
  state: 'awaiting_approval',
  state_reason: null,
  state_version: 3,
  title: 'Release notes summary',
  instructions: 'summarize',
  source_channel: 'web',
  submission_key: 'k1',
  created_at: '2026-10-12T00:00:00Z',
  updated_at: '2026-10-12T00:00:00Z',
  started_at: '2026-10-12T00:00:00Z',
  finished_at: null,
  skill_version_id: null,
  budget: {
    max_wall_sec: 600, max_model_calls: 40, max_cost_micro_usd: 1000000, max_actions: 60,
    used_model_calls: 1, used_cost_micro_usd: 1, used_actions: 0,
  },
  targets: [],
  revoked_targets: [],
  actions: [
    {
      id: 'act1', seq: 1, action_type: 'request_target', gate_decision: 'approval_required',
      gate_reason: 'request_target', status: 'awaiting_approval', target_authorization_id: null,
      observation_id: 'o1', params: { type: 'request_target', url: 'https://example.org/reports/' },
      proposed_at: '2026-10-12T00:00:01Z', finished_at: null,
    },
  ],
  observations: [
    {
      id: 'o1', url: 'https://example.com/', title: 'Example', covering_target_ref: 'tgtA',
      obs_seq: 1, action_id: null, created_at: '2026-10-12T00:00:00Z', sanitized: {},
      screenshot_url: null,
    },
    // A later observation (higher obs_seq): the card must show THIS as the current page.
    {
      id: 'o2', url: 'https://example.com/reports', title: 'Reports', covering_target_ref: 'tgtA',
      obs_seq: 2, action_id: 'act1', created_at: '2026-10-12T00:00:02Z', sanitized: {},
      screenshot_url: null,
    },
  ],
  approvals: [],
}

function renderApprovals() {
  return render(
    <MemoryRouter>
      <ConfirmProvider>
        <Approvals />
      </ConfirmProvider>
    </MemoryRouter>,
  )
}

describe('Approvals screen', () => {
  it('shows full task + action context for a pending target request, with all controls', async () => {
    installFetchMock({
      'GET /v1/approvals': () => jsonResponse({ approvals: [TARGET_APPROVAL] }),
      'GET /v1/tasks/t1': () => jsonResponse(TASK_T1),
    })
    renderApprovals()

    // Task identity + context (title + id).
    await waitFor(() => expect(screen.getByText('Release notes summary')).toBeInTheDocument())
    expect(screen.getByText('t1')).toBeInTheDocument()

    // Gate reason and expiry.
    expect(screen.getByText(/Discovered a reports page/)).toBeInTheDocument()
    expect(screen.getByText(/expires/)).toBeInTheDocument()

    // Exact origin + prefix that will be authorized.
    expect(screen.getByText('Will authorize (exact scope)')).toBeInTheDocument()
    expect(screen.getByText('https://example.org/reports/')).toBeInTheDocument()

    // Current browser page: the LATEST observation (obs_seq 2), not the earlier one.
    expect(screen.getByText('Current page')).toBeInTheDocument()
    expect(screen.getByText('https://example.com/reports')).toBeInTheDocument()
    expect(screen.queryByText('https://example.com/')).toBeNull()
    expect(screen.getByText('No screenshot available.')).toBeInTheDocument()

    // Approve, Deny, and Abort task controls all present.
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Deny' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Abort task' })).toBeInTheDocument()
  })

  it('shows the proposed action parameters for a non-target action approval', async () => {
    const actionApproval = {
      ...TARGET_APPROVAL, approval_id: 'ap2', kind: 'action', action_type: 'type',
      requested_origin: null, requested_prefix: null, action_id: 'actT',
    }
    const task = {
      ...TASK_T1,
      actions: [
        {
          id: 'actT', seq: 2, action_type: 'type', gate_decision: 'approval_required',
          gate_reason: 'type_submit_requires_approval', status: 'awaiting_approval',
          target_authorization_id: null, observation_id: 'o1',
          params: { ref: 'e5', text: 'quarterly figures', submit: true },
          proposed_at: '2026-10-12T00:00:02Z', finished_at: null,
        },
      ],
    }
    installFetchMock({
      'GET /v1/approvals': () => jsonResponse({ approvals: [actionApproval] }),
      'GET /v1/tasks/t1': () => jsonResponse(task),
    })
    renderApprovals()

    await waitFor(() =>
      expect(screen.getByText('Proposed action parameters')).toBeInTheDocument(),
    )
    // Parameters are shown (so the operator can review what will happen).
    expect(screen.getByText(/quarterly figures/)).toBeInTheDocument()
    // Not a target request → no exact-scope block.
    expect(screen.queryByText('Will authorize (exact scope)')).toBeNull()
  })

  it('approves through the real approval endpoint (cookie + CSRF via the client)', async () => {
    const fetchMock = installFetchMock({
      'GET /v1/approvals': () => jsonResponse({ approvals: [TARGET_APPROVAL] }),
      'GET /v1/tasks/t1': () => jsonResponse(TASK_T1),
      'POST /v1/approvals/ap1/approve': () =>
        jsonResponse({ approval_id: 'ap1', task_id: 't1', kind: 'target', state: 'approved' }),
    })
    renderApprovals()
    await waitFor(() => expect(screen.getByText('Release notes summary')).toBeInTheDocument())

    await userEvent.click(screen.getByRole('button', { name: 'Approve' }))

    await waitFor(() => {
      const approved = fetchMock.mock.calls.find(
        ([url, init]) =>
          String(url).includes('/v1/approvals/ap1/approve') &&
          (init as RequestInit | undefined)?.method === 'POST',
      )
      expect(approved, 'approve POST must be sent to the authoritative endpoint').toBeTruthy()
    })
  })

  it('surfaces a backend rejection for an already-decided approval (409)', async () => {
    installFetchMock({
      'GET /v1/approvals': () => jsonResponse({ approvals: [TARGET_APPROVAL] }),
      'GET /v1/tasks/t1': () => jsonResponse(TASK_T1),
      'POST /v1/approvals/ap1/approve': () =>
        jsonResponse(
          { error: { code: 'approval_not_pending', message: 'approval is not pending' } },
          409,
        ),
    })
    renderApprovals()
    await waitFor(() => expect(screen.getByText('Release notes summary')).toBeInTheDocument())

    await userEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() =>
      expect(screen.getByText('approval is not pending')).toBeInTheDocument(),
    )
  })

  it('aborts the task through the existing abort endpoint after confirmation', async () => {
    const fetchMock = installFetchMock({
      'GET /v1/approvals': () => jsonResponse({ approvals: [TARGET_APPROVAL] }),
      'GET /v1/tasks/t1': () => jsonResponse(TASK_T1),
      'POST /v1/tasks/t1/abort': () => jsonResponse(TASK_T1),
    })
    renderApprovals()
    await waitFor(() => expect(screen.getByText('Release notes summary')).toBeInTheDocument())

    // The card's Abort opens the confirm dialog; confirm there drives the abort.
    await userEvent.click(screen.getByRole('button', { name: 'Abort task' }))
    const dialog = await screen.findByRole('dialog', { name: 'Abort task' })
    await userEvent.click(within(dialog).getByRole('button', { name: 'Abort task' }))

    await waitFor(() => {
      const aborted = fetchMock.mock.calls.find(
        ([url, init]) =>
          String(url).includes('/v1/tasks/t1/abort') &&
          (init as RequestInit | undefined)?.method === 'POST',
      )
      expect(aborted, 'abort POST must hit the existing task-abort endpoint').toBeTruthy()
    })
  })
})
