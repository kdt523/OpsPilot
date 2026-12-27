"""Row helpers for integration tests."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.db.models import Action, AgentStep, Incident
from app.db.session import Sessions


async def add_incident(sessions: Sessions, **fields: Any) -> uuid.UUID:
    """Insert an incident and return its id."""
    base = {"fingerprint": uuid.uuid4().hex, "namespace": "demo", "deployment": "orders"}
    incident = Incident(id=uuid.uuid4(), **{**base, **fields})
    async with sessions() as session:
        session.add(incident)
        await session.commit()
    return incident.id


async def load(sessions: Sessions, incident_id: uuid.UUID) -> Incident:
    """Fresh copy of an incident."""
    async with sessions() as session:
        return await session.get_one(Incident, incident_id)


async def steps(sessions: Sessions, incident_id: uuid.UUID) -> list[AgentStep]:
    """The trace in order."""
    async with sessions() as session:
        query = select(AgentStep).where(AgentStep.incident_id == incident_id)
        return list(await session.scalars(query.order_by(AgentStep.step_no)))


async def actions(sessions: Sessions, incident_id: uuid.UUID) -> list[Action]:
    """Proposed actions in order."""
    async with sessions() as session:
        query = select(Action).where(Action.incident_id == incident_id)
        return list(await session.scalars(query.order_by(Action.seq)))
