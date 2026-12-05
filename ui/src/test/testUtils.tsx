import { vi } from 'vitest'

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

export type RouteHandler = (url: string, init: RequestInit) => Response | Promise<Response>

// A fetch mock that dispatches by "METHOD path" (path without query string). The
// first matching key wins; an unmatched request resolves to 404 so a forgotten
// route surfaces loudly rather than hanging.
export function installFetchMock(routes: Record<string, RouteHandler | unknown>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = (init?.method ?? 'GET').toUpperCase()
    const path = url.split('?')[0]
    const key = `${method} ${path}`
    const handler = routes[key]
    if (handler === undefined) {
      return jsonResponse({ error: { code: 'not_found', message: `no mock for ${key}` } }, 404)
    }
    if (typeof handler === 'function') {
      return (handler as RouteHandler)(url, init ?? {})
    }
    return jsonResponse(handler)
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}
