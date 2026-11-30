import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import WritesPanel from '@/components/settings/WritesPanel'
import * as api from '@/lib/api'
import type { WriteState } from '@/lib/schemas'
import { renderWithProviders } from '@/test/render'

const off: WriteState = {
  read_only: true,
  source: 'default',
  locked: false,
  changed_by: null,
  changed_at: null,
  reason: null,
  expires_at: null,
  auto_off_hours: 8,
  detail: null,
}

describe('WritesPanel', () => {
  it('turns writes on only with a reason, and records it as the signed-in user', async () => {
    const set = vi.spyOn(api, 'setWrites').mockResolvedValue()
    const user = userEvent.setup()
    renderWithProviders(<WritesPanel state={off} user="local:tester" />)

    expect(screen.getByText('Every action is refused.')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Turn writes on' }))
    expect(screen.getByText('Recorded as local:tester')).toBeInTheDocument()
    expect(screen.getByText(/turn off by themselves after 8 hours/)).toBeInTheDocument()

    const confirm = screen.getAllByRole('button', { name: 'Turn writes on' }).at(-1)!
    expect(confirm).toBeDisabled()
    await user.type(screen.getByLabelText('Reason'), 'demo prep')
    await user.click(confirm)
    expect(set).toHaveBeenCalledWith(true, 'demo prep')
  })

  it('offers no switch when the deployment decides', () => {
    renderWithProviders(<WritesPanel state={{ ...off, source: 'deployment', locked: true }} />)
    expect(screen.getByText('Set by deployment')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Turn writes/ })).not.toBeInTheDocument()
  })

  it('says who turned writes on and when they turn off', () => {
    renderWithProviders(
      <WritesPanel
        state={{
          ...off,
          read_only: false,
          source: 'switch',
          changed_by: 'paul',
          changed_at: '2026-11-13T09:00:00Z',
          reason: 'demo prep',
          expires_at: '2999-01-01T00:00:00Z',
        }}
      />,
    )
    expect(screen.getByText(/turn off by themselves at/)).toBeInTheDocument()
    expect(screen.getByText(/Last turned on by paul/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Turn writes off' })).toBeInTheDocument()
  })
})
