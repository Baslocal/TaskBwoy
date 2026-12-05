import type { ReactNode } from 'react'
import { useStatus } from '../auth/StatusContext'
import { PageHeader } from '../components/AppShell'
import { EmptyState, HealthDot, SectionCard, Spinner } from '../components/ui'

export function Integrations(): ReactNode {
  const { status } = useStatus()

  if (!status) return <Spinner label="Loading integrations…" />
  const integ = status.integrations
  const routes = integ.model_routes.routes ?? {}
  const routeNames = Object.keys(routes)

  return (
    <div className="space-y-4">
      <PageHeader title="Integrations" />
      <p className="text-sm text-slate-500">
        Read-only. Configuration and secrets are changed on the host (taskbwoy.toml and systemd
        credentials), never from this screen.
      </p>

      <SectionCard
        title="Model routes"
        action={<HealthDot status={integ.model_routes.status} />}
      >
        {routeNames.length === 0 ? (
          <EmptyState message="No model routes configured." />
        ) : (
          <ul className="space-y-1 text-sm">
            {routeNames.map((name) => (
              <li key={name} className="flex items-center justify-between rounded border border-slate-200 px-3 py-2">
                <span className="font-medium text-slate-700">{name}</span>
                <span className="font-mono text-xs text-slate-500">
                  {JSON.stringify(routes[name])}
                </span>
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      <SectionCard title="Telegram" action={<HealthDot status={integ.telegram.status} />}>
        <p className="text-sm text-slate-500">Status: {integ.telegram.status}</p>
      </SectionCard>

      <SectionCard title="Webhook" action={<HealthDot status={integ.webhook.status} />}>
        <p className="text-sm text-slate-500">Status: {integ.webhook.status}</p>
      </SectionCard>
    </div>
  )
}
