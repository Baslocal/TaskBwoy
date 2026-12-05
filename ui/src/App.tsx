import type { ReactNode } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'
import { useAuth } from './auth/AuthContext'
import { StatusProvider } from './auth/StatusContext'
import { ConfirmProvider } from './components/ConfirmDialog'
import { AppShell } from './components/AppShell'
import { Spinner } from './components/ui'
import { Login } from './screens/Login'
import { TaskBoard } from './screens/TaskBoard'
import { TaskDetail } from './screens/TaskDetail'
import { Approvals } from './screens/Approvals'
import { Integrations } from './screens/Integrations'
import { Credentials } from './screens/Credentials'
import { Skills } from './screens/Skills'
import { Health } from './screens/Health'
import { Audit } from './screens/Audit'
import { Lockdown } from './screens/Lockdown'

export function App(): ReactNode {
  const { phase } = useAuth()

  if (phase === 'loading') {
    return (
      <div className="flex min-h-full items-center justify-center">
        <Spinner label="Starting…" />
      </div>
    )
  }

  if (phase === 'anon') {
    return <Login />
  }

  // Authenticated: the status + confirm providers wrap the shell so banners and
  // in-app confirmations are available on every screen.
  return (
    <StatusProvider>
      <ConfirmProvider>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<Navigate to="/tasks" replace />} />
            <Route path="/tasks" element={<TaskBoard />} />
            <Route path="/tasks/:id" element={<TaskDetail />} />
            <Route path="/approvals" element={<Approvals />} />
            <Route path="/integrations" element={<Integrations />} />
            <Route path="/credentials" element={<Credentials />} />
            <Route path="/skills" element={<Skills />} />
            <Route path="/health" element={<Health />} />
            <Route path="/audit" element={<Audit />} />
            <Route path="/lockdown" element={<Lockdown />} />
            <Route path="*" element={<Navigate to="/tasks" replace />} />
          </Route>
        </Routes>
      </ConfirmProvider>
    </StatusProvider>
  )
}
