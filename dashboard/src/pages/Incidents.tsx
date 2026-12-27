import { keepPreviousData, useInfiniteQuery } from '@tanstack/react-query'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { get } from '../api/client'
import type { IncidentSummary, Page } from '../api/types'
import { StatsStrip } from '../components/StatsStrip'
import { Cell, Copy, Failure, Pill, Severity, StatusBadge, Table, When } from '../components/ui'
import { seconds, words } from '../format'

const FILTERS = ['', 'open', 'resolved', 'escalated']
const TRY = 'make chaos SCENARIO=bad-image-tag'

export function Incidents() {
  const [params, setParams] = useSearchParams()
  const status = params.get('status') ?? ''
  const namespace = params.get('namespace') ?? ''
  const query = useInfiniteQuery({
    queryKey: ['incidents', status, namespace],
    queryFn: ({ pageParam, signal }) => {
      const search = new URLSearchParams({ limit: '25' })
      if (status) search.set('status', status)
      if (namespace) search.set('namespace', namespace)
      if (pageParam) search.set('cursor', pageParam)
      return get<Page<IncidentSummary>>(`/incidents?${search}`, signal)
    },
    initialPageParam: '',
    getNextPageParam: (page) => page.next_cursor,
    refetchInterval: 5_000,
    placeholderData: keepPreviousData,
  })
  function set(name: string, value: string) {
    setParams(
      (old) => {
        if (value) old.set(name, value)
        else old.delete(name)
        return old
      },
      { replace: true },
    )
  }
  const incidents = query.data?.pages.flatMap((page) => page.items) ?? []
  const filtered = status || namespace
  return (
    <div className="space-y-4">
      <h1 className="sr-only">Incidents</h1>
      <StatsStrip />
      {query.error && <Failure error={query.error} retry={() => void query.refetch()} />}
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <div role="group" aria-label="Status" className="flex gap-1">
          {FILTERS.map((value) => (
            <button
              key={value}
              type="button"
              aria-pressed={status === value}
              onClick={() => set('status', value)}
              className="rounded px-3 py-1 capitalize aria-pressed:bg-neutral-900 aria-pressed:text-white dark:aria-pressed:bg-neutral-100 dark:aria-pressed:text-neutral-900"
            >
              {value || 'all'}
            </button>
          ))}
        </div>
        <input
          aria-label="Namespace"
          placeholder="Namespace"
          value={namespace}
          onChange={(event) => set('namespace', event.target.value.trim())}
          className="rounded border border-neutral-300 bg-white px-2 py-1 dark:border-neutral-700 dark:bg-neutral-900"
        />
      </div>
      {incidents.length > 0 && (
        <Table head={['Received', 'Alert', 'Target', 'Category', 'Status', 'Confidence', 'Diagnosed in']}>
          {incidents.map((incident) => (
            <Row key={incident.id} incident={incident} />
          ))}
        </Table>
      )}
      {query.isLoading && <p className="py-12 text-center text-sm text-neutral-500">Loading…</p>}
      {query.isSuccess && incidents.length === 0 && (
        <div className="rounded-lg border border-dashed border-neutral-300 py-12 text-center text-sm dark:border-neutral-700">
          {filtered ? (
            'No incidents match these filters.'
          ) : (
            <>
              No incidents yet. Break something: <code>{TRY}</code> <Copy text={TRY} />
            </>
          )}
        </div>
      )}
      {query.hasNextPage && (
        <button
          type="button"
          onClick={() => void query.fetchNextPage()}
          disabled={query.isFetchingNextPage}
          className="rounded border border-neutral-300 px-3 py-1.5 text-sm dark:border-neutral-700"
        >
          Load more
        </button>
      )}
    </div>
  )
}

function Row({ incident }: { incident: IncidentSummary }) {
  const navigate = useNavigate()
  const to = `/incidents/${incident.id}`
  return (
    // The link is for the keyboard and screen readers, the row is a bigger target for the mouse.
    <tr
      onClick={() => void navigate(to)}
      className="cursor-pointer hover:bg-neutral-50 dark:hover:bg-neutral-800/50"
    >
      <Cell>
        <When iso={incident.received_at} />
      </Cell>
      <Cell>
        <span className="flex items-center gap-2">
          <Severity severity={incident.severity} />
          <Link to={to} onClick={(event) => event.stopPropagation()} className="font-medium">
            {incident.alertname ?? 'Unknown'}
          </Link>
        </span>
      </Cell>
      <Cell>
        {incident.namespace}/{incident.deployment ?? '?'}
      </Cell>
      <Cell>{incident.category ? <Pill>{words(incident.category)}</Pill> : '–'}</Cell>
      <Cell>
        <StatusBadge status={incident.status} />
      </Cell>
      <Cell>{incident.confidence?.toFixed(2) ?? '–'}</Cell>
      <Cell>{seconds(incident.ttd_seconds)}</Cell>
    </tr>
  )
}
