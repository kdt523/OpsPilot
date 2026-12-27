import { useMutation, useQueryClient } from '@tanstack/react-query'
import { post } from '../api/client'
import type { Action } from '../api/types'
import { Cell, RiskBadge, StatusBadge, Table, When } from './ui'

export function ActionsTable({ actions }: { actions: Action[] }) {
  return (
    <Table head={['#', 'Action', 'Risk', 'Status', 'Decided by', 'Executed', 'Result']}>
      {actions.map((action) => (
        <tr key={action.id}>
          <Cell>{action.seq}</Cell>
          <Cell wide>
            <code className="text-xs">
              {action.tool} {action.namespace}/{action.deployment}
              {Object.keys(action.args).length > 0 && ` ${JSON.stringify(action.args)}`}
            </code>
            {action.rationale && (
              <p className="mt-1 text-neutral-600 dark:text-neutral-400">{action.rationale}</p>
            )}
            {action.status === 'awaiting_approval' && <Decision action={action} />}
          </Cell>
          <Cell>
            <RiskBadge risk={action.risk} />
            <p className="mt-1 text-xs text-neutral-500 dark:text-neutral-400">
              {action.policy_reason}
            </p>
          </Cell>
          <Cell>
            <StatusBadge status={action.status} />
          </Cell>
          <Cell>{action.decided_by ?? '–'}</Cell>
          <Cell>{action.executed_at ? <When iso={action.executed_at} /> : '–'}</Cell>
          <Cell wide>
            {action.error ? (
              <span className="text-red-700 dark:text-red-300">{action.error}</span>
            ) : action.result ? (
              <code className="text-xs break-all">{JSON.stringify(action.result)}</code>
            ) : (
              '–'
            )}
          </Cell>
        </tr>
      ))}
    </Table>
  )
}

function Decision({ action }: { action: Action }) {
  const queries = useQueryClient()
  const decide = useMutation({
    mutationFn: (decision: 'approved' | 'rejected') =>
      post<Action>(`/actions/${action.id}/decision`, { decision }),
    onSettled: () => queries.invalidateQueries({ queryKey: ['incident'] }),
  })
  // Stays disabled after success, until the new status arrives.
  const busy = decide.isPending || decide.isSuccess
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <button
        type="button"
        disabled={busy}
        onClick={() => decide.mutate('approved')}
        className="rounded bg-green-700 px-3 py-1 font-medium text-white disabled:opacity-50"
      >
        Approve
      </button>
      <button
        type="button"
        disabled={busy}
        onClick={() => decide.mutate('rejected')}
        className="rounded border border-neutral-300 px-3 py-1 font-medium disabled:opacity-50 dark:border-neutral-700"
      >
        Reject
      </button>
      {decide.error && (
        <span role="alert" className="text-red-700 dark:text-red-300">
          {decide.error.message}
        </span>
      )}
    </div>
  )
}
