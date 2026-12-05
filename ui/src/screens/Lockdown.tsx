import { useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError } from '../api/client'
import { useStatus } from '../auth/StatusContext'
import { PageHeader } from '../components/AppShell'
import { useConfirm } from '../components/ConfirmDialog'
import { ErrorMessage, Field, SectionCard, Spinner } from '../components/ui'
import { formatTimestamp } from '../util/format'

export function Lockdown(): ReactNode {
  const { status, refresh } = useStatus()
  const confirm = useConfirm()
  const [reason, setReason] = useState('')
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)

  if (!status) return <Spinner label="Loading lockdown state…" />
  const active = status.lockdown.active

  async function engage() {
    const ok = await confirm({
      title: 'Engage lockdown',
      message:
        'Engage operational lockdown? Task intake is refused and every running task is aborted. This affects all work immediately.',
      confirmLabel: 'Engage lockdown',
      danger: true,
    })
    if (!ok) return
    setBusy(true)
    setError(null)
    setMessage(null)
    try {
      await api.post('/v1/system/lockdown', { reason: reason.trim() || undefined })
      setMessage('Lockdown engaged.')
      setReason('')
      refresh()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Lockdown failed')
    } finally {
      setBusy(false)
    }
  }

  async function unlock(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    setMessage(null)
    try {
      // Token re-entry is required even though the operator is already signed in.
      await api.post('/v1/system/unlock', { token })
      setMessage('Lockdown lifted.')
      setToken('')
      refresh()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Unlock failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-4">
      <PageHeader title="Lockdown" />

      <SectionCard title="Current state">
        <p className="text-sm">
          {active ? (
            <span className="font-semibold text-red-600">Lockdown is ACTIVE</span>
          ) : (
            <span className="font-medium text-green-700">Lockdown is inactive</span>
          )}
        </p>
        {status.lockdown.changed_at ? (
          <p className="mt-1 text-xs text-slate-400">
            changed {formatTimestamp(status.lockdown.changed_at)}
          </p>
        ) : null}
        {status.lockdown.reason ? (
          <p className="mt-1 text-sm text-slate-600">reason: {status.lockdown.reason}</p>
        ) : null}
      </SectionCard>

      {error ? <ErrorMessage message={error} /> : null}
      {message ? <p className="text-sm text-green-700">{message}</p> : null}

      {!active ? (
        <SectionCard title="Engage lockdown">
          <div className="space-y-3">
            <Field label="Reason (optional)" htmlFor="ld-reason">
              <input
                id="ld-reason"
                className="tb-input"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </Field>
            <button type="button" className="tb-btn-danger" onClick={() => void engage()} disabled={busy}>
              {busy ? 'Engaging…' : 'Engage lockdown'}
            </button>
          </div>
        </SectionCard>
      ) : (
        <SectionCard title="Unlock">
          <form onSubmit={unlock} className="space-y-3" noValidate>
            <Field
              label="Operator API token"
              htmlFor="ld-token"
              hint="Re-entering your operator token is required to lift lockdown, even while signed in."
            >
              <input
                id="ld-token"
                type="password"
                autoComplete="off"
                className="tb-input"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                required
              />
            </Field>
            <button type="submit" className="tb-btn-primary" disabled={busy || !token}>
              {busy ? 'Unlocking…' : 'Unlock'}
            </button>
          </form>
        </SectionCard>
      )}
    </div>
  )
}
