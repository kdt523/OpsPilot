"""Approve or reject an action from the dashboard (F14)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.actions.approvals import decide
from app.api.deps import ApiError, RedisDep, SessionsDep
from app.api.schemas import ActionOut, DecisionIn
from app.db.models import Action

router = APIRouter(prefix="/api/actions")


@router.post("/{action_id}/decision")
async def decide_action(
    action_id: uuid.UUID, body: DecisionIn, sessions: SessionsDep, redis: RedisDep
) -> ActionOut:
    """Record a human decision. The worker executes; the api has no access to the cluster."""
    decided = await decide(sessions, redis, action_id, body.decision, "dashboard")
    async with sessions() as session:
        action = await session.get(Action, action_id)
    if action is None:
        raise ApiError(404, "not_found", f"action {action_id} not found")
    if not decided:
        raise ApiError(409, "conflict", f"already decided: {action.status}")
    return ActionOut.model_validate(action)
