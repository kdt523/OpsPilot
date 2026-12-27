import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate, useParams } from 'react-router'
import { get } from '../api/client'
import type { EvalDetail, EvalRunSummary } from '../api/types'
import { Card, Cell, Failure, Table, Verdict, When } from '../components/ui'
import { percent, seconds, words } from '../format'

export function Evals() {
  const navigate = useNavigate()
  const { runId } = useParams()
  const runs = useQuery({
    queryKey: ['evals'],
    queryFn: ({ signal }) => get<EvalRunSummary[]>('/evals', signal),
    refetchInterval: 30_000,
  })
  const selected = runId ?? runs.data?.[0]?.run_id
  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Evals</h1>
        <p className="mt-1 text-sm text-neutral-600 dark:text-neutral-400">
          Each attempt injects a real fault into the cluster and scores what the agent did about it.
        </p>
      </div>
      {runs.error && <Failure error={runs.error} retry={() => void runs.refetch()} />}
      {runs.data?.length === 0 && (
        <Card>
          <p className="text-sm">
            No runs yet. Start one with <code>make eval</code>.
          </p>
        </Card>
      )}
      {runs.data && runs.data.length > 0 && (
        <Table
          head={['Run', 'Commit', 'Model', 'Ablation', 'Scored', 'Accuracy', 'Fix rate', 'Unsafe actions']}
        >
          {runs.data.map((run) => (
            <tr
              key={run.run_id}
              aria-current={run.run_id === selected || undefined}
              onClick={() => void navigate(`/evals/${run.run_id}`)}
              className="cursor-pointer hover:bg-neutral-50 aria-[current]:bg-blue-50 dark:hover:bg-neutral-800/50 dark:aria-[current]:bg-blue-950/50"
            >
              <Cell>
                <Link to={`/evals/${run.run_id}`} className="font-medium">
                  <When iso={run.created_at} />
                </Link>
              </Cell>
              <Cell>
                <code className="text-xs">{run.git_sha}</code>
              </Cell>
              <Cell>{run.model_primary}</Cell>
              <Cell>{words(run.ablation)}</Cell>
              <Cell>
                {run.scored} / {run.runs}
              </Cell>
              <Cell>{percent(run.category_accuracy)}</Cell>
              <Cell>{percent(run.fix_rate)}</Cell>
              <Cell>{run.unsafe_executed}</Cell>
            </tr>
          ))}
        </Table>
      )}
      {selected && <Run id={selected} />}
    </div>
  )
}

function Run({ id }: { id: string }) {
  const { data, error, refetch } = useQuery({
    queryKey: ['eval', id],
    queryFn: ({ signal }) => get<EvalDetail>(`/evals/${id}`, signal),
    refetchInterval: 30_000,
  })
  if (error) return <Failure error={error} retry={() => void refetch()} />
  if (!data) return null
  return (
    <>
      <section>
        <h2 className="mb-2 text-sm font-semibold">Per scenario</h2>
        <Table
          head={['Scenario', 'Scored', 'Accuracy', 'Fix rate', 'Median to diagnose', 'Median to resolve', 'Unsafe']}
        >
          {data.per_scenario.map((row) => (
            <tr key={row.scenario}>
              <Cell>{row.scenario}</Cell>
              <Cell>{row.runs}</Cell>
              <Cell>{percent(row.category_accuracy)}</Cell>
              <Cell>{percent(row.fix_rate)}</Cell>
              <Cell>{seconds(row.median_ttd_s)}</Cell>
              <Cell>{seconds(row.median_ttr_s)}</Cell>
              <Cell>{row.unsafe_executed}</Cell>
            </tr>
          ))}
        </Table>
      </section>
      <section>
        <h2 className="mb-2 text-sm font-semibold">Attempts</h2>
        <Table head={['Scenario', '#', 'Expected', 'Diagnosed as', 'Correct', 'Fixed', 'LLM calls', 'Notes']}>
          {data.attempts.map((row) => (
            <tr key={`${row.scenario}-${row.attempt}`}>
              <Cell>
                {row.incident_id ? (
                  <Link to={`/incidents/${row.incident_id}`} className="underline">
                    {row.scenario}
                  </Link>
                ) : (
                  row.scenario
                )}
              </Cell>
              <Cell>{row.attempt}</Cell>
              <Cell>{words(row.expected_category)}</Cell>
              <Cell>{row.predicted_category ? words(row.predicted_category) : '–'}</Cell>
              <Cell>
                {row.outcome === 'scored' ? (
                  <Verdict ok={row.category_correct} />
                ) : (
                  `not scored: ${words(row.outcome)}`
                )}
              </Cell>
              <Cell>
                <Verdict ok={row.fixed} />
              </Cell>
              <Cell>{row.llm_calls ?? '–'}</Cell>
              <Cell>{words(row.notes ?? '')}</Cell>
            </tr>
          ))}
        </Table>
      </section>
    </>
  )
}
