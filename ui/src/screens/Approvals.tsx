import { useCallback, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import type { ActionRow, Approval, ApprovalListResponse, Observation, Task } from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
import { PageHeader } from '../components/AppShell'
import { useConfirm } from '../components/ConfirmDialog'
import { EmptyState, ErrorMessage, RefreshingHint, Spinner, StateBadge } from '../components/ui'
import { formatTimestamp } from '../util/format'

export function Approvals(): ReactNode {
  const fetcher = useCallback(
    (signal: AbortSignal) =>
      api.get<ApprovalListResponse>('/v1/approvals', { state: 'pending' }, signal),
    [],
  )
  const { data, loading, refreshing, error, reload } = useAsyncData(fetcher, [])
  useSSE(useCallback(() => reload(), [reload]))

  return (
    <div className="space-y-4">
      <PageHeader title="Approvals">
        <RefreshingHint active={refreshing} />
      </PageHeader>

      {loading ? (
        <Spinner label="Loading approvals…" />
      ) : error ? (
        <ErrorMessage message={error} />
      ) : !data || data.approvals.length === 0 ? (
        <EmptyState message="No pending approvals." />
      ) : (
        <div className="space-y-3">
          {data.approvals.map((a) => (
            <ApprovalCard key={a.approval_id} approval={a} onDecided={reload} />
          ))}
        </div>
      )}
    </div>
  )
}

// Pick the observation that best represents the "current page" for the operator:
// the latest by obs_seq.
function latestObservation(task: Task | null): Observation | null {
  const obs = task?.observations ?? []
  if (obs.length === 0) return null
  return obs.reduce((a, b) => (b.obs_seq > a.obs_seq ? b : a))
}

function ApprovalCard({
  approval,
  onDecided,
}: {
  approval: Approval
  onDecided: () => void
}): ReactNode {
  const confirm = useConfirm()
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState<'approve' | 'deny' | 'abort' | null>(null)
  const [error, setError] = useState<string | null>(null)

  // Enrich from the EXISTING authenticated task-detail API (no second approval
  // subsystem): the proposed action's parameters, the current page, and the latest
  // screenshot. Best-effort — if the task cannot be read, the card still renders
  // the authoritative approval fields and the controls.
  const taskFetcher = useCallback(
    (signal: AbortSignal) =>
      api.get<Task>(`/v1/tasks/${encodeURIComponent(approval.task_id)}`, undefined, signal),
    [approval.task_id],
  )
  const { data: task } = useAsyncData(taskFetcher, [approval.task_id])

  const proposedAction: ActionRow | null =
    task?.actions?.find((a) => a.id === approval.action_id) ?? null
  const obs = latestObservation(task)
  const isTargetRequest = approval.requested_origin !== null && approval.requested_origin !== ''

  async function decide(decision: 'approve' | 'deny') {
    if (busy) return
    setBusy(decision)
    setError(null)
    const body = note.trim() ? { note: note.trim() } : {}
    try {
      await api.post(`/v1/approvals/${encodeURIComponent(approval.approval_id)}/${decision}`, body)
      onDecided()
    } catch (err) {
      // An expired/revoked/cancelled/already-decided approval returns a domain error
      // (e.g. 409 approval_not_pending). Surface it and refresh so the stale card
      // leaves the list; the backend owns atomic, exactly-once decision handling.
      setError(err instanceof ApiError ? err.message : `${decision} failed`)
      setBusy(null)
      onDecided()
    }
  }

  async function abort() {
    if (busy) return
    const ok = await confirm({
      title: 'Abort task',
      message:
        'Abort this task? The pending approval is cancelled and any running browser work is stopped. This cannot be undone.',
      confirmLabel: 'Abort task',
      danger: true,
    })
    if (!ok) return
    setBusy('abort')
    setError(null)
    try {
      await api.post(`/v1/tasks/${encodeURIComponent(approval.task_id)}/abort`, {})
      onDecided()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Abort failed')
      setBusy(null)
      onDecided()
    }
  }

  return (
    <div className="tb-card p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="rounded bg-purple-50 px-2 py-0.5 text-xs font-medium text-purple-700">
            {approval.kind}
          </span>
          {approval.action_type ? (
            <span className="text-sm font-medium text-slate-700">{approval.action_type}</span>
          ) : null}
          {task ? <StateBadge state={task.state} /> : null}
        </div>
        <span className="text-xs text-slate-400">expires {formatTimestamp(approval.expires_at)}</span>
      </div>

      {/* Task identity and context */}
      <p className="mt-2 text-sm text-slate-700">
        {task?.title ? <span className="font-medium">{task.title}</span> : null}{' '}
        <Link to={`/tasks/${approval.task_id}`} className="font-mono text-xs text-accent hover:underline">
          {approval.task_id}
        </Link>
      </p>

      {/* Gate reason */}
      <p className="mt-2 text-sm text-slate-700">{approval.reason}</p>

      {/* For a target request: the EXACT origin + prefix that will be authorized. */}
      {isTargetRequest ? (
        <div className="mt-2 rounded border border-slate-200 bg-slate-50 p-2 text-xs">
          <div className="tb-label">Will authorize (exact scope)</div>
          <div className="font-mono text-slate-700">
            {approval.requested_origin}
            {approval.requested_prefix ?? ''}
          </div>
        </div>
      ) : null}

      {/* For an action approval: the proposed action's security-significant
          parameters (from the actions table — never any credential value). */}
      {!isTargetRequest && proposedAction ? (
        <div className="mt-2">
          <div className="tb-label">Proposed action parameters</div>
          <pre className="overflow-x-auto rounded bg-slate-50 p-2 text-xs text-slate-700">
            {JSON.stringify(proposedAction.params ?? {}, null, 2)}
          </pre>
        </div>
      ) : null}

      {/* Current browser page + latest available screenshot */}
      {obs ? (
        <div className="mt-2">
          <div className="tb-label">Current page</div>
          <div className="truncate text-sm text-slate-700">{obs.title ?? '(untitled)'}</div>
          {obs.url ? (
            <div className="truncate font-mono text-xs text-slate-400">{obs.url}</div>
          ) : null}
          {obs.screenshot_url ? (
            <a
              href={`/v1/tasks/${encodeURIComponent(approval.task_id)}/observations/${encodeURIComponent(obs.id)}/screenshot`}
              target="_blank"
              rel="noreferrer"
              className="mt-2 inline-block"
            >
              <img
                src={`/v1/tasks/${encodeURIComponent(approval.task_id)}/observations/${encodeURIComponent(obs.id)}/screenshot`}
                alt={`Screenshot of ${obs.title ?? obs.url ?? 'page'}`}
                className="max-h-40 rounded border border-slate-200"
                loading="lazy"
              />
            </a>
          ) : (
            <div className="mt-1 text-xs text-slate-400">No screenshot available.</div>
          )}
        </div>
      ) : null}

      <div className="mt-3">
        <label className="tb-label" htmlFor={`note-${approval.approval_id}`}>
          Note (optional)
        </label>
        <input
          id={`note-${approval.approval_id}`}
          className="tb-input"
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </div>

      {error ? <div className="mt-2"><ErrorMessage message={error} /></div> : null}

      <div className="mt-3 flex flex-wrap gap-2">
        <button
          type="button"
          className="tb-btn-primary"
          onClick={() => void decide('approve')}
          disabled={busy !== null}
        >
          {busy === 'approve' ? 'Approving…' : 'Approve'}
        </button>
        <button
          type="button"
          className="tb-btn-secondary"
          onClick={() => void decide('deny')}
          disabled={busy !== null}
        >
          {busy === 'deny' ? 'Denying…' : 'Deny'}
        </button>
        <button
          type="button"
          className="tb-btn-danger"
          onClick={() => void abort()}
          disabled={busy !== null}
        >
          {busy === 'abort' ? 'Aborting…' : 'Abort task'}
        </button>
      </div>
    </div>
  )
}
