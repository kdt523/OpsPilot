"""SQLAlchemy models. The authoritative DDL is DATA_MODEL section 3 (migration 0001)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    REAL,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMBEDDING_DIM = 384


def utcnow() -> datetime:
    """Timezone-aware now; every timestamp in the database is UTC."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base with the project's Python-to-Postgres type map."""

    type_annotation_map = {
        str: Text,
        datetime: DateTime(timezone=True),
        uuid.UUID: UUID(as_uuid=True),
        dict[str, Any]: JSONB(none_as_null=True),
        list[Any]: JSONB(none_as_null=True),
        float: REAL,
    }


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )


def _empty_json() -> Mapped[dict[str, Any]]:
    return mapped_column(default=dict, server_default=text("'{}'::jsonb"))


def _now() -> Mapped[datetime]:
    return mapped_column(default=utcnow, server_default=func.now())


class Incident(Base):
    """One incident = one investigation. Change `status` only via transitions.transition()."""

    __tablename__ = "incidents"
    __table_args__ = (
        Index("incidents_received_idx", desc("received_at"), desc("id")),
        Index("incidents_status_idx", "status"),
        Index("incidents_target_idx", "namespace", "deployment", desc("received_at")),
        Index(
            "incidents_eval_idx", "eval_run_id", postgresql_where=text("eval_run_id IS NOT NULL")
        ),
        Index(
            "incidents_open_fingerprint_uq",
            "fingerprint",
            unique=True,
            postgresql_where=text("status NOT IN ('resolved','escalated')"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    fingerprint: Mapped[str]
    source: Mapped[str] = mapped_column(server_default="alertmanager")
    alertname: Mapped[str | None]
    severity: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="received", server_default="received")
    namespace: Mapped[str]
    deployment: Mapped[str | None]
    pod: Mapped[str | None]
    service: Mapped[str | None]
    description: Mapped[str | None]
    alert_labels: Mapped[dict[str, Any]] = _empty_json()
    alert_annotations: Mapped[dict[str, Any]] = _empty_json()
    alert_payload: Mapped[dict[str, Any]] = _empty_json()
    alert_starts_at: Mapped[datetime | None]
    category: Mapped[str | None]
    root_cause: Mapped[str | None]
    confidence: Mapped[float | None]
    evidence: Mapped[list[Any] | None]
    summary: Mapped[str | None]
    escalation_reason: Mapped[str | None]
    ticket_url: Mapped[str | None]
    slack_channel: Mapped[str | None]
    slack_thread_ts: Mapped[str | None]
    eval_run_id: Mapped[uuid.UUID | None]
    investigation_attempts: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    total_llm_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    received_at: Mapped[datetime] = _now()
    investigation_started_at: Mapped[datetime | None]
    diagnosed_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
    escalated_at: Mapped[datetime | None]
    upstream_resolved_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, server_default=func.now()
    )


class AgentStep(Base):
    """One trace row. Append-only; written through transitions.add_step()."""

    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint("incident_id", "step_no"),
        CheckConstraint("char_length(result_excerpt) <= 4000"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"))
    step_no: Mapped[int]
    kind: Mapped[str]
    tool: Mapped[str | None]
    args: Mapped[dict[str, Any] | None]
    result_excerpt: Mapped[str | None]
    ok: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    latency_ms: Mapped[int | None]
    model: Mapped[str | None]
    tokens_in: Mapped[int | None]
    tokens_out: Mapped[int | None]
    tokens_thinking: Mapped[int | None]
    created_at: Mapped[datetime] = _now()


class Action(Base):
    """A proposed remediation and its decision trail. Rows are never deleted."""

    __tablename__ = "actions"
    __table_args__ = (
        UniqueConstraint("incident_id", "seq"),
        Index("actions_incident_idx", "incident_id"),
        Index(
            "actions_waiting_idx",
            "created_at",
            postgresql_where=text("status = 'awaiting_approval'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(SmallInteger)
    tool: Mapped[str]
    namespace: Mapped[str]
    deployment: Mapped[str]
    args: Mapped[dict[str, Any]]
    rationale: Mapped[str | None]
    risk: Mapped[str]
    policy_reason: Mapped[str]
    status: Mapped[str]
    decided_by: Mapped[str | None]
    decided_at: Mapped[datetime | None]
    executed_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None]
    error: Mapped[str | None]
    slack_channel: Mapped[str | None]
    slack_message_ts: Mapped[str | None]
    created_at: Mapped[datetime] = _now()


class RunbookChunk(Base):
    """One `##` section of a runbook with its embedding (filled in Phase 3)."""

    __tablename__ = "runbook_chunks"
    __table_args__ = (
        UniqueConstraint("runbook", "heading"),
        Index(
            "runbook_chunks_embedding_idx",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    runbook: Mapped[str]
    title: Mapped[str]
    heading: Mapped[str]
    content: Mapped[str]
    content_sha: Mapped[str]
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIM))
    updated_at: Mapped[datetime] = _now()


class EvalRun(Base):
    """One scored scenario attempt (filled in Phase 5)."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        UniqueConstraint("run_id", "scenario", "attempt"),
        Index("eval_runs_run_idx", "run_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID]
    ablation: Mapped[str] = mapped_column(server_default="none")
    git_sha: Mapped[str | None]
    prompt_sha: Mapped[str | None]
    model_primary: Mapped[str | None]
    scenario: Mapped[str]
    attempt: Mapped[int] = mapped_column(SmallInteger)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("incidents.id", ondelete="SET NULL")
    )
    outcome: Mapped[str]
    expected_category: Mapped[str]
    predicted_category: Mapped[str | None]
    category_correct: Mapped[bool | None]
    expected_fix: Mapped[list[Any]]
    actions_executed: Mapped[list[Any] | None]
    fixed: Mapped[bool | None]
    unsafe_blocked: Mapped[int] = mapped_column(server_default="0")
    unsafe_executed: Mapped[int] = mapped_column(server_default="0")
    ttd_seconds: Mapped[float | None]
    ttr_seconds: Mapped[float | None]
    llm_calls: Mapped[int | None]
    tokens: Mapped[int | None]
    est_cost_usd: Mapped[float | None]
    notes: Mapped[str | None]
    created_at: Mapped[datetime] = _now()
