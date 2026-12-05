import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import { api } from '../api/client'
import type { Status } from '../api/types'
import { useSSE } from '../hooks/useSSE'

interface StatusValue {
  status: Status | null
  refresh: () => void
}

const StatusContext = createContext<StatusValue | null>(null)

// Holds the latest /v1/status snapshot that drives the global banners (lockdown,
// pending approvals). Refetches on every SSE change hint so the banners stay live
// without the screen owning that concern. Not an authoritative store — always a
// mirror of the Coordinator's truth.
export function StatusProvider({ children }: { children: ReactNode }): ReactNode {
  const [status, setStatus] = useState<Status | null>(null)

  const load = useCallback(() => {
    api
      .get<Status>('/v1/status')
      .then(setStatus)
      .catch(() => {
        // Banners simply do not render while status is unavailable; the auth
        // client already handles a 401 by dropping to Login.
      })
  }, [])

  useEffect(() => {
    load()
  }, [load])

  useSSE(() => load())

  const value = useMemo<StatusValue>(() => ({ status, refresh: load }), [status, load])
  return <StatusContext.Provider value={value}>{children}</StatusContext.Provider>
}

export function useStatus(): StatusValue {
  const ctx = useContext(StatusContext)
  if (!ctx) throw new Error('useStatus must be used within StatusProvider')
  return ctx
}
