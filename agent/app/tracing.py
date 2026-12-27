"""Optional Langfuse traces, built from the audit trail when an incident ends (F21).

Langfuse replaced its own ingestion API with OTLP, so this sends plain OTLP over HTTP as JSON and
needs no SDK. One trace per incident, a generation per model call and a span per other step.
Without OPSPILOT_LANGFUSE_* settings nothing is sent.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.config import Settings
from app.db.enums import StepKind
from app.db.models import AgentStep, Incident
from app.logging import get_logger

log = get_logger(__name__)

PATH = "/api/public/otel/v1/traces"
_OK, _ERROR = 1, 2


def _nanos(moment: datetime) -> str:
    return str(int(moment.timestamp() * 1_000_000) * 1000)


def _attributes(values: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"key": k, "value": {"stringValue": v if isinstance(v, str) else json.dumps(v)}}
        for k, v in values.items()
        if v is not None
    ]


def _span_id(incident: Incident, step_no: int) -> str:
    return hashlib.sha256(f"{incident.id}:{step_no}".encode()).hexdigest()[:16]


def build_trace(
    incident: Incident, steps: Sequence[AgentStep], log_content: bool
) -> dict[str, Any]:
    """The OTLP payload. Prompts and tool output are only included with `log_content`."""
    trace_id, root = incident.id.hex, _span_id(incident, 0)
    end = max([s.created_at for s in steps], default=incident.received_at)
    spans = [
        {
            "traceId": trace_id,
            "spanId": root,
            "name": "incident",
            "kind": 1,
            "startTimeUnixNano": _nanos(incident.received_at),
            "endTimeUnixNano": _nanos(end),
            "attributes": _attributes(
                {
                    "langfuse.trace.name": f"{incident.alertname} {incident.deployment}",
                    "langfuse.trace.metadata.status": incident.status,
                    "langfuse.trace.metadata.category": incident.category,
                    "langfuse.trace.metadata.escalation_reason": incident.escalation_reason,
                }
            ),
            "status": {"code": _OK},
        }
    ]
    for step in steps:
        generation = step.kind == StepKind.LLM_CALL
        attributes: dict[str, Any] = {
            "langfuse.observation.type": "generation" if generation else "span",
            "langfuse.observation.level": None if step.ok else "ERROR",
        }
        if generation:
            attributes["langfuse.observation.model.name"] = step.model
            attributes["langfuse.observation.usage_details"] = {
                "input": step.tokens_in or 0,
                "output": (step.tokens_out or 0) + (step.tokens_thinking or 0),
            }
        if log_content:
            attributes["langfuse.observation.input"] = step.args
            attributes["langfuse.observation.output"] = step.result_excerpt
        started = step.created_at - timedelta(milliseconds=step.latency_ms or 0)
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _span_id(incident, step.step_no),
                "parentSpanId": root,
                "name": step.tool or step.kind,
                "kind": 1,
                "startTimeUnixNano": _nanos(started),
                "endTimeUnixNano": _nanos(step.created_at),
                "attributes": _attributes(attributes),
                "status": {"code": _OK if step.ok else _ERROR},
            }
        )
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attributes({"service.name": "opspilot"})},
                "scopeSpans": [{"scope": {"name": "opspilot"}, "spans": spans}],
            }
        ]
    }


class Tracer:
    """Sends finished incidents to Langfuse. Failures are logged and forgotten."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self._url = settings.langfuse_host.rstrip("/") + PATH
        self._content = settings.langfuse_log_content
        self._headers = {
            "Authorization": f"Bearer {settings.langfuse_secret_key}",
            "langfuse-project-id": settings.langfuse_project_id,
        }
        self._http = http_client or httpx.AsyncClient(timeout=5)

    async def send(self, incident: Incident, steps: Sequence[AgentStep]) -> None:
        """Export one incident."""
        payload = build_trace(incident, steps, self._content)
        try:
            response = await self._http.post(self._url, json=payload, headers=self._headers)
            if response.status_code >= 300:
                log.warning("trace_rejected", status=response.status_code)
        except httpx.HTTPError as exc:
            log.warning("trace_failed", error=type(exc).__name__)


def make_tracer(settings: Settings) -> Tracer | None:
    """None unless both the secret key and the project id are set."""
    if not (settings.langfuse_secret_key and settings.langfuse_project_id):
        return None
    return Tracer(settings)
