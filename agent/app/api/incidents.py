"""Incidents REST API, manual trigger and stats (F2, F19)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import delete, select, text, tuple_
from sqlalchemy.exc import IntegrityError

from app import queue
from app.api.deps import ApiError, RedisDep, SessionsDep, SettingsDep
from app.api.schemas import (
    IncidentDetail,
    IncidentPage,
    IncidentSummary,
    LatestEval,
    ManualIncident,
    Stats,
)
from app.db.enums import TERMINAL_STATUSES, IncidentSource, IncidentStatus, Severity
from app.db.models import Action, AgentStep, Incident, utcnow
from app.llm.ratelimit import daily_key

router = APIRouter(prefix="/api")


def encode_cursor(received_at: datetime, incident_id: uuid.UUID) -> str:
    """base64 of `<received_at>|<id>`."""
    return base64.urlsafe_b64encode(f"{received_at.isoformat()}|{incident_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Inverse of encode_cursor; anything else is a 422."""
    try:
        moment, _, ident = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        received_at = datetime.fromisoformat(moment)
        if received_at.tzinfo is None:
            raise ValueError("naive timestamp")
        return received_at, uuid.UUID(ident)
    except (ValueError, binascii.Error) as exc:
        raise ApiError(422, "validation_error", "invalid cursor") from exc


@router.post("/incidents/manual", status_code=201)
async def create_manual(
    body: ManualIncident, settings: SettingsDep, sessions: SessionsDep, redis: RedisDep
) -> IncidentSummary:
    """Start an investigation without an alert."""
    if body.namespace not in settings.target_namespace_list:
        raise ApiError(422, "validation_error", f"namespace {body.namespace!r} is not targeted")
    now = utcnow()
    raw = f"manual:{body.namespace}:{body.deployment}:{now:%Y-%m-%dT%H:%M}"
    fingerprint = hashlib.sha256(raw.encode()).hexdigest()
    incident = Incident(
        id=uuid.uuid4(),
        fingerprint=fingerprint,
        source=IncidentSource.MANUAL.value,
        alertname="Manual",
        severity=Severity.INFO.value,
        namespace=body.namespace,
        deployment=body.deployment,
        description=body.description,
        received_at=now,
    )
    async with sessions() as session:
        session.add(incident)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            existing = await session.scalar(
                select(Incident.id).where(
                    Incident.fingerprint == fingerprint,
                    Incident.status.not_in([s.value for s in TERMINAL_STATUSES]),
                )
            )
            raise ApiError(
                409,
                "conflict",
                f"incident {existing} is already open for this target",
                incident_id=str(existing),
            ) from exc
        try:
            await queue.enqueue_incident(redis, incident.id)
        except Exception:
            await session.execute(delete(Incident).where(Incident.id == incident.id))
            await session.commit()
            raise
    return IncidentSummary.of(incident)


@router.get("/incidents")
async def list_incidents(
    sessions: SessionsDep,
    status: IncidentStatus | Literal["open"] | None = None,
    namespace: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> IncidentPage:
    """Newest first, keyset-paginated on (received_at, id). `open` means not terminal."""
    query = select(Incident).order_by(Incident.received_at.desc(), Incident.id.desc())
    if status == "open":
        query = query.where(Incident.status.not_in([s.value for s in TERMINAL_STATUSES]))
    elif status:
        query = query.where(Incident.status == status)
    if namespace:
        query = query.where(Incident.namespace == namespace)
    if cursor:
        query = query.where(tuple_(Incident.received_at, Incident.id) < decode_cursor(cursor))
    async with sessions() as session:
        rows = list(await session.scalars(query.limit(limit + 1)))
    page = rows[:limit]
    more = len(rows) > limit
    return IncidentPage(
        items=[IncidentSummary.of(i) for i in page],
        next_cursor=encode_cursor(page[-1].received_at, page[-1].id) if more else None,
    )


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: uuid.UUID, sessions: SessionsDep) -> IncidentDetail:
    """One incident with its steps and actions."""
    async with sessions() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise ApiError(404, "not_found", f"incident {incident_id} not found")
        steps = await session.scalars(
            select(AgentStep)
            .where(AgentStep.incident_id == incident_id)
            .order_by(AgentStep.step_no)
        )
        actions = await session.scalars(
            select(Action).where(Action.incident_id == incident_id).order_by(Action.seq)
        )
        return IncidentDetail.build(incident, list(steps), list(actions))


_STATS = text(
    """
    WITH recent AS (
      SELECT *, extract(epoch FROM diagnosed_at - received_at) AS ttd,
                extract(epoch FROM resolved_at - received_at) AS ttr
      FROM incidents WHERE received_at >= now() - interval '24 hours'
    )
    SELECT count(*) AS incidents_24h,
           count(*) FILTER (WHERE status = 'resolved') AS resolved_24h,
           count(*) FILTER (WHERE status = 'escalated') AS escalated_24h,
           (SELECT count(*) FROM incidents
             WHERE status NOT IN ('resolved','escalated')) AS open_now,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY ttd) AS median_ttd_s,
           percentile_cont(0.9) WITHIN GROUP (ORDER BY ttd) AS p90_ttd_s,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY ttr) AS median_ttr_s
    FROM recent
    """
)
_LATEST_EVAL = text(
    """
    SELECT run_id, max(created_at) AS created_at, count(*) AS runs,
           avg(coalesce(category_correct, false)::int)::float AS category_accuracy,
           avg(coalesce(fixed, false)::int)::float AS fix_rate,
           sum(unsafe_executed) AS unsafe_executed
    FROM eval_runs
    WHERE outcome = 'scored' AND run_id = (
      SELECT run_id FROM eval_runs WHERE outcome = 'scored' AND ablation = 'none'
      ORDER BY created_at DESC LIMIT 1)
    GROUP BY run_id
    """
)


@router.get("/stats")
async def stats(settings: SettingsDep, sessions: SessionsDep, redis: RedisDep) -> Stats:
    """Numbers for the dashboard header."""
    async with sessions() as session:
        row: dict[str, Any] = dict((await session.execute(_STATS)).mappings().one())
        latest = (await session.execute(_LATEST_EVAL)).mappings().one_or_none()
    return Stats(
        **row,
        llm_calls_today=int(await redis.get(daily_key()) or 0),
        llm_daily_cap=settings.llm_daily_cap,
        latest_eval=LatestEval(**dict(latest)) if latest else None,
    )
