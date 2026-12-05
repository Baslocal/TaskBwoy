import { useCallback, useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError } from '../api/client'
import type { CredentialKind, CredentialListResponse, CredentialMeta } from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
import { PageHeader } from '../components/AppShell'
import { useConfirm } from '../components/ConfirmDialog'
import {
  EmptyState,
  ErrorMessage,
  Field,
  RefreshingHint,
  SectionCard,
  Spinner,
} from '../components/ui'
import { formatTimestamp } from '../util/format'

const KINDS: CredentialKind[] = ['username', 'password', 'totp', 'secret_text']

export function Credentials(): ReactNode {
  const confirm = useConfirm()
  const [actionError, setActionError] = useState<string | null>(null)

  const fetcher = useCallback(
    (signal: AbortSignal) => api.get<CredentialListResponse>('/v1/credentials', undefined, signal),
    [],
  )
  const { data, loading, refreshing, error, errorCode, reload } = useAsyncData(fetcher, [])
  useSSE(useCallback(() => reload(), [reload]))

  const remove = useCallback(
    async (name: string) => {
      const ok = await confirm({
        title: 'Delete credential',
        message: `Delete credential "${name}"? It is removed from the Broker and running tasks cannot obtain new grants for it.`,
        confirmLabel: 'Delete',
        danger: true,
      })
      if (!ok) return
      setActionError(null)
      try {
        await api.del(`/v1/credentials/${encodeURIComponent(name)}`)
        reload()
      } catch (err) {
        setActionError(err instanceof ApiError ? err.message : 'Delete failed')
      }
    },
    [confirm, reload],
  )

  if (loading) return <Spinner label="Loading credentials…" />

  if (errorCode === 'credentials_unavailable') {
    return (
      <div className="space-y-4">
        <PageHeader title="Credentials" />
        <EmptyState message="Credential Broker not configured." />
      </div>
    )
  }

  const creds = data?.credentials ?? []

  return (
    <div className="space-y-4">
      <PageHeader title="Credentials">
        <RefreshingHint active={refreshing} />
      </PageHeader>

      {error ? <ErrorMessage message={error} /> : null}
      {actionError ? <ErrorMessage message={actionError} /> : null}

      <p className="text-sm text-slate-500">
        Metadata only. Credential values are never displayed and there is no reveal action.
      </p>

      <SectionCard title="Stored credentials">
        {creds.length === 0 ? (
          <EmptyState message="No credentials yet." />
        ) : (
          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-slate-200">
              <thead>
                <tr>
                  <th className="tb-th">Name</th>
                  <th className="tb-th">Kind</th>
                  <th className="tb-th">Bound origins</th>
                  <th className="tb-th">Created</th>
                  <th className="tb-th">Last used</th>
                  <th className="tb-th" />
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {creds.map((c: CredentialMeta) => (
                  <tr key={c.name}>
                    <td className="tb-td font-medium text-slate-800">{c.name}</td>
                    <td className="tb-td">{c.kind}</td>
                    <td className="tb-td font-mono text-xs">{c.bound_origins.join(', ') || '—'}</td>
                    <td className="tb-td whitespace-nowrap">{formatTimestamp(c.created_at)}</td>
                    <td className="tb-td whitespace-nowrap">{formatTimestamp(c.last_used_at)}</td>
                    <td className="tb-td text-right">
                      <button
                        type="button"
                        className="tb-btn-secondary"
                        onClick={() => void remove(c.name)}
                      >
                        Delete
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </SectionCard>

      <AddCredential onAdded={reload} />
    </div>
  )
}

function AddCredential({ onAdded }: { onAdded: () => void }): ReactNode {
  const [name, setName] = useState('')
  const [kind, setKind] = useState<CredentialKind>('password')
  const [originsText, setOriginsText] = useState('')
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [ok, setOk] = useState<string | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    setOk(null)
    const bound_origins = originsText
      .split(/[\n,]+/)
      .map((o) => o.trim())
      .filter(Boolean)
    try {
      await api.post('/v1/credentials', { name: name.trim(), kind, bound_origins, value })
      // The value is submitted once and never retained client-side.
      setOk(`Stored credential "${name.trim()}".`)
      setName('')
      setOriginsText('')
      setValue('')
      onAdded()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Failed to store credential')
    } finally {
      setBusy(false)
    }
  }

  return (
    <SectionCard title="Add credential">
      <form onSubmit={submit} className="space-y-4" noValidate>
        <Field label="Name" htmlFor="cred-name">
          <input
            id="cred-name"
            className="tb-input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
          />
        </Field>
        <Field label="Kind" htmlFor="cred-kind">
          <select
            id="cred-kind"
            className="tb-input"
            value={kind}
            onChange={(e) => setKind(e.target.value as CredentialKind)}
          >
            {KINDS.map((k) => (
              <option key={k} value={k}>
                {k}
              </option>
            ))}
          </select>
        </Field>
        <Field
          label="Bound origins"
          htmlFor="cred-origins"
          hint="One origin per line (or comma-separated), e.g. https://example.com"
        >
          <textarea
            id="cred-origins"
            className="tb-input min-h-[60px] font-mono text-xs"
            value={originsText}
            onChange={(e) => setOriginsText(e.target.value)}
          />
        </Field>
        <Field
          label="Value"
          htmlFor="cred-value"
          hint="Submitted once to the credential-ingress route and forwarded to the Broker. Never displayed again."
        >
          <input
            id="cred-value"
            type="password"
            autoComplete="new-password"
            className="tb-input"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            required
          />
        </Field>
        {error ? <ErrorMessage message={error} /> : null}
        {ok ? <p className="text-sm text-green-700">{ok}</p> : null}
        <button
          type="submit"
          className="tb-btn-primary"
          disabled={busy || !name.trim() || !value}
        >
          {busy ? 'Storing…' : 'Add credential'}
        </button>
      </form>
    </SectionCard>
  )
}
