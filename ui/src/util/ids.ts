export const TASK_STATES = [
  'queued',
  'starting',
  'running',
  'awaiting_approval',
  'operator_control',
  'completed',
  'failed',
  'aborted',
] as const

// The task source channels (app/tasks.py SOURCE_CHANNELS); drives the board's
// channel filter. The Web UI itself submits as 'web'.
export const SOURCE_CHANNELS = ['api', 'web', 'telegram', 'webhook'] as const

// A unique submission key for idempotent task intake.
export function newSubmissionKey(): string {
  const c = globalThis.crypto
  if (c && typeof c.randomUUID === 'function') return c.randomUUID()
  return `sub-${Date.now()}-${Math.random().toString(16).slice(2)}`
}
