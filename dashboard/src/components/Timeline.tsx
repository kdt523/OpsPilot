import { useState } from 'react'
import type { Step } from '../api/types'
import { words } from '../format'

const ICON: Record<Step['kind'], string> = {
  llm_call: '🧠',
  tool_call: '🔧',
  policy: '⚖️',
  action: '⚡',
  verify: '✅',
  note: '📝',
  error: '❗',
}

export function Timeline({ steps, receivedAt }: { steps: Step[]; receivedAt: string }) {
  if (!steps.length) return <p className="text-sm text-neutral-500">No steps yet.</p>
  return (
    <ol className="space-y-2">
      {steps.map((step) => (
        <TimelineStep key={step.step_no} step={step} receivedAt={receivedAt} />
      ))}
    </ol>
  )
}

function TimelineStep({ step, receivedAt }: { step: Step; receivedAt: string }) {
  const offset = (Date.parse(step.created_at) - Date.parse(receivedAt)) / 1000
  const facts = [
    step.latency_ms != null &&
      (step.latency_ms < 1000 ? `${step.latency_ms} ms` : `${(step.latency_ms / 1000).toFixed(1)} s`),
    step.kind === 'llm_call' &&
      step.tokens_in != null &&
      `${step.tokens_in.toLocaleString('en')} in, ${((step.tokens_out ?? 0) + (step.tokens_thinking ?? 0)).toLocaleString('en')} out tokens`,
  ].filter(Boolean)
  return (
    <li
      className={`rounded-md border px-3 py-2 text-sm ${
        step.ok
          ? 'border-neutral-200 dark:border-neutral-800'
          : 'border-red-400 dark:border-red-800'
      }`}
    >
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span role="img" aria-label={words(step.kind)} title={words(step.kind)}>
          {ICON[step.kind]}
        </span>
        <span className="font-medium">
          {(step.kind === 'llm_call' ? step.model : step.tool) ?? words(step.kind)}
        </span>
        {!step.ok && <span className="text-red-700 dark:text-red-300">failed</span>}
        <span className="ml-auto text-xs text-neutral-500 tabular-nums dark:text-neutral-400">
          {[...facts, `+${offset.toFixed(1)} s`].join(' · ')}
        </span>
      </div>
      {step.args && Object.keys(step.args).length > 0 && (
        <code className="mt-1 block text-xs break-all text-neutral-600 dark:text-neutral-400">
          {JSON.stringify(step.args)}
        </code>
      )}
      {step.result_excerpt && <Excerpt text={step.result_excerpt} />}
    </li>
  )
}

function Excerpt({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const long = text.length > 240 || text.split('\n').length > 3
  return (
    <div className="mt-1">
      <pre
        className={`font-mono text-xs break-all whitespace-pre-wrap text-neutral-700 dark:text-neutral-300 ${
          long && !open ? 'line-clamp-3' : ''
        }`}
      >
        {text}
      </pre>
      {long && (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className="mt-1 text-xs text-blue-700 underline dark:text-blue-300"
        >
          {open ? 'Show less' : 'Show more'}
        </button>
      )}
    </div>
  )
}
