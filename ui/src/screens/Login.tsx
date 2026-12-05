import { useState, type FormEvent, type ReactNode } from 'react'
import { useAuth } from '../auth/AuthContext'
import { ApiError } from '../api/client'
import { Field } from '../components/ui'

export function Login(): ReactNode {
  const { login } = useAuth()
  const [token, setToken] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    if (!token.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      await login(token.trim())
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError('invalid token')
      } else if (err instanceof Error) {
        setError(err.message)
      } else {
        setError('Sign-in failed')
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-full items-center justify-center p-4">
      <div className="tb-card w-full max-w-sm p-6">
        <h1 className="mb-1 text-xl font-bold tracking-tight text-slate-900">TaskBwoy</h1>
        <p className="mb-5 text-sm text-slate-500">Operator sign-in</p>
        <form onSubmit={onSubmit} className="space-y-4" noValidate>
          <Field label="Operator API token" htmlFor="token">
            <input
              id="token"
              name="token"
              type="password"
              autoComplete="current-password"
              className="tb-input"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              autoFocus
            />
          </Field>
          {error ? (
            <p role="alert" className="text-sm text-red-600">
              {error}
            </p>
          ) : null}
          <button type="submit" className="tb-btn-primary w-full" disabled={busy || !token.trim()}>
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
        </form>
      </div>
    </div>
  )
}
