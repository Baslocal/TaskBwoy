// Small presentation helpers. Money is integer micro-USD in the backend.

export function microUsdToUsd(micro: number | null | undefined): string {
  if (micro === null || micro === undefined) return '—'
  const usd = micro / 1_000_000
  // Show enough precision for sub-cent spend without a wall of zeros.
  const decimals = Math.abs(usd) < 1 ? 4 : 2
  return `$${usd.toFixed(decimals)}`
}

export function parseIso(ts: string | null | undefined): Date | null {
  if (!ts) return null
  const d = new Date(ts)
  return Number.isNaN(d.getTime()) ? null : d
}

export function formatTimestamp(ts: string | null | undefined): string {
  const d = parseIso(ts)
  if (!d) return '—'
  return d.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

export function formatRelative(ts: string | null | undefined, now: number = Date.now()): string {
  const d = parseIso(ts)
  if (!d) return '—'
  const diffSec = Math.round((now - d.getTime()) / 1000)
  if (diffSec < 0) return 'in the future'
  if (diffSec < 60) return `${diffSec}s ago`
  const min = Math.floor(diffSec / 60)
  if (min < 60) return `${min}m ago`
  const hr = Math.floor(min / 60)
  if (hr < 24) return `${hr}h ago`
  const day = Math.floor(hr / 24)
  return `${day}d ago`
}

export function formatDuration(seconds: number): string {
  if (seconds < 0) seconds = 0
  const s = Math.floor(seconds % 60)
  const m = Math.floor((seconds / 60) % 60)
  const h = Math.floor(seconds / 3600)
  if (h > 0) return `${h}h ${m}m ${s}s`
  if (m > 0) return `${m}m ${s}s`
  return `${s}s`
}

// Elapsed wall time between started_at and finished_at (or now while running).
export function elapsedSeconds(
  startedAt: string | null,
  finishedAt: string | null,
  now: number = Date.now(),
): number | null {
  const start = parseIso(startedAt)
  if (!start) return null
  const end = parseIso(finishedAt)?.getTime() ?? now
  return Math.max(0, (end - start.getTime()) / 1000)
}
