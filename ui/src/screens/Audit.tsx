import { useCallback, useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError } from '../api/client'
import type { AuditEventsResponse, AuditVerifyResponse } from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { PageHeader } from '../components/AppShell'
import {
  EmptyState,
  ErrorMessage,
  Field,
  RefreshingHint,
  SectionCard,
  Spinner,
} from '../components/ui'
import { formatTimestamp } from '../util/format'

interface Filters {
  task_id: string
  event_type: string
  since: string
}

export function Audit(): ReactNode {
  const [filters, setFilters] = useState<Filters>({ task_id: '', event_type: '', since: '' })
  const [applied, setApplied] = useState<Filters>(filters)
  const [verify, setVerify] = useState<AuditVerifyResponse | null>(null)
  const [verifyError, setVerifyError] = useState<string | null>(null)
  const [verifying, setVerifying] = useState(false)
  const [exportError, setExportError] = useState<string | null>(null)
  const [exporting, setExporting] = useState(false)

  const fetcher = useCallback(
    (signal: AbortSignal) =>
      api.get<AuditEventsResponse>(
        '/v1/audit/events',
        {
          task_id: applied.task_id || undefined,
          event_type: applied.event_type || undefined,
          since: applied.since || undefined,
          limit: 200,
        },
        signal,
      ),
    [applied],
  )
  const { data, loading, refreshing, error, reload } = useAsyncData(fetcher, [applied])

  function onApply(e: FormEvent) {
    e.preventDefault()
    setApplied(filters)
  }

  async function runVerify() {
    if (verifying) return
    setVerifying(true)
    setVerifyError(null)
    try {
      // /v1/audit/verify returns 200 (ok) or 409 (broken). A 409 surfaces as an
      // ApiError; both outcomes are shown to the operator.
      const res = await api.post<AuditVerifyResponse>('/v1/audit/verify')
      setVerify(res)
    } catch (err) {
      if (err instanceof ApiError) {
        setVerify({ ok: false, last_event_id: null, detail: err.message })
      } else {
        setVerifyError('Verify failed')
      }
    } finally {
      setVerifying(false)
    }
  }

  async function runExport() {
    if (exporting) return
    setExporting(true)
    setExportError(null)
    try {
      const resp = await api.getRaw('/v1/audit/export', {
        task_id: applied.task_id || undefined,
        since: applied.since || undefined,
      })
      const blob = await resp.blob()
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = 'taskbwoy-audit.ndjson'
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
    } catch (err) {
      setExportError(err instanceof ApiError ? err.message : 'Export failed')
    } finally {
      setExporting(false)
    }
  }

  return (
    <div className="space-y-4">
      <PageHeader title="Audit">
        <div className="flex items-center gap-2">
          <button type="button" className="tb-btn-secondary" onClick={() => void runVerify()} disabled={verifying}>
            {verifying ? 'Verifying…' : 'Verify chain'}
          </button>
          <button type="button" className="tb-btn-secondary" onClick={() => void runExport()} disabled={exporting}>
            {exporting ? 'Exporting…' : 'Export NDJSON'}
          </button>
        </div>
      </PageHeader>

      {verify ? (
        <div
          role="status"
          className={`rounded border px-3 py-2 text-sm ${
            verify.ok
              ? 'border-green-200 bg-green-50 text-green-700'
              : 'border-red-200 bg-red-50 text-red-700'
          }`}
        >
          Chain {verify.ok ? 'verified OK' : 'verification FAILED'}
          {verify.last_event_id !== null ? ` (last event ${verify.last_event_id})` : ''}
          {verify.detail ? ` — ${verify.detail}` : ''}
        </div>
      ) : null}
      {verifyError ? <ErrorMessage message={verifyError} /> : null}
      {exportError ? <ErrorMessage message={exportError} /> : null}

      <SectionCard title="Filters">
        <form onSubmit={onApply} className="grid grid-cols-1 gap-3 sm:grid-cols-4">
          <Field label="Task id" htmlFor="f-task">
            <input
              id="f-task"
              className="tb-input"
              value={filters.task_id}
              onChange={(e) => setFilters((f) => ({ ...f, task_id: e.target.value }))}
            />
          </Field>
          <Field label="Event type" htmlFor="f-type">
            <input
              id="f-type"
              className="tb-input"
              value={filters.event_type}
              onChange={(e) => setFilters((f) => ({ ...f, event_type: e.target.value }))}
            />
          </Field>
          <Field label="Since (ISO)" htmlFor="f-since">
            <input
              id="f-since"
              className="tb-input"
              placeholder="2026-01-01T00:00:00Z"
              value={filters.since}
              onChange={(e) => setFilters((f) => ({ ...f, since: e.target.value }))}
            />
          </Field>
          <div className="flex items-end">
            <button type="submit" className="tb-btn-primary w-full">
              Apply
            </button>
          </div>
        </form>
      </SectionCard>

      <div className="flex items-center">
        <span className="text-sm text-slate-500">Events</span>
        <RefreshingHint active={refreshing} />
        <button type="button" className="ml-auto text-sm text-accent hover:underline" onClick={reload}>
          Refresh
        </button>
      </div>

      {loading ? (
        <Spinner label="Loading events…" />
      ) : error ? (
        <ErrorMessage message={error} />
      ) : !data || data.events.length === 0 ? (
        <EmptyState message="No audit events." />
      ) : (
        <div className="tb-card overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200">
            <thead className="bg-slate-50">
              <tr>
                <th className="tb-th">Id</th>
                <th className="tb-th">Time</th>
                <th className="tb-th">Type</th>
                <th className="tb-th">Actor</th>
                <th className="tb-th">Task</th>
                <th className="tb-th">Payload</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {data.events.map((ev) => (
                <tr key={ev.id}>
                  <td className="tb-td tabular-nums">{ev.id}</td>
                  <td className="tb-td whitespace-nowrap">{formatTimestamp(ev.created_at)}</td>
                  <td className="tb-td">{ev.event_type}</td>
                  <td className="tb-td">{ev.actor}</td>
                  <td className="tb-td font-mono text-xs">{ev.task_id ?? '—'}</td>
                  <td className="tb-td max-w-xs truncate font-mono text-xs" title={ev.payload}>
                    {ev.payload}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
