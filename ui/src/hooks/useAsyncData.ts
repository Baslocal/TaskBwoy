import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../api/client'

export interface AsyncState<T> {
  data: T | null
  loading: boolean // true only on the first load (no data yet)
  refreshing: boolean // true on a background refetch (SSE / manual) with data present
  error: string | null
  errorCode: string | null
  reload: () => void
}

// Fetch-on-mount with manual reload, surfacing loading / refreshing / error so a
// screen can render spinner / empty / error / stale states. A reload while data
// is already present is a "refresh" (shown subtly), never a full spinner.
export function useAsyncData<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  deps: unknown[] = [],
): AsyncState<T> {
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [errorCode, setErrorCode] = useState<string | null>(null)
  const hasData = useRef(false)

  // eslint-disable-next-line react-hooks/exhaustive-deps
  const fetcherRef = useRef(fetcher)
  fetcherRef.current = fetcher

  const run = useCallback((signal: AbortSignal) => {
    if (hasData.current) setRefreshing(true)
    else setLoading(true)
    fetcherRef.current(signal)
      .then((result) => {
        if (signal.aborted) return
        setData(result)
        hasData.current = true
        setError(null)
        setErrorCode(null)
      })
      .catch((err: unknown) => {
        if (signal.aborted) return
        if (err instanceof ApiError) {
          setError(err.message)
          setErrorCode(err.code)
        } else if (err instanceof Error) {
          setError(err.message)
          setErrorCode(null)
        } else {
          setError('Request failed')
          setErrorCode(null)
        }
      })
      .finally(() => {
        if (signal.aborted) return
        setLoading(false)
        setRefreshing(false)
      })
  }, [])

  const [tick, setTick] = useState(0)
  const reload = useCallback(() => setTick((t) => t + 1), [])

  useEffect(() => {
    const ctrl = new AbortController()
    run(ctrl.signal)
    return () => ctrl.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run, tick, ...deps])

  return { data, loading, refreshing, error, errorCode, reload }
}
