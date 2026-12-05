import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { api } from '../api/client'
import type { LoginResponse, WhoAmI } from '../api/types'

type Phase = 'loading' | 'authed' | 'anon'

interface AuthValue {
  phase: Phase
  displayName: string | null
  login: (token: string) => Promise<void>
  logout: () => Promise<void>
}

const AuthContext = createContext<AuthValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }): ReactNode {
  const [phase, setPhase] = useState<Phase>('loading')
  const [displayName, setDisplayName] = useState<string | null>(null)
  // Guard so a 401 fired during an in-progress login does not flip us to anon
  // before login() has a chance to report its own error.
  const loggingIn = useRef(false)

  // Wire the client's cross-cutting callbacks exactly once.
  useEffect(() => {
    api.onUnauthorized = () => {
      if (loggingIn.current) return
      api.setCsrf(null)
      setPhase('anon')
    }
    api.refreshCsrf = async () => {
      try {
        const who = await api.get<WhoAmI>('/v1/session')
        const token = who.csrf_token ?? null
        api.setCsrf(token)
        return token
      } catch {
        return null
      }
    }
  }, [])

  // Bootstrap: resolve the session on first load (and after a reload).
  useEffect(() => {
    let cancelled = false
    api
      .get<WhoAmI>('/v1/session')
      .then((who) => {
        if (cancelled) return
        api.setCsrf(who.csrf_token ?? null)
        setDisplayName(who.display_name)
        setPhase('authed')
      })
      .catch(() => {
        if (cancelled) return
        setPhase('anon')
      })
    return () => {
      cancelled = true
    }
  }, [])

  const login = useCallback(async (token: string) => {
    loggingIn.current = true
    try {
      const res = await api.post<LoginResponse>('/v1/session', { token })
      api.setCsrf(res.csrf_token)
      setDisplayName(res.display_name)
      setPhase('authed')
    } finally {
      loggingIn.current = false
    }
  }, [])

  const logout = useCallback(async () => {
    try {
      await api.del('/v1/session')
    } catch {
      // Even if the server call fails, drop the client to anon locally.
    }
    api.setCsrf(null)
    setDisplayName(null)
    setPhase('anon')
  }, [])

  const value = useMemo<AuthValue>(
    () => ({ phase, displayName, login, logout }),
    [phase, displayName, login, logout],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used within AuthProvider')
  return ctx
}
