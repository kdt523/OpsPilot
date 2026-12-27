import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import { get } from '../api/client'
import type { Stats } from '../api/types'
import { percent, seconds } from '../format'

export function StatsStrip() {
  const { data } = useQuery({
    queryKey: ['stats'],
    queryFn: ({ signal }) => get<Stats>('/stats', signal),
    refetchInterval: 10_000,
  })
  const tiles: [string, string, string?][] = [
    ['Incidents, 24 h', `${data?.incidents_24h ?? '–'}`],
    ['Resolved', `${data?.resolved_24h ?? '–'}`],
    ['Escalated', `${data?.escalated_24h ?? '–'}`],
    ['Open now', `${data?.open_now ?? '–'}`],
    ['Median time to diagnose', seconds(data?.median_ttd_s)],
    ['LLM calls today', data ? `${data.llm_calls_today} / ${data.llm_daily_cap}` : '–'],
  ]
  const run = data?.latest_eval
  return (
    <dl className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border border-neutral-200 bg-neutral-200 sm:grid-cols-4 lg:grid-cols-8 dark:border-neutral-800 dark:bg-neutral-800">
      {tiles.map(([label, value]) => (
        <Tile key={label} label={label} value={value} />
      ))}
      <Tile label="Eval accuracy" value={percent(run?.category_accuracy)} to={run?.run_id} />
      <Tile label="Eval fix rate" value={percent(run?.fix_rate)} to={run?.run_id} />
    </dl>
  )
}

function Tile({ label, value, to }: { label: string; value: string; to?: string }) {
  return (
    <div className="flex flex-col justify-between gap-1 bg-white p-3 dark:bg-neutral-900">
      <dt className="text-xs text-neutral-500 dark:text-neutral-400">{label}</dt>
      <dd className="text-xl font-semibold whitespace-nowrap">
        {to ? (
          <Link to={`/evals/${to}`} className="hover:underline">
            {value}
          </Link>
        ) : (
          value
        )}
      </dd>
    </div>
  )
}
