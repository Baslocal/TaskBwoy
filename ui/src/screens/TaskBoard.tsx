import { useCallback, useState, type FormEvent, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import type { Skill, SkillListResponse, Status, Task, TaskListResponse, TaskSubmission } from '../api/types'
import { useAsyncData } from '../hooks/useAsyncData'
import { useSSE } from '../hooks/useSSE'
import { useStatus } from '../auth/StatusContext'
import { PageHeader } from '../components/AppShell'
import { Modal } from '../components/Modal'
import {
  EmptyState,
  ErrorMessage,
  Field,
  RefreshingHint,
  Spinner,
  StateBadge,
} from '../components/ui'
import { elapsedSeconds, formatDuration, formatRelative, microUsdToUsd } from '../util/format'
import { newSubmissionKey, SOURCE_CHANNELS, TASK_STATES } from '../util/ids'

const LIVE_STATES = new Set(['running', 'awaiting_approval', 'operator_control'])

export function TaskBoard(): ReactNode {
  const [stateFilter, setStateFilter] = useState('')
  const [channelFilter, setChannelFilter] = useState('')
  const [skillFilter, setSkillFilter] = useState('')
  const [sinceFilter, setSinceFilter] = useState('') // yyyy-mm-dd (created on/after)
  const [showNew, setShowNew] = useState(false)

  const fetcher = useCallback(
    (signal: AbortSignal) =>
      api.get<TaskListResponse>(
        '/v1/tasks',
        {
          state_filter: stateFilter || undefined,
          channel: channelFilter || undefined,
          skill: skillFilter || undefined,
          // A date filter maps to the existing `since` lower bound (created_at >=).
          since: sinceFilter ? `${sinceFilter}T00:00:00Z` : undefined,
          limit: 100,
        },
        signal,
      ),
    [stateFilter, channelFilter, skillFilter, sinceFilter],
  )
  const { data, loading, refreshing, error, reload } = useAsyncData(fetcher, [
    stateFilter,
    channelFilter,
    skillFilter,
    sinceFilter,
  ])

  useSSE(useCallback(() => reload(), [reload]))

  // Skill names for the skill filter (best-effort: an unconfigured registry just
  // yields no options, never an error that blocks the board).
  const skillsFetcher = useCallback(
    (signal: AbortSignal) => api.get<SkillListResponse>('/v1/skills', undefined, signal),
    [],
  )
  const { data: skillsData } = useAsyncData(skillsFetcher, [])
  const skillNames = (skillsData?.skills ?? []).map((s: Skill) => s.name)

  const hasFilters = Boolean(stateFilter || channelFilter || skillFilter || sinceFilter)

  return (
    <div className="space-y-4">
      <PageHeader title="Task Board">
        <button type="button" className="tb-btn-primary" onClick={() => setShowNew(true)}>
          New Task
        </button>
      </PageHeader>

      <div className="tb-card flex flex-wrap items-end gap-3 p-3">
        <FilterSelect
          id="state-filter"
          label="State"
          value={stateFilter}
          onChange={setStateFilter}
          options={TASK_STATES as readonly string[]}
        />
        <FilterSelect
          id="channel-filter"
          label="Channel"
          value={channelFilter}
          onChange={setChannelFilter}
          options={SOURCE_CHANNELS as readonly string[]}
        />
        <FilterSelect
          id="skill-filter"
          label="Skill"
          value={skillFilter}
          onChange={setSkillFilter}
          options={skillNames}
        />
        <div>
          <label htmlFor="since-filter" className="tb-label">
            Created on/after
          </label>
          <input
            id="since-filter"
            type="date"
            className="tb-input w-auto"
            value={sinceFilter}
            onChange={(e) => setSinceFilter(e.target.value)}
          />
        </div>
        {hasFilters ? (
          <button
            type="button"
            className="tb-btn-secondary"
            onClick={() => {
              setStateFilter('')
              setChannelFilter('')
              setSkillFilter('')
              setSinceFilter('')
            }}
          >
            Clear filters
          </button>
        ) : null}
        <RefreshingHint active={refreshing} />
      </div>

      {loading ? (
        <Spinner label="Loading tasks…" />
      ) : error ? (
        <ErrorMessage message={error} />
      ) : !data || data.tasks.length === 0 ? (
        <EmptyState message={hasFilters ? 'No tasks match these filters.' : 'No tasks yet.'} />
      ) : (
        <TaskTable tasks={data.tasks} />
      )}

      {showNew ? (
        <NewTaskModal
          onClose={() => setShowNew(false)}
          onCreated={() => {
            setShowNew(false)
            reload()
          }}
        />
      ) : null}
    </div>
  )
}

function FilterSelect({
  id,
  label,
  value,
  onChange,
  options,
}: {
  id: string
  label: string
  value: string
  onChange: (v: string) => void
  options: readonly string[]
}): ReactNode {
  return (
    <div>
      <label htmlFor={id} className="tb-label">
        {label}
      </label>
      <select
        id={id}
        className="tb-input w-auto"
        value={value}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="">All</option>
        {options.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
    </div>
  )
}

// The reason a queued task is not yet starting, derived from the global snapshot
// (no per-task waiting field exists). Profile leases arrive in M12, so only the
// reasons available this milestone are reported — never a manufactured one.
function queuedWaitingReason(status: Status | null): string {
  if (!status) return 'waiting for a runner slot'
  if (status.lockdown?.active) return 'lockdown'
  if (status.runners && !status.runners.spawn_allowed) return 'host pressure'
  return 'waiting for a runner slot'
}

function TaskTable({ tasks }: { tasks: Task[] }): ReactNode {
  const { status } = useStatus()
  return (
    <div className="tb-card overflow-x-auto">
      <table className="min-w-full divide-y divide-slate-200">
        <thead className="bg-slate-50">
          <tr>
            <th className="tb-th">Task</th>
            <th className="tb-th">State</th>
            <th className="tb-th">Channel</th>
            <th className="tb-th">Activity</th>
            <th className="tb-th">Cost so far</th>
            <th className="tb-th">Elapsed</th>
            <th className="tb-th">Created</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {tasks.map((t) => {
            const elapsed = elapsedSeconds(t.started_at, t.finished_at)
            return (
              <tr key={t.id} className="hover:bg-slate-50">
                <td className="tb-td">
                  <Link to={`/tasks/${t.id}`} className="font-medium text-accent hover:underline">
                    {t.title}
                  </Link>
                  <div className="font-mono text-xs text-slate-400">{t.id}</div>
                </td>
                <td className="tb-td">
                  <StateBadge state={t.state} />
                </td>
                <td className="tb-td text-xs text-slate-500">{t.source_channel}</td>
                <td className="tb-td">
                  <ActivityCell task={t} status={status} />
                </td>
                <td className="tb-td tabular-nums">{microUsdToUsd(t.budget.used_cost_micro_usd)}</td>
                <td className="tb-td tabular-nums">
                  {elapsed === null ? '—' : formatDuration(elapsed)}
                </td>
                <td className="tb-td whitespace-nowrap">{formatRelative(t.created_at)}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

// State-aware context (docs/05 § Task Board): a running/awaiting task shows its
// current page origin and who owns the browser (automation this milestone — the
// operator handoff is M11); a queued task shows why it is waiting; others "—".
function ActivityCell({ task, status }: { task: Task; status: Status | null }): ReactNode {
  if (task.state === 'queued') {
    return (
      <span className="text-xs text-amber-700">waiting — {queuedWaitingReason(status)}</span>
    )
  }
  if (LIVE_STATES.has(task.state)) {
    return (
      <div className="text-xs">
        <div className="truncate font-mono text-slate-600">{task.current_origin ?? '—'}</div>
        <div className="text-slate-400">
          {task.state === 'operator_control' ? 'operator owns browser' : 'automation'}
        </div>
      </div>
    )
  }
  return <span className="text-xs text-slate-400">—</span>
}

function NewTaskModal({
  onClose,
  onCreated,
}: {
  onClose: () => void
  onCreated: (task: Task) => void
}): ReactNode {
  const [title, setTitle] = useState('')
  const [instructions, setInstructions] = useState('')
  const [targetsText, setTargetsText] = useState('')
  const [skill, setSkill] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    // targets is a list of URL STRINGS (app/tasks.py TaskSubmission.targets: list[str]).
    const targets = targetsText
      .split(/[\n,]+/)
      .map((t) => t.trim())
      .filter(Boolean)
    const body: TaskSubmission = {
      title: title.trim(),
      instructions: instructions.trim(),
      // The Web UI is its own originating channel (docs/03 task model); not 'api'.
      source_channel: 'web',
      submission_key: newSubmissionKey(),
      targets,
    }
    if (skill.trim()) body.skill = skill.trim()
    try {
      const task = await api.post<Task>('/v1/tasks', body)
      onCreated(task)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Failed to create task')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title="New Task" onClose={onClose}>
      <form onSubmit={submit} className="space-y-4" noValidate>
        <Field label="Title" htmlFor="nt-title">
          <input
            id="nt-title"
            className="tb-input"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            required
          />
        </Field>
        <Field label="Instructions" htmlFor="nt-instructions">
          <textarea
            id="nt-instructions"
            className="tb-input min-h-[96px]"
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            required
          />
        </Field>
        <Field
          label="Targets"
          htmlFor="nt-targets"
          hint="One URL per line (or comma-separated). These become operator-provided authorizations."
        >
          <textarea
            id="nt-targets"
            className="tb-input min-h-[72px] font-mono text-xs"
            value={targetsText}
            onChange={(e) => setTargetsText(e.target.value)}
            placeholder="https://example.com/path"
          />
        </Field>
        <Field label="Skill (optional)" htmlFor="nt-skill">
          <input
            id="nt-skill"
            className="tb-input"
            value={skill}
            onChange={(e) => setSkill(e.target.value)}
            placeholder="web_summarize"
          />
        </Field>
        {error ? <ErrorMessage message={error} /> : null}
        <div className="flex justify-end gap-2">
          <button type="button" className="tb-btn-secondary" onClick={onClose}>
            Cancel
          </button>
          <button
            type="submit"
            className="tb-btn-primary"
            disabled={busy || !title.trim() || !instructions.trim()}
          >
            {busy ? 'Creating…' : 'Create task'}
          </button>
        </div>
      </form>
    </Modal>
  )
}
