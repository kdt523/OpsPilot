"""Metric names are a contract with the dashboards and alert rules; traces are optional (F21)."""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import respx
from prometheus_client import generate_latest

from app import metrics  # noqa: F401  (registers the metrics)
from app.config import Settings
from app.db.models import AgentStep, Incident
from app.tracing import build_trace, make_tracer
from tests.fakes import NOW

MONITORING = Path(__file__).parents[3] / "deploy/monitoring"
CONTRACT = """
opspilot_incidents_total opspilot_diagnosis_seconds opspilot_tool_calls_total
opspilot_tool_latency_seconds opspilot_llm_requests_total opspilot_llm_tokens_total
opspilot_llm_est_cost_usd_total opspilot_llm_failover_total opspilot_actions_total
opspilot_queue_depth opspilot_open_incidents
""".split()


def exported() -> set[str]:
    text = generate_latest().decode()
    return set(re.findall(r"^# HELP (\S+)", text, re.M))


def test_every_contract_metric_is_exported() -> None:
    assert set(CONTRACT) <= exported()


def test_dashboards_and_rules_use_real_metrics() -> None:
    files = [MONITORING / "dashboards/opspilot.json", MONITORING / "opspilot-rules.yaml"]
    known = exported()
    for file in files:
        used = set(re.findall(r"\bopspilot_[a-z_]+", file.read_text(encoding="utf-8")))
        base = {re.sub(r"_(bucket|count|sum)$", "", name) for name in used}
        assert base and base <= known, (file.name, base - known)
    dashboard = json.loads(files[0].read_text(encoding="utf-8"))
    ids = [p["id"] for p in dashboard["panels"]]
    assert len(ids) == len(set(ids)) >= 10


def example() -> tuple[Incident, list[AgentStep]]:
    incident = Incident(
        id=uuid.UUID(int=5),
        alertname="PodNotHealthy",
        deployment="orders",
        status="resolved",
        received_at=NOW,
    )
    fields: dict[str, Any] = {"ok": True, "created_at": NOW + timedelta(seconds=3)}
    return incident, [
        AgentStep(
            step_no=1,
            kind="llm_call",
            tool="m",
            model="m",
            tokens_in=10,
            tokens_out=2,
            tokens_thinking=1,
            latency_ms=1000,
            result_excerpt="calls: list_pods",
            **fields,
        ),
        AgentStep(step_no=2, kind="tool_call", tool="list_pods", args={"a": 1}, **fields),
    ]


def test_trace_payload() -> None:
    incident, steps = example()
    payload = build_trace(incident, steps, log_content=False)
    root, call, tool = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert {s["traceId"] for s in (root, call, tool)} == {incident.id.hex}
    assert call["parentSpanId"] == tool["parentSpanId"] == root["spanId"]
    assert int(call["endTimeUnixNano"]) - int(call["startTimeUnixNano"]) == 10**9
    values = {a["key"]: a["value"]["stringValue"] for a in call["attributes"]}
    assert values["langfuse.observation.type"] == "generation"
    assert json.loads(values["langfuse.observation.usage_details"]) == {"input": 10, "output": 3}
    assert "list_pods" not in json.dumps(call)  # content stays out unless asked for
    assert "calls: list_pods" in json.dumps(build_trace(incident, steps, log_content=True))


@respx.mock
async def test_tracing_is_optional_and_never_raises() -> None:
    assert make_tracer(Settings(_env_file=None)) is None  # type: ignore[call-arg]
    tracer = make_tracer(
        Settings(_env_file=None, langfuse_project_id="p", langfuse_secret_key="sk")  # type: ignore[call-arg]
    )
    assert tracer is not None
    route = respx.post("https://cloud.langfuse.com/api/public/otel/v1/traces").mock(
        side_effect=[httpx.Response(200), httpx.Response(401), httpx.ConnectError("x")]
    )
    for _ in range(3):
        await tracer.send(*example())
    assert route.calls[0].request.headers["langfuse-project-id"] == "p"
