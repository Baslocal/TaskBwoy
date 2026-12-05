import { useCallback, useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError } from '../api/client'
import type { Skill, SkillListResponse, SkillStageResponse } from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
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

export function Skills(): ReactNode {
  const fetcher = useCallback(
    (signal: AbortSignal) => api.get<SkillListResponse>('/v1/skills', undefined, signal),
    [],
  )
  const { data, loading, refreshing, error, errorCode, reload } = useAsyncData(fetcher, [])
  useSSE(useCallback(() => reload(), [reload]))

  if (loading) return <Spinner label="Loading skills…" />
  if (errorCode === 'skills_unavailable') {
    return (
      <div className="space-y-4">
        <PageHeader title="Skills" />
        <EmptyState message="Skill registry not configured." />
      </div>
    )
  }

  const skills = data?.skills ?? []

  return (
    <div className="space-y-4">
      <PageHeader title="Skills">
        <RefreshingHint active={refreshing} />
      </PageHeader>
      {error ? <ErrorMessage message={error} /> : null}

      <SectionCard title="Installed skills">
        {skills.length === 0 ? (
          <EmptyState message="No skills installed yet." />
        ) : (
          <div className="space-y-3">
            {skills.map((s) => (
              <SkillRow key={s.name} skill={s} onChanged={reload} />
            ))}
          </div>
        )}
      </SectionCard>

      <StageSkill onInstalled={reload} />
    </div>
  )
}

function SkillRow({ skill, onChanged }: { skill: Skill; onChanged: () => void }): ReactNode {
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function activate(version: string) {
    if (busy) return
    setBusy(version)
    setError(null)
    try {
      await api.post(`/v1/skills/${encodeURIComponent(skill.name)}/activate`, { version })
      onChanged()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Activate failed')
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="rounded border border-slate-200 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <span className="font-medium text-slate-800">{skill.name}</span>
          {!skill.enabled ? (
            <span className="ml-2 text-xs text-slate-400">(disabled)</span>
          ) : null}
          <div className="text-xs text-slate-500">
            active: {skill.active_version ?? 'none'}
          </div>
        </div>
      </div>
      {error ? <div className="mt-2"><ErrorMessage message={error} /></div> : null}
      <ul className="mt-2 space-y-1">
        {skill.versions.map((v) => {
          const isActive = v.version === skill.active_version
          return (
            <li
              key={v.version_id}
              className="flex flex-wrap items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-xs"
            >
              <span className="font-mono">
                {v.version}{' '}
                <span className="text-slate-400">{v.sha256.slice(0, 12)}…</span>{' '}
                <span className="text-slate-400">{formatTimestamp(v.installed_at)}</span>
              </span>
              {isActive ? (
                <span className="rounded bg-green-100 px-2 py-0.5 text-green-700">active</span>
              ) : (
                <button
                  type="button"
                  className="tb-btn-secondary px-2 py-1"
                  onClick={() => void activate(v.version)}
                  disabled={busy !== null}
                >
                  {busy === v.version ? 'Activating…' : 'Activate'}
                </button>
              )}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

function StageSkill({ onInstalled }: { onInstalled: () => void }): ReactNode {
  const [manifest, setManifest] = useState('')
  const [staged, setStaged] = useState<SkillStageResponse | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)

  async function stage(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    setMessage(null)
    try {
      const res = await api.post<SkillStageResponse>('/v1/skills', { manifest_yaml: manifest })
      setStaged(res)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Stage failed')
    } finally {
      setBusy(false)
    }
  }

  async function confirm(activate: boolean) {
    if (!staged || busy) return
    setBusy(true)
    setError(null)
    setMessage(null)
    try {
      await api.post(`/v1/skills/staged/${encodeURIComponent(staged.token)}/confirm`, { activate })
      setMessage(
        activate
          ? `Installed and activated ${staged.name} ${staged.version}.`
          : `Installed ${staged.name} ${staged.version} (not activated).`,
      )
      setStaged(null)
      setManifest('')
      onInstalled()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Confirm failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <SectionCard title="Stage a skill manifest">
      <form onSubmit={stage} className="space-y-3" noValidate>
        <Field label="Manifest (YAML)" htmlFor="skill-manifest">
          <textarea
            id="skill-manifest"
            className="tb-input min-h-[160px] font-mono text-xs"
            value={manifest}
            onChange={(e) => setManifest(e.target.value)}
            spellCheck={false}
            required
          />
        </Field>
        {error ? <ErrorMessage message={error} /> : null}
        {message ? <p className="text-sm text-green-700">{message}</p> : null}
        <button type="submit" className="tb-btn-primary" disabled={busy || !manifest.trim()}>
          {busy && !staged ? 'Staging…' : 'Stage'}
        </button>
      </form>

      {staged ? (
        <div className="mt-4 rounded border border-slate-200 bg-slate-50 p-3">
          <div className="text-sm text-slate-700">
            Staged <span className="font-medium">{staged.name}</span> version{' '}
            <span className="font-medium">{staged.version}</span>
            {staged.already_installed ? ' (already installed)' : ''}
          </div>
          <div className="mt-1 font-mono text-xs text-slate-400">token: {staged.token}</div>
          <div className="mt-2">
            <div className="tb-label">Diff vs active</div>
            <pre className="max-h-64 overflow-auto rounded bg-white p-2 text-xs text-slate-700">
              {JSON.stringify(staged.diff, null, 2)}
            </pre>
          </div>
          <div className="mt-3 flex gap-2">
            <button
              type="button"
              className="tb-btn-primary"
              onClick={() => void confirm(true)}
              disabled={busy}
            >
              Confirm &amp; activate
            </button>
            <button
              type="button"
              className="tb-btn-secondary"
              onClick={() => void confirm(false)}
              disabled={busy}
            >
              Confirm (install only)
            </button>
            <button
              type="button"
              className="tb-btn-secondary"
              onClick={() => setStaged(null)}
              disabled={busy}
            >
              Discard
            </button>
          </div>
        </div>
      ) : null}
    </SectionCard>
  )
}
