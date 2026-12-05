import { describe, expect, it } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { Credentials } from '../screens/Credentials'
import { ConfirmProvider } from '../components/ConfirmDialog'
import { installFetchMock, jsonResponse } from './testUtils'

describe('Credentials screen', () => {
  it('shows metadata only and never a value or a reveal control', async () => {
    installFetchMock({
      'GET /v1/credentials': () =>
        jsonResponse({
          credentials: [
            {
              name: 'db-login',
              kind: 'password',
              bound_origins: ['https://example.com'],
              created_at: '2026-10-01T00:00:00Z',
              deleted_at: null,
              last_used_at: null,
              // A hostile extra field the UI must never surface.
              value: 'SUPER_SECRET_VALUE',
            },
          ],
        }),
    })

    render(
      <ConfirmProvider>
        <Credentials />
      </ConfirmProvider>,
    )

    await waitFor(() => expect(screen.getByText('db-login')).toBeInTheDocument())

    // No secret value is rendered anywhere.
    expect(screen.queryByText(/SUPER_SECRET_VALUE/)).toBeNull()
    // No reveal / show-value affordance exists.
    expect(screen.queryByRole('button', { name: /reveal|show value|show secret/i })).toBeNull()

    // The add-form value field is a password input submitted once, never read back.
    const valueInput = screen.getByLabelText('Value') as HTMLInputElement
    expect(valueInput.type).toBe('password')
  })

  it('shows "Credential Broker not configured" on a 503', async () => {
    installFetchMock({
      'GET /v1/credentials': () =>
        jsonResponse(
          { error: { code: 'credentials_unavailable', message: 'credential Broker not configured' } },
          503,
        ),
    })

    render(
      <ConfirmProvider>
        <Credentials />
      </ConfirmProvider>,
    )

    await waitFor(() =>
      expect(screen.getByText('Credential Broker not configured.')).toBeInTheDocument(),
    )
  })
})
