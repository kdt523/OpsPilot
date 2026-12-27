"""Prometheus metrics. Names and labels are a contract (DATA_MODEL section 6.12)."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

incidents_total = Counter(
    "opspilot_incidents", "Incidents that reached a terminal status", ["category", "status"]
)
diagnosis_seconds = Histogram(
    "opspilot_diagnosis_seconds",
    "Alert received to diagnosis",
    buckets=(5, 10, 20, 30, 45, 60, 90, 120, 180),
)
tool_calls_total = Counter("opspilot_tool_calls", "Agent tool calls", ["tool", "ok"])
tool_latency_seconds = Histogram("opspilot_tool_latency_seconds", "Agent tool latency", ["tool"])
llm_requests_total = Counter("opspilot_llm_requests", "LLM requests", ["model", "outcome"])
llm_tokens_total = Counter("opspilot_llm_tokens", "LLM tokens", ["model", "kind"])
llm_est_cost_usd_total = Counter("opspilot_llm_est_cost_usd", "Estimated LLM cost", ["model"])
llm_failover_total = Counter("opspilot_llm_failover", "Model failovers", ["from", "to"])
actions_total = Counter("opspilot_actions", "Remediation actions", ["tool", "risk", "status"])
webhook_alerts_total = Counter("opspilot_webhook_alerts", "Alerts received", ["result"])
queue_depth = Gauge("opspilot_queue_depth", "Messages in the stream", ["stream"])
open_incidents = Gauge("opspilot_open_incidents", "Non-terminal incidents", ["status"])
