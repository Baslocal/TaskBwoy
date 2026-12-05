import { useCallback, useState, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import type {
  ActionRow,
  ModelCall,
  Observation,
  Task,
  TargetAuthorization,
  TaskApproval,
} from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
import { PageHeader } from '../components/AppShell'
import { useConfirm } from '../components/ConfirmDialog'
import {
  EmptyState,
  ErrorMessage,
  RefreshingHint,
  SectionCard,
  Spinner,
  StateBadge,
} from '../components/ui'
import { elapsedSeconds, formatDuration, formatTimestamp, microUsdToUsd } from '../util/format'

export function TaskDetail(): ReactNode {
  const { id = '' } = useParams()
  const confirm = useConfirm()
  const [actionError, setActionError] = useState<string | null>(null)

  const fetcher = useCallback(
    (signal: AbortSignal) => api.get<Task>(`/v1/tasks/${encodeURIComponent(id)}`, undefined, signal),
    [id],
  )
  const { data: task, loading, refreshing, error, errorCode, reload } = useAsyncData(fetcher, [id])

  useSSE(
    useCallback(
      (hint) => {
        if (!hint.task_id || hint.task_id === id) reload()
      },
      [id, reload],
    ),
  )

  const abort = useCallback(async () => {
    const ok = await confirm({
      title: 'Abort task',
      message: 'Abort this task? Any running browser work is stopped. This cannot be undone.',
      confirmLabel: 'Abort task',
      danger: true,
    })
    if (!ok) return
    setActionError(null)
    try {
      await api.post<Task>(`/v1/tasks/${encodeURIComponent(id)}/abort`, {})
      reload()
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : 'Abort failed')
    }
  }, [confirm, id, reload])

  const revoke = useCallback(
    async (target: TargetAuthorization) => {
      const ok = await confirm({
        title: 'Revoke authorization',
        message: `Revoke access to ${target.origin}${target.path_prefix}? The task can no longer act there.`,
        confirmLabel: 'Revoke',
        danger: true,
      })
      if (!ok) return
      setActionError(null)
      try {
        await api.post(
          `/v1/tasks/${encodeURIComponent(id)}/targets/${encodeURIComponent(target.target_ref)}/revoke`,
        )
        reload()
      } catch (err) {
        setActionError(err instanceof ApiError ? err.message : 'Revoke failed')
      }
    },
    [confirm, id, reload],
  )

  if (loading) return <Spinner label="Loading task…" />
  if (errorCode === 'task_not_found') {
    return (
      <div className="space-y-4">
        <PageHeader title="Task" />
        <EmptyState message="Task not found." />
        <Link to="/tasks" className="text-sm text-accent hover:underline">
          ← Back to Task Board
        </Link>
      </div>
    )
  }
  if (error || !task) return <ErrorMessage message={error ?? 'Task unavailable'} />

  const terminal = ['completed', 'failed', 'aborted'].includes(task.state)
  const elapsed = elapsedSeconds(task.started_at, task.finished_at)

  return (
    <div className="space-y-4">
      <PageHeader title={task.title}>
        <div className="flex items-center gap-2">
          <RefreshingHint active={refreshing} />
          <button
            type="button"
            className="tb-btn-danger"
            onClick={() => void abort()}
            disabled={terminal}
          >
            Abort
          </button>
        </div>
      </PageHeader>

      <Link to="/tasks" className="text-sm text-accent hover:underline">
        ← Back to Task Board
      </Link>

      {actionError ? <ErrorMessage message={actionError} /> : null}

      <SectionCard title="Overview">
        <dl className="grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
          <Row label="State">
            <StateBadge state={task.state} />
          </Row>
          <Row label="State reason">{task.state_reason ?? '—'}</Row>
          <Row label="Channel">{task.source_channel}</Row>
          <Row label="Task id">
            <span className="font-mono text-xs">{task.id}</span>
          </Row>
          <Row label="Created">{formatTimestamp(task.created_at)}</Row>
          <Row label="Updated">{formatTimestamp(task.updated_at)}</Row>
          <Row label="Started">{formatTimestamp(task.started_at)}</Row>
          <Row label="Finished">{formatTimestamp(task.finished_at)}</Row>
          <Row label="Elapsed">{elapsed === null ? '—' : formatDuration(elapsed)}</Row>
          {task.runner ? (
            <Row label="Runner">
              {task.runner.state}
              {task.runner.pod_name ? ` (${task.runner.pod_name})` : ''}
            </Row>
          ) : null}
        </dl>
        <div className="mt-3">
          <div className="tb-label">Instructions</div>
          <p className="whitespace-pre-wrap rounded bg-slate-50 p-3 text-sm text-slate-700">
            {task.instructions}
          </p>
        </div>
      </SectionCard>

      <SectionCard title="Budget">
        <dl className="grid grid-cols-2 gap-x-6 gap-y-2 text-sm sm:grid-cols-4">
          <Row label="Cost">
            {microUsdToUsd(task.budget.used_cost_micro_usd)} / {microUsdToUsd(task.budget.max_cost_micro_usd)}
          </Row>
          <Row label="Model calls">
            {task.budget.used_model_calls} / {task.budget.max_model_calls}
          </Row>
          <Row label="Actions">
            {task.budget.used_actions} / {task.budget.max_actions}
          </Row>
          <Row label="Wall limit">{formatDuration(task.budget.max_wall_sec)}</Row>
        </dl>
      </SectionCard>

      <SectionCard title="Target authorizations">
        {task.targets.length === 0 && task.revoked_targets.length === 0 ? (
          <EmptyState message="No authorizations." />
        ) : (
          <div className="space-y-2">
            {task.targets.map((t) => (
              <TargetRow key={t.target_ref} target={t} onRevoke={() => void revoke(t)} />
            ))}
            {task.revoked_targets.map((t) => (
              <TargetRow key={t.target_ref} target={t} revoked />
            ))}
          </div>
        )}
      </SectionCard>

      <SectionCard title="Loop timeline">
        <Timeline
          observations={task.observations ?? []}
          actions={task.actions ?? []}
          approvals={task.approvals ?? []}
          taskId={task.id}
        />
      </SectionCard>

      <SectionCard title="Model calls">
        <ModelCalls calls={task.model_calls ?? []} />
      </SectionCard>

      <SectionCard title="Completion checks">
        {(task.completion_checks ?? []).length === 0 ? (
          <EmptyState message="No completion checks yet." />
        ) : (
          <ul className="space-y-2">
            {task.completion_checks!.map((c, i) => (
              <li key={i} className="rounded border border-slate-200 p-2 text-sm">
                <span
                  className={`font-medium ${
                    c.verdict === 'accepted' ? 'text-green-700' : 'text-amber-700'
                  }`}
                >
                  {c.verdict}
                </span>
                {c.reason ? <span className="text-slate-600"> — {c.reason}</span> : null}
                <span className="ml-2 text-xs text-slate-400">{formatTimestamp(c.created_at)}</span>
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      <SectionCard title="Result">
        {task.result === undefined || task.result === null ? (
          <EmptyState message="No result yet." />
        ) : (
          <pre className="overflow-x-auto rounded bg-slate-50 p-3 text-xs text-slate-700">
            {JSON.stringify(task.result, null, 2)}
          </pre>
        )}
      </SectionCard>
    </div>
  )
}

function Row({ label, children }: { label: string; children: ReactNode }): ReactNode {
  return (
    <div className="flex items-baseline gap-2">
      <dt className="w-28 shrink-0 text-xs uppercase tracking-wide text-slate-400">{label}</dt>
      <dd className="text-slate-700">{children}</dd>
    </div>
  )
}

function TargetRow({
  target,
  onRevoke,
  revoked = false,
}: {
  target: TargetAuthorization
  onRevoke?: () => void
  revoked?: boolean
}): ReactNode {
  return (
    <div
      className={`flex flex-wrap items-center justify-between gap-2 rounded border p-2 text-sm ${
        revoked ? 'border-slate-200 bg-slate-50 text-slate-400' : 'border-slate-200'
      }`}
    >
      <div className="min-w-0">
        <div className="truncate font-mono text-xs">
          {target.origin}
          {target.path_prefix}
        </div>
        <div className="text-xs text-slate-400">
          {target.kind} · {target.label}
          {revoked ? ' · revoked' : ''}
        </div>
      </div>
      {!revoked && onRevoke ? (
        <button type="button" className="tb-btn-secondary" onClick={onRevoke}>
          Revoke
        </button>
      ) : null}
    </div>
  )
}

// A single chronologically-ordered loop timeline (docs/05 § Task Detail): the
// observation the planner saw, then the action it proposed from it (parameters,
// Gate decision/reason, any approval, outcome), then the next observation that
// action produced — rather than all observations before all actions. The planner
// runs one action at a time, so timestamp order IS execution-cycle order; ties
// place the observation (a cycle's input) before the action.
type TimelineItem =
  | { kind: 'obs'; ts: string; obs: Observation }
  | { kind: 'action'; ts: string; action: ActionRow }

function buildTimeline(observations: Observation[], actions: ActionRow[]): TimelineItem[] {
  const items: TimelineItem[] = [
    ...observations.map((obs): TimelineItem => ({ kind: 'obs', ts: obs.created_at, obs })),
    ...actions.map((action): TimelineItem => ({ kind: 'action', ts: action.proposed_at, action })),
  ]
  const rank = (it: TimelineItem) => (it.kind === 'obs' ? 0 : 1)
  return items
    .map((it, i) => ({ it, i }))
    .sort((a, b) => {
      if (a.it.ts !== b.it.ts) return a.it.ts < b.it.ts ? -1 : 1
      if (rank(a.it) !== rank(b.it)) return rank(a.it) - rank(b.it)
      return a.i - b.i // stable
    })
    .map((x) => x.it)
}

function Timeline({
  observations,
  actions,
  approvals,
  taskId,
}: {
  observations: Observation[]
  actions: ActionRow[]
  approvals: TaskApproval[]
  taskId: string
}): ReactNode {
  if (observations.length === 0 && actions.length === 0) {
    return <EmptyState message="No loop activity yet." />
  }
  const timeline = buildTimeline(observations, actions)
  return (
    <div className="space-y-3">
      {timeline.map((item) =>
        item.kind === 'obs' ? (
          <ObservationItem key={`obs-${item.obs.id}`} obs={item.obs} taskId={taskId} />
        ) : (
          <ActionItem
            key={`action-${item.action.id}`}
            action={item.action}
            approvals={approvals.filter((ap) => ap.action_id === item.action.id)}
          />
        ),
      )}
    </div>
  )
}

function ObservationItem({ obs, taskId }: { obs: Observation; taskId: string }): ReactNode {
  return (
    <div className="rounded border border-slate-200 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold text-slate-500">observation #{obs.obs_seq}</span>
        <span className="text-xs text-slate-400">{formatTimestamp(obs.created_at)}</span>
      </div>
      <div className="mt-1 truncate text-sm text-slate-700">{obs.title ?? '(untitled)'}</div>
      {obs.url ? <div className="truncate font-mono text-xs text-slate-400">{obs.url}</div> : null}
      <div className="mt-1 text-xs text-slate-500">
        {obs.covering_target_ref ? (
          <span className="text-green-700">authorized</span>
        ) : (
          <span className="text-amber-700">unauthorized</span>
        )}
      </div>
      {obs.screenshot_url ? (
        <a
          href={`/v1/tasks/${encodeURIComponent(taskId)}/observations/${encodeURIComponent(obs.id)}/screenshot`}
          target="_blank"
          rel="noreferrer"
          className="mt-2 inline-block"
        >
          <img
            src={`/v1/tasks/${encodeURIComponent(taskId)}/observations/${encodeURIComponent(obs.id)}/screenshot`}
            alt={`Screenshot of ${obs.title ?? obs.url ?? 'page'}`}
            className="max-h-40 rounded border border-slate-200"
            loading="lazy"
          />
        </a>
      ) : null}
    </div>
  )
}

function ActionItem({
  action,
  approvals,
}: {
  action: ActionRow
  approvals: TaskApproval[]
}): ReactNode {
  const hasParams =
    action.params !== null &&
    action.params !== undefined &&
    !(typeof action.params === 'object' && Object.keys(action.params as object).length === 0)
  return (
    <div className="rounded border border-slate-200 bg-slate-50 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold text-slate-500">
          action #{action.seq} · {action.action_type}
        </span>
        <span className="text-xs text-slate-400">{formatTimestamp(action.proposed_at)}</span>
      </div>

      {/* Proposed action parameters (never any credential value — not stored). */}
      {hasParams ? (
        <pre className="mt-2 overflow-x-auto rounded bg-white p-2 text-xs text-slate-700">
          {JSON.stringify(action.params, null, 2)}
        </pre>
      ) : null}

      {/* Gate decision + reason */}
      <div className="mt-1 text-xs">
        <span className="text-slate-500">gate: </span>
        <span
          className={
            action.gate_decision === 'allowed'
              ? 'text-green-700'
              : action.gate_decision === 'rejected'
                ? 'text-red-700'
                : 'text-amber-700'
          }
        >
          {action.gate_decision ?? '—'}
        </span>
        {action.gate_reason ? <span className="text-slate-500"> ({action.gate_reason})</span> : null}
      </div>

      {/* Associated approval(s), where applicable */}
      {approvals.map((ap) => (
        <div key={ap.approval_id} className="mt-1 text-xs">
          <span className="text-slate-500">approval: </span>
          <span
            className={
              ap.state === 'approved'
                ? 'text-green-700'
                : ap.state === 'denied' || ap.state === 'expired'
                  ? 'text-red-700'
                  : 'text-amber-700'
            }
          >
            {ap.state}
          </span>
          {ap.decided_via ? <span className="text-slate-500"> via {ap.decided_via}</span> : null}
        </div>
      ))}

      {/* Outcome */}
      <div className="mt-1 text-xs">
        <span className="text-slate-500">outcome: </span>
        <span className="text-slate-700">{action.status}</span>
        {action.finished_at ? (
          <span className="ml-2 text-slate-400">{formatTimestamp(action.finished_at)}</span>
        ) : null}
      </div>
    </div>
  )
}

function ModelCalls({ calls }: { calls: ModelCall[] }): ReactNode {
  if (calls.length === 0) return <EmptyState message="No model calls yet." />
  return (
    <div className="overflow-x-auto">
      <table className="min-w-full divide-y divide-slate-200 text-sm">
        <thead>
          <tr>
            <th className="tb-th">Purpose</th>
            <th className="tb-th">Route</th>
            <th className="tb-th">Model</th>
            <th className="tb-th">Tokens</th>
            <th className="tb-th">Cost</th>
            <th className="tb-th">Latency</th>
            <th className="tb-th">Outcome</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {calls.map((c) => (
            <tr key={c.id}>
              <td className="tb-td">{c.purpose}</td>
              <td className="tb-td">{c.route ?? '—'}</td>
              <td className="tb-td">
                {c.provider ? `${c.provider}/` : ''}
                {c.model ?? '—'}
              </td>
              <td className="tb-td tabular-nums">
                {c.input_tokens ?? 0} / {c.output_tokens ?? 0}
              </td>
              <td className="tb-td tabular-nums">{microUsdToUsd(c.cost_micro_usd)}</td>
              <td className="tb-td tabular-nums">{c.latency_ms ?? '—'} ms</td>
              <td className="tb-td">{c.outcome}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
