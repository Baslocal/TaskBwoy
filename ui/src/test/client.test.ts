import { describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError } from '../api/client'

function okJson(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('ApiClient', () => {
  it('attaches X-CSRF-Token and credentials:include on mutations', async () => {
    const client = new ApiClient()
    client.setCsrf('csrf-xyz')
    const fetchMock = vi.fn(async () => okJson({ id: 't1' }, 201))
    vi.stubGlobal('fetch', fetchMock)

    await client.post('/v1/tasks', { title: 'x' })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/v1/tasks')
    expect(init.method).toBe('POST')
    expect(init.credentials).toBe('include')
    const headers = init.headers as Record<string, string>
    expect(headers['X-CSRF-Token']).toBe('csrf-xyz')
    expect(headers['Content-Type']).toBe('application/json')
    expect(init.body).toBe(JSON.stringify({ title: 'x' }))
  })

  it('does not attach X-CSRF-Token on GET but still sends credentials', async () => {
    const client = new ApiClient()
    client.setCsrf('csrf-xyz')
    const fetchMock = vi.fn(async () => okJson({ tasks: [] }))
    vi.stubGlobal('fetch', fetchMock)

    await client.get('/v1/tasks')

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(init.credentials).toBe('include')
    const headers = (init.headers ?? {}) as Record<string, string>
    expect(headers['X-CSRF-Token']).toBeUndefined()
  })

  it('invokes onUnauthorized and throws on 401', async () => {
    const client = new ApiClient()
    const onUnauthorized = vi.fn()
    client.onUnauthorized = onUnauthorized
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => okJson({ error: { code: 'unauthorized', message: 'nope' } }, 401)),
    )

    await expect(client.get('/v1/tasks')).rejects.toBeInstanceOf(ApiError)
    expect(onUnauthorized).toHaveBeenCalledTimes(1)
  })

  it('refreshes CSRF and retries once on csrf_failed', async () => {
    const client = new ApiClient()
    client.setCsrf('stale')
    client.refreshCsrf = vi.fn(async () => 'fresh')
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        okJson({ error: { code: 'csrf_failed', message: 'bad csrf' } }, 403),
      )
      .mockResolvedValueOnce(okJson({ ok: true }, 200))
    vi.stubGlobal('fetch', fetchMock)

    await client.post('/v1/system/lockdown', { reason: 'x' })

    expect(client.refreshCsrf).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    const [, secondInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit]
    const headers = secondInit.headers as Record<string, string>
    expect(headers['X-CSRF-Token']).toBe('fresh')
  })

  it('surfaces the error envelope message for other failures', async () => {
    const client = new ApiClient()
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        okJson({ error: { code: 'duplicate_credential', message: 'already exists' } }, 409),
      ),
    )
    await expect(client.post('/v1/credentials', {})).rejects.toMatchObject({
      code: 'duplicate_credential',
      message: 'already exists',
      status: 409,
    })
  })
})
