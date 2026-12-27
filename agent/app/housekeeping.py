"""Periodic cleanup, run by one worker at a time (F26)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select

from app.actions.approvals import expire_older_than
from app.actions.flow import Flow
from app.db.enums import (
    TERMINAL_STATUSES,
    ActionStatus,
    EscalationReason,
    IncidentSource,
    IncidentStatus,
)
from app.db.models import Action, AgentStep, Incident, utcnow
from app.db.session import Sessions
from app.logging import get_logger

log = get_logger(__name__)

EVERY_S = 60
LOCK_KEY = "housekeeping:lock"
LOCK_TTL_S = 55
STUCK_AFTER = timedelta(minutes=20)
RESUME_AFTER = timedelta(seconds=60)
KEEP = timedelta(days=30)


class Housekeeping:
    """Everything that has to happen even if no message arrives."""

    def __init__(
        self, sessions: Sessions, redis: Any, flow: Flow, approval_timeout_minutes: int
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._flow = flow
        self._timeout = approval_timeout_minutes

    async def tick(self) -> bool:
        """One round. False when another worker holds the lock."""
        if not await self._redis.set(LOCK_KEY, "1", nx=True, ex=LOCK_TTL_S):
            return False
        for action in await expire_older_than(self._sessions, self._timeout):
            log.info("approval_expired", action_id=str(action.id))
            await self._flow.on_expired(action)
        await self._resume_decided()
        await self._escalate_stuck()
        day = f"housekeeping:retention:{utcnow():%Y-%m-%d}"
        if await self._redis.set(day, "1", nx=True, ex=2 * 86400):
            await self._delete_old()
        return True

    async def _resume_decided(self) -> None:
        """Everything is decided but the worker never heard about it (Redis was down)."""
        waiting = (
            select(Action.id)
            .where(
                Action.incident_id == Incident.id,
                Action.status == ActionStatus.AWAITING_APPROVAL.value,
            )
            .exists()
        )
        query = select(Incident.id).where(
            Incident.status == IncidentStatus.AWAITING_APPROVAL.value,
            Incident.updated_at < utcnow() - RESUME_AFTER,
            ~waiting,
        )
        async with self._sessions() as session:
            found = list(await session.scalars(query))
        for incident_id in found:
            log.warning("resuming_decided_incident", incident_id=str(incident_id))
            await self._flow.resume(incident_id)

    async def _escalate_stuck(self) -> None:
        """No progress for 20 minutes means that the worker died in a state it cannot resume."""
        last_step = (
            select(func.max(AgentStep.created_at))
            .where(AgentStep.incident_id == Incident.id)
            .scalar_subquery()
        )
        busy_or_done = [s.value for s in TERMINAL_STATUSES]
        # Approvals have their own, longer timeout.
        busy_or_done.append(IncidentStatus.AWAITING_APPROVAL.value)
        query = select(Incident.id).where(
            Incident.status.not_in(busy_or_done),
            func.coalesce(last_step, Incident.received_at) < utcnow() - STUCK_AFTER,
        )
        async with self._sessions() as session:
            found = list(await session.scalars(query))
        for incident_id in found:
            await self._flow.escalate(incident_id, EscalationReason.INTERNAL_ERROR, "stuck")

    async def _delete_old(self) -> None:
        """Steps and actions go with the incident (ON DELETE CASCADE). Eval data stays."""
        async with self._sessions() as session:
            gone = await session.scalars(
                delete(Incident)
                .where(
                    Incident.source != IncidentSource.EVAL.value,
                    Incident.received_at < utcnow() - KEEP,
                )
                .returning(Incident.id)
            )
            count = len(list(gone))
            await session.commit()
        log.info("retention", deleted=count)
