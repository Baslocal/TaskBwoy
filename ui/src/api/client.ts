// Stateless fetch client for the /v1 API.
//
// Auth model (docs/05, app/auth.py, app/authmw.py):
//  * The session is a cookie (HttpOnly). Every request uses credentials:'include'
//    so the same-origin cookie is sent.
//  * Mutations (POST/PUT/PATCH/DELETE) carry X-CSRF-Token from the in-memory token.
//  * 401 at any time -> drop to Login (onUnauthorized).
//  * 403 csrf_failed on a mutation -> refresh the CSRF token via whoami, retry once.
//  * All other non-2xx responses surface the {error:{code,message}} envelope.

import type { ErrorEnvelope } from './types'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  constructor(status: number, code: string, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
  }
}

const MUTATING = new Set(['POST', 'PUT', 'PATCH', 'DELETE'])

interface RequestOptions {
  method?: string
  body?: unknown
  signal?: AbortSignal
  query?: Record<string, string | number | undefined | null>
}

async function parseEnvelope(resp: Response): Promise<ErrorEnvelope | null> {
  try {
    return (await resp.json()) as ErrorEnvelope
  } catch {
    return null
  }
}

function buildUrl(path: string, query?: RequestOptions['query']): string {
  if (!query) return path
  const params = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '') params.set(k, String(v))
  }
  const qs = params.toString()
  return qs ? `${path}?${qs}` : path
}

export class ApiClient {
  csrfToken: string | null = null
  // Wired by the auth layer; both default to no-ops so the client is usable in
  // isolation (and in unit tests).
  onUnauthorized: () => void = () => {}
  refreshCsrf: () => Promise<string | null> = async () => null

  setCsrf(token: string | null): void {
    this.csrfToken = token
  }

  private async send(
    path: string,
    opts: RequestOptions,
    retried: boolean,
  ): Promise<Response> {
    const method = (opts.method ?? 'GET').toUpperCase()
    const headers: Record<string, string> = { Accept: 'application/json' }
    const isMutation = MUTATING.has(method)
    let body: string | undefined
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json'
      body = JSON.stringify(opts.body)
    }
    if (isMutation && this.csrfToken) headers['X-CSRF-Token'] = this.csrfToken

    const resp = await fetch(buildUrl(path, opts.query), {
      method,
      headers,
      body,
      credentials: 'include',
      signal: opts.signal,
    })

    if (resp.status === 401) {
      this.onUnauthorized()
      throw new ApiError(401, 'unauthorized', 'Session expired. Please sign in again.')
    }

    if (resp.status === 403 && isMutation && !retried) {
      const env = await parseEnvelope(resp)
      if (env?.error?.code === 'csrf_failed') {
        const fresh = await this.refreshCsrf()
        if (fresh) {
          this.csrfToken = fresh
          return this.send(path, opts, true)
        }
      }
      throw new ApiError(
        403,
        env?.error?.code ?? 'forbidden',
        env?.error?.message ?? 'Forbidden',
      )
    }

    if (!resp.ok) {
      const env = await parseEnvelope(resp)
      throw new ApiError(
        resp.status,
        env?.error?.code ?? 'error',
        env?.error?.message ?? `Request failed (${resp.status})`,
      )
    }
    return resp
  }

  async request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
    const resp = await this.send(path, opts, false)
    if (resp.status === 204) return undefined as T
    const text = await resp.text()
    if (!text) return undefined as T
    return JSON.parse(text) as T
  }

  get<T>(path: string, query?: RequestOptions['query'], signal?: AbortSignal): Promise<T> {
    return this.request<T>(path, { method: 'GET', query, signal })
  }

  post<T>(path: string, body?: unknown): Promise<T> {
    return this.request<T>(path, { method: 'POST', body })
  }

  del<T>(path: string): Promise<T> {
    return this.request<T>(path, { method: 'DELETE' })
  }

  // Raw response for a streaming/binary GET (audit NDJSON export).
  async getRaw(path: string, query?: RequestOptions['query']): Promise<Response> {
    return this.send(path, { method: 'GET', query }, false)
  }
}

export const api = new ApiClient()
