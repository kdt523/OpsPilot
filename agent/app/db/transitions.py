"""Incident state machine and the audit trail (F18, DATA_MODEL section 4.1).

This is the only module that may change `incidents.status` or insert `agent_steps` rows.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.db.enums import TERMINAL_STATUSES, IncidentStatus, StepKind
from app.db.models import AgentStep, Incident, utcnow
from app.logging import get_logger

log = get_logger(__name__)

S = IncidentStatus
ALLOWED: dict[IncidentStatus, frozenset[IncidentStatus]] = {
    S.RECEIVED: frozenset({S.INVESTIGATING, S.ESCALATED}),
    S.INVESTIGATING: frozenset({S.DIAGNOSED, S.ESCALATED}),
    S.DIAGNOSED: frozenset({S.REMEDIATING, S.AWAITING_APPROVAL, S.ESCALATED}),
    S.AWAITING_APPROVAL: frozenset({S.REMEDIATING, S.ESCALATED}),
    S.REMEDIATING: frozenset({S.VERIFYING, S.ESCALATED}),
    S.VERIFYING: frozenset({S.RESOLVED, S.ESCALATED}),
    S.RESOLVED: frozenset(),
    S.ESCALATED: frozenset(),
}
_TIMESTAMP_FIELD = {
    S.INVESTIGATING: "investigation_started_at",
    S.DIAGNOSED: "diagnosed_at",
    S.RESOLVED: "resolved_at",
    S.ESCALATED: "escalated_at",
}
EXCERPT_LIMIT = 4000


class IllegalTransition(Exception):
    """The requested status change is not in the state machine."""


def excerpt(text: str | None) -> str | None:
    """Trim to the 4000-character column limit, saying how much was cut."""
    if text is None or len(text) <= EXCERPT_LIMIT:
        return text
    keep = EXCERPT_LIMIT - 40
    return f"{text[:keep]}…[truncated {len(text) - keep} chars]"


async def add_step(
    session: AsyncSession, incident_id: uuid.UUID, kind: StepKind, **fields: Any
) -> AgentStep:
    """Append a trace row. Callers must pass already-redacted text.

    Locks the incident row first, so the api and the worker can both append without
    colliding on step_no.
    """
    await session.execute(
        select(Incident.id).where(Incident.id == incident_id).with_for_update(of=Incident)
    )
    next_no = await session.scalar(
        select(func.coalesce(func.max(AgentStep.step_no), 0) + 1).where(
            AgentStep.incident_id == incident_id
        )
    )
    fields["result_excerpt"] = excerpt(fields.get("result_excerpt"))
    step = AgentStep(incident_id=incident_id, step_no=next_no, kind=kind.value, **fields)
    session.add(step)
    await session.flush()
    return step


async def transition(
    session: AsyncSession, incident: Incident, to: IncidentStatus, **fields: Any
) -> None:
    """Move `incident` to `to`, set the matching timestamp and write a note step.

    The caller commits. On an illegal move the session is rolled back, an `error` step is
    committed, and IllegalTransition is raised.
    """
    incident_id = incident.id
    await session.refresh(incident, with_for_update=True)
    current = IncidentStatus(incident.status)
    if to not in ALLOWED[current]:
        message = f"illegal transition: {current} → {to}"
        await session.rollback()
        await add_step(session, incident_id, StepKind.ERROR, result_excerpt=message, ok=False)
        await session.commit()
        log.error("illegal_transition", incident_id=str(incident_id), current=current, to=to)
        raise IllegalTransition(message)

    incident.status = to.value
    now = utcnow()
    if stamp := _TIMESTAMP_FIELD.get(to):
        setattr(incident, stamp, now)
    for name, value in fields.items():
        setattr(incident, name, value)
    incident.updated_at = now
    await add_step(session, incident_id, StepKind.NOTE, result_excerpt=f"status: {current} → {to}")
    if to in TERMINAL_STATUSES:
        metrics.incidents_total.labels(incident.category or "unknown", to.value).inc()
    log.info("transition", incident_id=str(incident_id), current=current, to=to)
