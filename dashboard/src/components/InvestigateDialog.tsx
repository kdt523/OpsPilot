import { useMutation } from '@tanstack/react-query'
import { useEffect, useRef, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router'
import { ApiError, post } from '../api/client'
import type { IncidentSummary } from '../api/types'

const FIELD =
  'mt-1 w-full rounded border border-neutral-300 bg-white px-2 py-1.5 text-sm dark:border-neutral-700 dark:bg-neutral-950'

export function InvestigateDialog({ onClose }: { onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const navigate = useNavigate()
  const start = useMutation({
    mutationFn: (body: unknown) => post<IncidentSummary>('/incidents/manual', body),
    onSuccess: (incident) => {
      onClose()
      void navigate(`/incidents/${incident.id}`)
    },
  })
  useEffect(() => dialog.current?.showModal(), [])

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    start.mutate(Object.fromEntries(new FormData(event.currentTarget)))
  }
  const existing = start.error instanceof ApiError ? start.error.body.incident_id : undefined
  return (
    <dialog
      ref={dialog}
      onClose={onClose}
      aria-labelledby="investigate-title"
      className="m-auto w-full max-w-md rounded-lg bg-white p-5 text-inherit backdrop:bg-black/50 dark:bg-neutral-900"
    >
      <h2 id="investigate-title" className="font-semibold">
        Investigate a deployment
      </h2>
      <form onSubmit={submit} className="mt-4 space-y-3 text-sm">
        <label className="block">
          Namespace
          <input name="namespace" defaultValue="demo" required className={FIELD} />
        </label>
        <label className="block">
          Deployment
          <input
            name="deployment"
            required
            autoFocus
            pattern="[a-z0-9\-]{1,63}"
            title="lowercase letters, digits and dashes"
            placeholder="orders"
            className={FIELD}
          />
        </label>
        <label className="block">
          What did you notice?
          <textarea
            name="description"
            rows={3}
            maxLength={2000}
            placeholder="Checkout is slow since 10:00"
            className={FIELD}
          />
        </label>
        {start.error && (
          <p role="alert" className="text-red-700 dark:text-red-300">
            {start.error.message}{' '}
            {existing && (
              <Link to={`/incidents/${existing}`} onClick={onClose} className="underline">
                Open it
              </Link>
            )}
          </p>
        )}
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" onClick={onClose} className="rounded px-3 py-1.5">
            Cancel
          </button>
          <button
            type="submit"
            disabled={start.isPending}
            className="rounded bg-blue-700 px-3 py-1.5 font-medium text-white disabled:opacity-50"
          >
            {start.isPending ? 'Starting…' : 'Investigate'}
          </button>
        </div>
      </form>
    </dialog>
  )
}
