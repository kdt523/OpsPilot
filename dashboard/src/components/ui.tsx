import { useState, type ReactNode } from 'react'
import type { ActionStatus, IncidentStatus, IncidentSummary } from '../api/types'
import { utc, ago, words } from '../format'

const BLUE = 'bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-200'
const INDIGO = 'bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200'
const AMBER = 'bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200'
const GREEN = 'bg-green-100 text-green-800 dark:bg-green-950 dark:text-green-200'
const RED = 'bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-200'
const GRAY = 'bg-neutral-100 text-neutral-700 dark:bg-neutral-800 dark:text-neutral-300'

const STATUS: Record<IncidentStatus | ActionStatus, string> = {
  received: BLUE,
  investigating: BLUE,
  diagnosed: INDIGO,
  remediating: INDIGO,
  verifying: INDIGO,
  awaiting_approval: AMBER,
  resolved: GREEN,
  escalated: RED,
  proposed: BLUE,
  approved: INDIGO,
  executed: GREEN,
  blocked: RED,
  failed: RED,
  rejected: GRAY,
  expired: GRAY,
}
const RISK = { auto: GREEN, approval: AMBER, denied: RED }

function Badge({ color, pulse, children }: { color: string; pulse?: boolean; children: ReactNode }) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium whitespace-nowrap ${color}`}
    >
      {pulse && <span className="size-1.5 rounded-full bg-current motion-safe:animate-pulse" />}
      {children}
    </span>
  )
}

export function StatusBadge({ status }: { status: IncidentStatus | ActionStatus }) {
  return (
    <Badge color={STATUS[status] ?? GRAY} pulse={status === 'received' || status === 'investigating'}>
      {words(status)}
    </Badge>
  )
}

export const RiskBadge = ({ risk }: { risk: keyof typeof RISK }) => (
  <Badge color={RISK[risk] ?? GRAY}>{risk}</Badge>
)

export const Pill = ({ children }: { children: ReactNode }) => <Badge color={GRAY}>{children}</Badge>

export const Verdict = ({ ok }: { ok: boolean | null }) =>
  ok === null ? <>–</> : <Badge color={ok ? GREEN : RED}>{ok ? '✓ yes' : '✗ no'}</Badge>

const SEVERITY = { critical: 'bg-red-600', warning: 'bg-amber-500', info: 'bg-blue-500' }

export function Severity({ severity }: { severity: IncidentSummary['severity'] }) {
  if (!severity) return null
  return (
    <span
      role="img"
      aria-label={`severity ${severity}`}
      title={severity}
      className={`inline-block size-2 shrink-0 rounded-full ${SEVERITY[severity]}`}
    />
  )
}

export const When = ({ iso }: { iso: string }) => (
  <time dateTime={iso} title={utc(iso)} className="whitespace-nowrap">
    {ago(iso)}
  </time>
)

export function Card({ title, children }: { title?: string; children: ReactNode }) {
  return (
    <section className="rounded-lg border border-neutral-200 bg-white p-4 dark:border-neutral-800 dark:bg-neutral-900">
      {title && <h2 className="mb-3 text-sm font-semibold">{title}</h2>}
      {children}
    </section>
  )
}

export function Failure({ error, retry }: { error: Error; retry?: () => void }) {
  return (
    <div
      role="alert"
      className="flex items-center justify-between gap-4 rounded-lg border border-red-300 bg-red-50 px-4 py-3 text-sm text-red-800 dark:border-red-900 dark:bg-red-950 dark:text-red-200"
    >
      <span>
        {error instanceof TypeError || /^HTTP 5/.test(error.message)
          ? 'API unreachable'
          : error.message}
      </span>
      {retry && (
        <button type="button" onClick={retry} className="font-medium underline">
          Retry
        </button>
      )}
    </div>
  )
}

export function Copy({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <button
      type="button"
      className="rounded border border-neutral-300 px-2 py-0.5 text-xs dark:border-neutral-700"
      onClick={() => {
        // Not available on plain-HTTP origins other than localhost.
        void navigator.clipboard?.writeText(text).then(() => setCopied(true))
      }}
    >
      {copied ? 'Copied' : 'Copy'}
    </button>
  )
}

export function Table({ head, children }: { head: string[]; children: ReactNode }) {
  return (
    <div className="overflow-x-auto rounded-lg border border-neutral-200 bg-white dark:border-neutral-800 dark:bg-neutral-900">
      <table className="w-full text-left text-sm tabular-nums">
        <thead className="border-b border-neutral-200 text-xs text-neutral-500 dark:border-neutral-800 dark:text-neutral-400">
          <tr>
            {head.map((name) => (
              <th key={name} scope="col" className="px-3 py-2 font-medium whitespace-nowrap">
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-neutral-100 dark:divide-neutral-800">{children}</tbody>
      </table>
    </div>
  )
}

export const Cell = ({ children, wide }: { children?: ReactNode; wide?: boolean }) => (
  <td className={`px-3 py-2 align-top ${wide ? 'min-w-64' : ''}`}>{children}</td>
)
