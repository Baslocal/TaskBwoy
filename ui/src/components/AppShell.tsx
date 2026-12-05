import { useState, type ReactNode } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import { useAuth } from '../auth/AuthContext'
import { useStatus } from '../auth/StatusContext'
import { Banners } from './Banners'

const NAV: { to: string; label: string }[] = [
  { to: '/tasks', label: 'Task Board' },
  { to: '/approvals', label: 'Approvals' },
  { to: '/skills', label: 'Skills' },
  { to: '/credentials', label: 'Credentials' },
  { to: '/integrations', label: 'Integrations' },
  { to: '/audit', label: 'Audit' },
  { to: '/health', label: 'Health' },
  { to: '/lockdown', label: 'Lockdown' },
]

function navClasses({ isActive }: { isActive: boolean }): string {
  return [
    'block rounded px-3 py-2 text-sm font-medium transition-colors',
    isActive ? 'bg-accent text-white' : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900',
  ].join(' ')
}

export function AppShell(): ReactNode {
  const { displayName, logout } = useAuth()
  const { status } = useStatus()
  const [navOpen, setNavOpen] = useState(false)
  const pending = status?.approvals?.pending ?? 0

  return (
    <div className="min-h-full">
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white">
        <div className="flex items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-3">
            <button
              type="button"
              className="rounded p-2 text-slate-500 hover:bg-slate-100 md:hidden"
              aria-label="Toggle navigation"
              aria-expanded={navOpen}
              onClick={() => setNavOpen((v) => !v)}
            >
              ☰
            </button>
            <span className="text-lg font-bold tracking-tight text-slate-900">TaskBwoy</span>
            {status?.lockdown?.active ? (
              <span className="rounded bg-red-600 px-2 py-0.5 text-xs font-semibold text-white">
                LOCKED
              </span>
            ) : null}
          </div>
          <div className="flex items-center gap-3">
            <span className="hidden text-sm text-slate-600 sm:inline">
              {displayName ?? 'operator'}
            </span>
            <button type="button" className="tb-btn-secondary" onClick={() => void logout()}>
              Logout
            </button>
          </div>
        </div>
      </header>

      <div className="mx-auto flex w-full max-w-7xl gap-6 px-4 py-6">
        <nav
          className={[
            'w-48 shrink-0 space-y-1',
            navOpen ? 'block' : 'hidden',
            'md:block',
          ].join(' ')}
          aria-label="Primary"
        >
          {NAV.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              className={navClasses}
              onClick={() => setNavOpen(false)}
            >
              <span className="flex items-center justify-between">
                {item.label}
                {item.to === '/approvals' && pending > 0 ? (
                  <span className="ml-2 rounded-full bg-amber-500 px-1.5 py-0.5 text-xs font-semibold text-white">
                    {pending}
                  </span>
                ) : null}
              </span>
            </NavLink>
          ))}
        </nav>

        <main className="min-w-0 flex-1 space-y-4">
          <Banners />
          <Outlet />
        </main>
      </div>
    </div>
  )
}

export function PageHeader({
  title,
  children,
}: {
  title: string
  children?: ReactNode
}): ReactNode {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h1 className="text-xl font-semibold text-slate-900">{title}</h1>
      {children}
    </div>
  )
}
