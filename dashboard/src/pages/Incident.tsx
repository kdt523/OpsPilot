import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { useParams } from 'react-router'
import { get } from '../api/client'
import type { IncidentDetail } from '../api/types'
import { ActionsTable } from '../components/ActionsTable'
import { Timeline } from '../components/Timeline'
import { Card, Failure, Pill, StatusBadge, When } from '../components/ui'
import { percent, seconds, words } from '../format'

/** The ticket link is added just after the end, so polling goes on for another half minute. */
function pollEvery(incident: IncidentDetail | undefined): number | false {
  const ended = incident?.resolved_at ?? incident?.escalated_at
  return ended && Date.now() - Date.parse(ended) > 30_000 ? false : 3_000
}

function grafanaUrl(incident: IncidentDetail): string {
  const start = Date.parse(incident.received_at)
  const end = Date.parse(incident.resolved_at ?? incident.escalated_at ?? '') || start + 900_000
  const expr = `sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="${incident.namespace}"}[5m]))`
  const panes = {
    a: {
      datasource: 'prometheus',
      queries: [{ refId: 'A', expr, datasource: { type: 'prometheus', uid: 'prometheus' } }],
      range: { from: `${start - 900_000}`, to: `${end + 300_000}` },
    },
  }
  return `/grafana/explore?schemaVersion=1&panes=${encodeURIComponent(JSON.stringify(panes))}`
}

export function Incident() {
  const { id = '' } = useParams()
  const query = useQuery({
    queryKey: ['incident', id],
    queryFn: ({ signal }) => get<IncidentDetail>(`/incidents/${id}`, signal),
    refetchInterval: ({ state }) => pollEvery(state.data),
  })
  const incident = query.data
  if (query.error && !incident)
    return <Failure error={query.error} retry={() => void query.refetch()} />
  if (!incident) return <p className="py-12 text-center text-sm text-neutral-500">Loading…</p>
  return (
    <div className="space-y-4">
      {query.error && <Failure error={query.error} retry={() => void query.refetch()} />}
      <header>
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-xl font-semibold">{incident.alertname ?? 'Incident'}</h1>
          <span className="text-neutral-600 dark:text-neutral-400">
            {incident.namespace}/{incident.deployment ?? '?'}
          </span>
          <StatusBadge status={incident.status} />
        </div>
        <dl className="mt-2 flex flex-wrap gap-x-6 gap-y-1 text-sm">
          <Fact name="Source">{incident.source}</Fact>
          <Fact name="Received">
            <When iso={incident.received_at} />
          </Fact>
          <Fact name="Diagnosed in">{seconds(incident.ttd_seconds)}</Fact>
          <Fact name="Resolved in">{seconds(incident.ttr_seconds)}</Fact>
          <Fact name="LLM">
            {incident.total_llm_calls} calls, {incident.total_tokens.toLocaleString('en')} tokens
          </Fact>
          {incident.ticket_url?.startsWith('https://') && (
            <External href={incident.ticket_url}>GitHub issue</External>
          )}
          <External href={grafanaUrl(incident)}>Grafana</External>
        </dl>
      </header>

      {incident.status === 'escalated' && (
        <p className="rounded-lg border border-red-300 bg-red-50 px-4 py-3 text-sm text-red-800 dark:border-red-900 dark:bg-red-950 dark:text-red-200">
          <strong>Needs a human.</strong> {words(incident.escalation_reason ?? 'No reason recorded')}
        </p>
      )}
      {incident.description && <Card title="Reported">{incident.description}</Card>}

      <Card title="Diagnosis">
        {incident.root_cause ? (
          <div className="space-y-3 text-sm">
            <div className="flex flex-wrap items-center gap-3">
              {incident.category && <Pill>{words(incident.category)}</Pill>}
              {incident.confidence !== null && (
                <span className="flex items-center gap-2">
                  <meter
                    min={0}
                    max={1}
                    value={incident.confidence}
                    aria-label="Confidence"
                    className="confidence"
                  />
                  {percent(incident.confidence)} confident
                </span>
              )}
            </div>
            <p className="text-base">{incident.root_cause}</p>
            {incident.evidence && incident.evidence.length > 0 && (
              <ul className="space-y-1 border-l-2 border-neutral-300 pl-3 text-neutral-700 dark:border-neutral-700 dark:text-neutral-300">
                {incident.evidence.map((quote) => (
                  <li key={quote} className="break-words">
                    {quote}
                  </li>
                ))}
              </ul>
            )}
            {incident.summary && <p>{incident.summary}</p>}
          </div>
        ) : (
          <p className="text-sm text-neutral-500">
            {incident.status === 'escalated' ? 'No diagnosis was reached.' : 'Still investigating…'}
          </p>
        )}
      </Card>

      {incident.actions.length > 0 && (
        <section>
          <h2 className="mb-2 text-sm font-semibold">Actions</h2>
          <ActionsTable actions={incident.actions} />
        </section>
      )}

      <Card title="Timeline">
        <Timeline steps={incident.steps} receivedAt={incident.received_at} />
      </Card>

      {Object.keys(incident.alert_labels).length > 0 && (
        <details className="rounded-lg border border-neutral-200 bg-white p-4 text-sm dark:border-neutral-800 dark:bg-neutral-900">
          <summary className="cursor-pointer font-semibold">Raw alert</summary>
          <pre className="mt-3 overflow-x-auto text-xs">
            {JSON.stringify(
              { labels: incident.alert_labels, annotations: incident.alert_annotations },
              null,
              2,
            )}
          </pre>
        </details>
      )}
    </div>
  )
}

const Fact = ({ name, children }: { name: string; children: ReactNode }) => (
  <div className="flex gap-1.5">
    <dt className="text-neutral-500 dark:text-neutral-400">{name}</dt>
    <dd>{children}</dd>
  </div>
)

const External = ({ href, children }: { href: string; children: ReactNode }) => (
  <a
    href={href}
    target="_blank"
    rel="noreferrer"
    className="text-blue-700 underline dark:text-blue-300"
  >
    {children}
  </a>
)
