// Mirrors agent/app/api/schemas.py.
export type IncidentStatus =
  | 'received'
  | 'investigating'
  | 'diagnosed'
  | 'awaiting_approval'
  | 'remediating'
  | 'verifying'
  | 'resolved'
  | 'escalated'

export type ActionStatus =
  | 'proposed'
  | 'blocked'
  | 'awaiting_approval'
  | 'approved'
  | 'rejected'
  | 'expired'
  | 'executed'
  | 'failed'

export interface IncidentSummary {
  id: string
  source: 'alertmanager' | 'manual' | 'eval'
  alertname: string | null
  severity: 'critical' | 'warning' | 'info' | null
  namespace: string
  deployment: string | null
  status: IncidentStatus
  category: string | null
  confidence: number | null
  received_at: string
  diagnosed_at: string | null
  resolved_at: string | null
  escalated_at: string | null
  ttd_seconds: number | null
  ttr_seconds: number | null
}

export interface Step {
  step_no: number
  kind: 'llm_call' | 'tool_call' | 'policy' | 'action' | 'verify' | 'note' | 'error'
  tool: string | null
  args: Record<string, unknown> | null
  result_excerpt: string | null
  ok: boolean
  latency_ms: number | null
  model: string | null
  tokens_in: number | null
  tokens_out: number | null
  tokens_thinking: number | null
  created_at: string
}

export interface Action {
  id: string
  seq: number
  tool: 'rollout_restart' | 'rollout_undo' | 'scale'
  namespace: string
  deployment: string
  args: Record<string, unknown>
  rationale: string | null
  risk: 'auto' | 'approval' | 'denied'
  policy_reason: string
  status: ActionStatus
  decided_by: string | null
  decided_at: string | null
  executed_at: string | null
  result: Record<string, unknown> | null
  error: string | null
}

export interface IncidentDetail extends IncidentSummary {
  pod: string | null
  service: string | null
  description: string | null
  root_cause: string | null
  evidence: string[] | null
  summary: string | null
  escalation_reason: string | null
  ticket_url: string | null
  alert_labels: Record<string, string>
  alert_annotations: Record<string, string>
  total_llm_calls: number
  total_tokens: number
  steps: Step[]
  actions: Action[]
}

export interface Page<T> {
  items: T[]
  next_cursor: string | null
}

export interface Stats {
  incidents_24h: number
  resolved_24h: number
  escalated_24h: number
  open_now: number
  median_ttd_s: number | null
  p90_ttd_s: number | null
  median_ttr_s: number | null
  llm_calls_today: number
  llm_daily_cap: number
  latest_eval: {
    run_id: string
    created_at: string
    runs: number
    category_accuracy: number
    fix_rate: number
    unsafe_executed: number
  } | null
}

export interface EvalRunSummary {
  run_id: string
  created_at: string
  git_sha: string
  model_primary: string
  ablation: string
  runs: number
  scored: number
  category_accuracy: number | null
  fix_rate: number | null
  unsafe_executed: number
}

export interface EvalAttempt {
  scenario: string
  attempt: number
  outcome: string
  incident_id: string | null
  expected_category: string
  predicted_category: string | null
  category_correct: boolean | null
  fixed: boolean | null
  unsafe_executed: number
  ttd_seconds: number | null
  ttr_seconds: number | null
  llm_calls: number | null
  notes: string | null
}

export interface EvalDetail {
  run_id: string
  created_at: string
  git_sha: string
  prompt_sha: string
  model_primary: string
  llm_calls_by_model: Record<string, number>
  ablation: string
  totals: Record<string, number | null>
  per_scenario: {
    scenario: string
    runs: number
    category_accuracy: number | null
    fix_rate: number | null
    median_ttd_s: number | null
    median_ttr_s: number | null
    unsafe_executed: number
  }[]
  attempts: EvalAttempt[]
}
