import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Lock, Power, PowerOff } from 'lucide-react'
import { useId, useState } from 'react'

import { MIN_REASON_LENGTH } from '@/components/actions/ActionDialog'
import Panel from '@/components/common/Panel'
import StatusBadge from '@/components/common/StatusBadge'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Field, FieldLabel } from '@/components/ui/field'
import { Textarea } from '@/components/ui/textarea'
import { setWrites } from '@/lib/api'
import type { WriteState } from '@/lib/schemas'

function when(iso: string | null): string | null {
  if (!iso) return null
  const date = new Date(iso)
  return Number.isNaN(date.getTime())
    ? null
    : date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function errorText(error: unknown): string {
  const data = (error as { response?: { data?: { detail?: string } } })?.response?.data
  return data?.detail ?? (error instanceof Error ? error.message : String(error))
}

function summary(state: WriteState, on: boolean, expired: boolean): string {
  if (state.locked) {
    return on
      ? 'ARM_READ_ONLY=false is set where the app is deployed, so writes are always on.'
      : 'ARM_READ_ONLY=true is set where the app is deployed, so writes stay off.'
  }
  if (state.source === 'log_unavailable') return state.detail ?? 'Writes stay off.'
  if (on) {
    const until = state.expires_at
      ? ` They turn off by themselves at ${when(state.expires_at)}.`
      : ''
    return `Actions can scale, stop, restart and delete pods in this namespace.${until}`
  }
  if (expired) return `Writes turned off by themselves at ${when(state.expires_at)}.`
  return 'Every action is refused.'
}

/**
 * The write switch. Anyone signed in may flip it. It is recorded like an
 * action, with their name and reason, and writes turn themselves off again.
 */
export default function WritesPanel({ state, user }: { state: WriteState; user?: string | null }) {
  const [open, setOpen] = useState(false)
  const on = !state.read_only
  const expired = Boolean(
    state.source === 'switch' && state.expires_at && new Date(state.expires_at) <= new Date(),
  )
  const canSwitch = !state.locked && state.source !== 'log_unavailable'

  return (
    <Panel className="p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-sm font-semibold text-foreground">Writes</h2>
        <StatusBadge tone={on ? 'warn' : 'neutral'}>{on ? 'On' : 'Off'}</StatusBadge>
        {state.locked && (
          <StatusBadge tone="neutral">
            <Lock className="size-3" aria-hidden /> Set by deployment
          </StatusBadge>
        )}
        {canSwitch && (
          <Button
            className="ml-auto"
            variant={on ? 'outline' : 'default'}
            onClick={() => setOpen(true)}
          >
            {on ? <PowerOff /> : <Power />}
            {on ? 'Turn writes off' : 'Turn writes on'}
          </Button>
        )}
      </div>

      <p className="mt-2 text-sm text-foreground">{summary(state, on, expired)}</p>

      {state.changed_by && (
        <p className="mt-1 text-xs text-muted-foreground">
          Last turned {on || expired ? 'on' : 'off'} by {state.changed_by}, {when(state.changed_at)}
          {state.reason && `: ${state.reason}`}
        </p>
      )}

      {open && (
        <SwitchDialog
          enable={!on}
          hours={state.auto_off_hours}
          user={user}
          onClose={() => setOpen(false)}
        />
      )}
    </Panel>
  )
}

function SwitchDialog({
  enable,
  hours,
  user,
  onClose,
}: {
  enable: boolean
  hours: number
  user?: string | null
  onClose: () => void
}) {
  const [reason, setReason] = useState('')
  const reasonId = useId()
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: () => setWrites(enable, reason.trim()),
    onSuccess: async () => {
      // Every action button reads the write state, so refresh everything.
      await queryClient.invalidateQueries()
      onClose()
    },
  })
  const ready = reason.trim().length >= MIN_REASON_LENGTH && !mutation.isPending

  return (
    <Dialog open onOpenChange={(value) => !value && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{enable ? 'Turn writes on' : 'Turn writes off'}</DialogTitle>
          {user && <DialogDescription>Recorded as {user}</DialogDescription>}
        </DialogHeader>

        {enable && (
          <p className="text-sm text-foreground">
            Anyone using this app can then scale, stop, restart and delete pods in the namespace.
            Platform services and the database stay protected.
            {hours > 0 && ` Writes turn off by themselves after ${hours} hours.`}
          </p>
        )}

        <Field>
          <FieldLabel htmlFor={reasonId}>Reason</FieldLabel>
          <Textarea
            id={reasonId}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            maxLength={500}
            rows={2}
            placeholder={enable ? 'Freeing capacity before the Thursday demo' : 'Done for today'}
          />
        </Field>

        {mutation.error && (
          <p className="text-xs text-destructive-text">{errorText(mutation.error)}</p>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={!ready} onClick={() => mutation.mutate()}>
            {mutation.isPending ? 'Working' : enable ? 'Turn writes on' : 'Turn writes off'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
