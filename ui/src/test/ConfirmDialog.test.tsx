import { describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { ConfirmProvider, useConfirm } from '../components/ConfirmDialog'

function DangerButton({ onConfirmed }: { onConfirmed: () => void }): ReactNode {
  const confirm = useConfirm()
  return (
    <button
      type="button"
      onClick={async () => {
        const ok = await confirm({
          title: 'Delete thing',
          message: 'Really delete?',
          // Distinct from the trigger label so the dialog's button is unambiguous.
          confirmLabel: 'Confirm delete',
          danger: true,
        })
        if (ok) onConfirmed()
      }}
    >
      Delete
    </button>
  )
}

describe('ConfirmDialog', () => {
  it('gates a destructive action behind an in-app confirmation', async () => {
    const action = vi.fn()
    render(
      <ConfirmProvider>
        <DangerButton onConfirmed={action} />
      </ConfirmProvider>,
    )

    // Triggering the action opens the dialog but does NOT run it yet.
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(action).not.toHaveBeenCalled()

    // Cancelling leaves the action un-run and closes the dialog.
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(action).not.toHaveBeenCalled()

    // Confirming runs the action exactly once.
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    await userEvent.click(screen.getByRole('button', { name: 'Confirm delete' }))
    await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  })
})
