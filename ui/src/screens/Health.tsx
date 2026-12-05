import { useCallback, type ReactNode } from 'react'
import { api } from '../api/client'
import type { Health as HealthPayload, Subsystem } from '../api/types'
import { useStatus } from '../auth/StatusContext'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
import { PageHeader } from '../components/AppShell'
import { ErrorMessage, HealthDot, RefreshingHint, SectionCard, Spinner } from '../components/ui'
import { formatDuration, formatTimestamp } from '../util/format'

const SUBSYSTEM_ORDER = [
  'database',
  'audit_chain',
  'runners',
  'model_gateway',
  'planner',
  'credentials',
  'config',
] as const

export function Health(): ReactNode {
  const { status } = useStatus()
  const fetcher = useCallback(
    (signal: AbortSignal) => api.get<HealthPayload>('/v1/health', undefined, signal),
    [],
  )
  const { data: health, loading, refreshing, error, reload } = useAsyncData(fetcher, [])
  useSSE(useCallback(() => reload(), [reload]))

  if (loading) return <Spinner label="Loading health…" />
  if (error || !health) return <ErrorMessage message={error ?? 'Health unavailable'} />

  const subsystems = health.subsystems as unknown as Record<string, Subsystem>

  return (
    <div className="space-y-4">
      <PageHeader title="System Health">
        <RefreshingHint active={refreshing} />
      </PageHeader>

      <SectionCard title="Overall" action={<HealthDot status={health.status} />}>
        <dl className="grid grid-cols-2 gap-x-6 gap-y-2 text-sm sm:grid-cols-4">
          <Stat label="Version" value={health.version} />
          <Stat label="Uptime" value={formatDuration(health.uptime_sec)} />
          <Stat
            label="Schema"
            value={status ? String(status.schema_version) : '—'}
          />
          <Stat label="Phase" value={status?.phase ?? '—'} />
        </dl>
      </SectionCard>

      <SectionCard title="Subsystems">
        <div className="space-y-2">
          {SUBSYSTEM_ORDER.filter((k) => subsystems[k]).map((key) => {
            const sub = subsystems[key]
            const { status: subStatus, ...rest } = sub
            return (
              <div key={key} className="rounded border border-slate-200 p-3">
                <div className="flex items-center justify-between">
                  <span className="font-medium text-slate-800">{key}</span>
                  <HealthDot status={subStatus} />
                </div>
                {Object.keys(rest).length > 0 ? (
                  <pre className="mt-2 overflow-x-auto rounded bg-slate-50 p-2 text-xs text-slate-600">
                    {JSON.stringify(rest, null, 2)}
                  </pre>
                ) : null}
              </div>
            )
          })}
        </div>
      </SectionCard>

      {status ? (
        <SectionCard title="Tasks & lockdown">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <div className="tb-label">Task counts</div>
              {Object.keys(status.tasks).length === 0 ? (
                <p className="text-sm text-slate-500">No tasks.</p>
              ) : (
                <ul className="space-y-1 text-sm">
                  {Object.entries(status.tasks).map(([state, n]) => (
                    <li key={state} className="flex justify-between">
                      <span className="text-slate-600">{state}</span>
                      <span className="tabular-nums font-medium">{n}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div>
              <div className="tb-label">Lockdown</div>
              <p className="text-sm">
                {status.lockdown.active ? (
                  <span className="font-medium text-red-600">ACTIVE</span>
                ) : (
                  <span className="text-green-700">inactive</span>
                )}
              </p>
              {status.lockdown.changed_at ? (
                <p className="text-xs text-slate-400">
                  changed {formatTimestamp(status.lockdown.changed_at)}
                </p>
              ) : null}
              {status.lockdown.reason ? (
                <p className="text-xs text-slate-500">reason: {status.lockdown.reason}</p>
              ) : null}
              <p className="mt-2 text-sm text-slate-600">
                Pending approvals: {status.approvals.pending}
              </p>
            </div>
          </div>
        </SectionCard>
      ) : null}
    </div>
  )
}

function Stat({ label, value }: { label: string; value: string }): ReactNode {
  return (
    <div>
      <dt className="text-xs uppercase tracking-wide text-slate-400">{label}</dt>
      <dd className="text-slate-800">{value}</dd>
    </div>
  )
}
