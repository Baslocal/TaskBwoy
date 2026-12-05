import { describe, expect, it } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { AuthProvider, useAuth } from '../auth/AuthContext'
import { Login } from '../screens/Login'
import { installFetchMock, jsonResponse } from './testUtils'

function Harness(): ReactNode {
  const { phase, displayName } = useAuth()
  return (
    <div>
      <div data-testid="phase">{phase}</div>
      <div data-testid="name">{displayName ?? ''}</div>
      {phase === 'authed' ? <div>welcome</div> : <Login />}
    </div>
  )
}

function renderHarness() {
  return render(
    <AuthProvider>
      <Harness />
    </AuthProvider>,
  )
}

describe('Login', () => {
  it('signs in on a valid token and flips app state to authed', async () => {
    installFetchMock({
      // Bootstrap whoami: not yet authenticated.
      'GET /v1/session': () =>
        jsonResponse({ error: { code: 'unauthorized', message: 'auth required' } }, 401),
      'POST /v1/session': () =>
        jsonResponse({
          csrf_token: 'csrf-1',
          expires_at: '2026-12-01T00:00:00Z',
          display_name: 'Operator One',
        }),
    })
    renderHarness()

    await waitFor(() => expect(screen.getByTestId('phase')).toHaveTextContent('anon'))

    await userEvent.type(screen.getByLabelText('Operator API token'), 'good-token')
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }))

    await waitFor(() => expect(screen.getByTestId('phase')).toHaveTextContent('authed'))
    expect(screen.getByTestId('name')).toHaveTextContent('Operator One')
    expect(screen.getByText('welcome')).toBeInTheDocument()
  })

  it('shows "invalid token" on a 401 login', async () => {
    installFetchMock({
      'GET /v1/session': () =>
        jsonResponse({ error: { code: 'unauthorized', message: 'auth required' } }, 401),
      'POST /v1/session': () =>
        jsonResponse({ error: { code: 'unauthorized', message: 'invalid API token' } }, 401),
    })
    renderHarness()

    await waitFor(() => expect(screen.getByTestId('phase')).toHaveTextContent('anon'))

    await userEvent.type(screen.getByLabelText('Operator API token'), 'bad-token')
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }))

    await waitFor(() => expect(screen.getByText('invalid token')).toBeInTheDocument())
    expect(screen.getByTestId('phase')).toHaveTextContent('anon')
  })
})
