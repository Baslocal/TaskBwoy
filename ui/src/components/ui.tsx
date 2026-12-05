import type { ReactNode } from 'react'

export function Spinner({ label = 'Loading…' }: { label?: string }): ReactNode {
  return (
    <div className="flex items-center gap-2 py-8 text-sm text-slate-500" role="status">
      <span
        className="h-4 w-4 animate-spin rounded-full border-2 border-slate-300 border-t-accent"
        aria-hidden="true"
      />
      <span>{label}</span>
    </div>
  )
}

export function ErrorMessage({ message }: { message: string }): ReactNode {
  return (
    <div
      role="alert"
      className="rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700"
    >
      {message}
    </div>
  )
}

export function EmptyState({ message }: { message: string }): ReactNode {
  return (
    <div className="rounded border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-sm text-slate-500">
      {message}
    </div>
  )
}

export function RefreshingHint({ active }: { active: boolean }): ReactNode {
  if (!active) return null
  return (
    <span className="ml-2 inline-flex items-center gap-1 text-xs text-slate-400" aria-live="polite">
      <span className="h-2 w-2 animate-pulse rounded-full bg-accent" aria-hidden="true" />
      refreshing…
    </span>
  )
}

const STATE_STYLES: Record<string, string> = {
  queued: 'bg-slate-100 text-slate-700 border-slate-200',
  starting: 'bg-amber-50 text-amber-700 border-amber-200',
  running: 'bg-blue-50 text-blue-700 border-blue-200',
  awaiting_approval: 'bg-purple-50 text-purple-700 border-purple-200',
  operator_control: 'bg-indigo-50 text-indigo-700 border-indigo-200',
  completed: 'bg-green-50 text-green-700 border-green-200',
  failed: 'bg-red-50 text-red-700 border-red-200',
  aborted: 'bg-slate-100 text-slate-500 border-slate-200',
}

export function StateBadge({ state }: { state: string }): ReactNode {
  const cls = STATE_STYLES[state] ?? 'bg-slate-100 text-slate-700 border-slate-200'
  return (
    <span
      className={`inline-block rounded-full border px-2 py-0.5 text-xs font-medium ${cls}`}
    >
      {state}
    </span>
  )
}

const HEALTH_COLORS: Record<string, string> = {
  healthy: 'bg-green-500',
  starting: 'bg-amber-400',
  degraded: 'bg-amber-500',
  stopping: 'bg-amber-500',
  unconfigured: 'bg-slate-300',
  unhealthy: 'bg-red-500',
}

export function HealthDot({ status }: { status: string }): ReactNode {
  const color = HEALTH_COLORS[status] ?? 'bg-slate-400'
  return (
    <span className="inline-flex items-center gap-1.5">
      <span className={`h-2.5 w-2.5 rounded-full ${color}`} aria-hidden="true" />
      <span className="text-sm text-slate-700">{status}</span>
    </span>
  )
}

export function Field({
  label,
  htmlFor,
  children,
  hint,
}: {
  label: string
  htmlFor: string
  children: ReactNode
  hint?: string
}): ReactNode {
  return (
    <div>
      <label className="tb-label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {hint ? <p className="mt-1 text-xs text-slate-400">{hint}</p> : null}
    </div>
  )
}

export function SectionCard({
  title,
  action,
  children,
}: {
  title: string
  action?: ReactNode
  children: ReactNode
}): ReactNode {
  return (
    <section className="tb-card p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-slate-800">{title}</h2>
        {action}
      </div>
      {children}
    </section>
  )
}
