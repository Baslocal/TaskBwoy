import { useEffect, useRef } from 'react'

export interface ChangeHint {
  id: number
  event_type: string
  task_id: string | null
}

// Subscribe to the authenticated SSE change stream (/v1/events). The server emits
// `event: change` hints; we never build a second state store from the stream, we
// just invoke `onChange` so the caller refetches authoritative state.
// EventSource auto-reconnects and resumes via Last-Event-ID on its own.
export function useSSE(onChange: (hint: ChangeHint) => void, enabled: boolean = true): void {
  const cb = useRef(onChange)
  cb.current = onChange

  useEffect(() => {
    if (!enabled) return
    if (typeof EventSource === 'undefined') return

    // Same-origin; the session cookie is sent automatically.
    const es = new EventSource('/v1/events')

    const handler = (ev: MessageEvent<string>) => {
      try {
        const hint = JSON.parse(ev.data) as ChangeHint
        cb.current(hint)
      } catch {
        // A malformed hint is ignored; the next real one triggers a refetch.
      }
    }

    es.addEventListener('change', handler as EventListener)

    return () => {
      es.removeEventListener('change', handler as EventListener)
      es.close()
    }
  }, [enabled])
}
