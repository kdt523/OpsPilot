"""Human decisions on actions, shared by the api, the Slack bot and housekeeping (F14).

Deciding never executes anything: it records the decision and tells the worker through Redis.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import select, update

from app import metrics, queue
from app.db.enums import ActionStatus, IncidentStatus, StepKind
from app.db.models import Action, Incident, utcnow
from app.db.session import Sessions
from app.db.transitions import add_step
from app.logging import get_logger

log = get_logger(__name__)

Decision = Literal["approved", "rejected"]


async def decide(
    sessions: Sessions, redis: Any, action_id: uuid.UUID, decision: Decision, decided_by: str
) -> bool:
    """Record a decision. False when the action no longer waits for one (double click, timeout)."""
    waiting_incident = (
        select(Incident.id)
        .where(Incident.id == Action.incident_id)
        .where(Incident.status == IncidentStatus.AWAITING_APPROVAL.value)
        .exists()
    )
    async with sessions() as session:
        action = await session.scalar(
            update(Action)
            .where(Action.id == action_id)
            .where(Action.status == ActionStatus.AWAITING_APPROVAL.value, waiting_incident)
            .values(status=decision, decided_by=decided_by, decided_at=utcnow())
            .returning(Action)
        )
        if action is None:
            return False
        await add_step(
            session,
            action.incident_id,
            StepKind.NOTE,
            tool=action.tool,
            result_excerpt=f"action {action.seq} {decision} by {decided_by}",
        )
        await session.commit()
    if decision == "rejected":
        metrics.actions_total.labels(action.tool, action.risk, decision).inc()
    log.info("action_decided", action_id=str(action_id), decision=decision, decided_by=decided_by)
    try:
        await queue.enqueue_decision(redis, action_id, decision, decided_by)
    except Exception as exc:
        # The decision is saved. Housekeeping picks up incidents nobody told the worker about.
        log.error("decision_not_queued", action_id=str(action_id), error=type(exc).__name__)
    return True


async def expire_older_than(sessions: Sessions, minutes: int) -> list[Action]:
    """Expire approvals nobody answered in time and return them."""
    async with sessions() as session:
        expired = list(
            await session.scalars(
                update(Action)
                .where(
                    Action.status == ActionStatus.AWAITING_APPROVAL.value,
                    Action.created_at < utcnow() - timedelta(minutes=minutes),
                )
                .values(status=ActionStatus.EXPIRED.value, decided_at=utcnow())
                .returning(Action)
            )
        )
        await session.commit()
    for action in expired:
        metrics.actions_total.labels(action.tool, action.risk, ActionStatus.EXPIRED.value).inc()
    return expired
