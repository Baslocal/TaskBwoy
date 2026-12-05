import { Link } from 'react-router-dom'
import type { ReactNode } from 'react'
import { useStatus } from '../auth/StatusContext'

// Global banners driven by /v1/status: a red lockdown banner when lockdown is
// active, and a pending-approvals banner with a link to the Approvals screen.
export function Banners(): ReactNode {
  const { status } = useStatus()
  if (!status) return null

  const pending = status.approvals?.pending ?? 0

  return (
    <div className="space-y-2">
      {status.lockdown?.active ? (
        <div
          role="alert"
          className="rounded border border-red-300 bg-red-600 px-4 py-2 text-sm font-medium text-white"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>
              Lockdown is ACTIVE — task intake is refused and running work was stopped.
              {status.lockdown.reason ? ` Reason: ${status.lockdown.reason}` : ''}
            </span>
            <Link to="/lockdown" className="underline underline-offset-2">
              Manage
            </Link>
          </div>
        </div>
      ) : null}

      {pending > 0 ? (
        <div
          role="status"
          className="rounded border border-amber-300 bg-amber-50 px-4 py-2 text-sm text-amber-800"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>
              {pending} approval{pending === 1 ? '' : 's'} pending a decision.
            </span>
            <Link to="/approvals" className="font-medium underline underline-offset-2">
              Review approvals
            </Link>
          </div>
        </div>
      ) : null}
    </div>
  )
}
