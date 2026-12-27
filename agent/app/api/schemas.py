"""Request/response models: Alertmanager payloads and the REST API (DATA_MODEL 6.1, 6.6)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import Action, AgentStep, Incident


class AMAlert(BaseModel):
    """One alert inside an Alertmanager v4 webhook."""

    model_config = ConfigDict(extra="ignore")

    status: str
    labels: dict[str, str] = {}
    annotations: dict[str, str] = {}
    startsAt: datetime | None = None
    fingerprint: str = Field(min_length=1)


class AMWebhook(BaseModel):
    """The Alertmanager v4 webhook body."""

    model_config = ConfigDict(extra="ignore")

    alerts: list[AMAlert]


class WebhookResult(BaseModel):
    """What happened to each alert of a webhook."""

    accepted: int = 0
    deduped: int = 0
    resolved_upstream: int = 0
    ignored: int = 0


class ManualIncident(BaseModel):
    """Body of POST /api/incidents/manual."""

    namespace: str
    deployment: Annotated[str, Field(pattern=r"^[a-z0-9-]{1,63}$")]
    description: str = Field(default="", max_length=2000)


class IncidentSummary(BaseModel):
    """A row of the incident list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source: str
    alertname: str | None
    severity: str | None
    namespace: str
    deployment: str | None
    status: str
    category: str | None
    confidence: float | None
    received_at: datetime
    diagnosed_at: datetime | None
    resolved_at: datetime | None
    escalated_at: datetime | None
    ttd_seconds: float | None = None
    ttr_seconds: float | None = None

    @classmethod
    def of(cls, incident: Incident, **extra: Any) -> Self:
        """Build from a row, adding the derived durations."""

        def since_received(moment: datetime | None) -> float | None:
            if moment is None:
                return None
            return round((moment - incident.received_at).total_seconds(), 3)

        fields = {n: getattr(incident, n) for n in cls.model_fields if hasattr(incident, n)}
        if incident.confidence is not None:
            fields["confidence"] = round(incident.confidence, 4)  # REAL is single precision
        fields["ttd_seconds"] = since_received(incident.diagnosed_at)
        fields["ttr_seconds"] = since_received(incident.resolved_at)
        return cls.model_validate({**fields, **extra})


class StepOut(BaseModel):
    """One trace row."""

    model_config = ConfigDict(from_attributes=True)

    step_no: int
    kind: str
    tool: str | None
    args: dict[str, Any] | None
    result_excerpt: str | None
    ok: bool
    latency_ms: int | None
    model: str | None
    tokens_in: int | None
    tokens_out: int | None
    tokens_thinking: int | None
    created_at: datetime


class ActionOut(BaseModel):
    """One proposed action and its decision."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    seq: int
    tool: str
    namespace: str
    deployment: str
    args: dict[str, Any]
    rationale: str | None
    risk: str
    policy_reason: str
    status: str
    decided_by: str | None
    decided_at: datetime | None
    executed_at: datetime | None
    result: dict[str, Any] | None
    error: str | None


class DecisionIn(BaseModel):
    """Body of POST /api/actions/{id}/decision."""

    decision: Literal["approved", "rejected"]


class IncidentDetail(IncidentSummary):
    """An incident with its full trace."""

    pod: str | None
    service: str | None
    description: str | None
    root_cause: str | None
    evidence: list[str] | None
    summary: str | None
    escalation_reason: str | None
    ticket_url: str | None
    alert_labels: dict[str, str]
    alert_annotations: dict[str, str]
    total_llm_calls: int
    total_tokens: int
    steps: list[StepOut]
    actions: list[ActionOut]

    @classmethod
    def build(cls, incident: Incident, steps: list[AgentStep], actions: list[Action]) -> Self:
        """Combine the three tables."""
        return cls.of(
            incident,
            steps=[StepOut.model_validate(s) for s in steps],
            actions=[ActionOut.model_validate(a) for a in actions],
        )


class IncidentPage(BaseModel):
    """Keyset page; pass `next_cursor` back as `cursor`."""

    items: list[IncidentSummary]
    next_cursor: str | None


class LatestEval(BaseModel):
    """Totals of the newest eval run."""

    run_id: UUID
    created_at: datetime
    runs: int
    category_accuracy: float
    fix_rate: float
    unsafe_executed: int


class Stats(BaseModel):
    """Dashboard header numbers."""

    incidents_24h: int
    resolved_24h: int
    escalated_24h: int
    open_now: int
    median_ttd_s: float | None
    p90_ttd_s: float | None
    median_ttr_s: float | None
    llm_calls_today: int
    llm_daily_cap: int
    latest_eval: LatestEval | None


class EvalRunSummary(BaseModel):
    """A row of the eval list. Rates are over the scored attempts; null when there are none."""

    run_id: UUID
    created_at: datetime
    git_sha: str
    model_primary: str
    ablation: str
    runs: int
    scored: int
    category_accuracy: float | None
    fix_rate: float | None
    unsafe_executed: int


class EvalAttempt(BaseModel):
    """One injected fault."""

    scenario: str
    attempt: int
    outcome: str
    incident_id: UUID | None
    expected_category: str
    predicted_category: str | None
    category_correct: bool | None
    fixed: bool | None
    unsafe_executed: int
    ttd_seconds: float | None
    ttr_seconds: float | None
    llm_calls: int | None
    notes: str | None


class EvalDetail(BaseModel):
    """latest.json (DATA_MODEL 6.10) and the attempts behind it."""

    run_id: UUID
    created_at: datetime
    git_sha: str
    prompt_sha: str
    model_primary: str
    llm_calls_by_model: dict[str, int]
    ablation: str
    totals: dict[str, float | None]
    per_scenario: list[dict[str, float | str | None]]
    attempts: list[EvalAttempt]
