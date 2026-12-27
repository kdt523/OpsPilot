"""decide_and_act: what happens after a diagnosis (F12). The only module that may call the executor.

Phase 2 scope: weak diagnoses escalate; otherwise actions are recorded as `proposed` and the
incident stays `diagnosed`. Phase 4 plugs in here: policy.evaluate, approvals, executor, verify,
and the Slack/GitHub notifications inside `escalate`.
"""

from __future__ import annotations

import uuid

from app.agent.schemas import Diagnosis
from app.config import Settings
from app.db.enums import ActionStatus, Category, EscalationReason, IncidentStatus, Risk
from app.db.models import Action, Incident
from app.db.session import Sessions
from app.db.transitions import transition
from app.logging import get_logger

log = get_logger(__name__)


async def escalate(
    sessions: Sessions, incident_id: uuid.UUID, reason: EscalationReason, detail: str | None = None
) -> None:
    """Hand the incident to a human; `detail` is appended as `<reason>:<detail>`."""
    text = f"{reason}:{detail}" if detail else reason.value
    async with sessions() as session:
        incident = await session.get_one(Incident, incident_id)
        await transition(session, incident, IncidentStatus.ESCALATED, escalation_reason=text)
        await session.commit()
    log.info("escalated", incident_id=str(incident_id), reason=text)


async def decide_and_act(
    sessions: Sessions, settings: Settings, incident_id: uuid.UUID, diagnosis: Diagnosis
) -> None:
    """Route a saved diagnosis (incident status is `diagnosed`)."""
    if diagnosis.confidence < settings.confidence_threshold:
        await escalate(sessions, incident_id, EscalationReason.LOW_CONFIDENCE)
        return
    if diagnosis.category is Category.UNKNOWN:
        await escalate(sessions, incident_id, EscalationReason.UNKNOWN_CATEGORY)
        return
    if not diagnosis.proposed_actions:
        await escalate(sessions, incident_id, EscalationReason.NO_ACTIONS_PROPOSED)
        return

    async with sessions() as session:
        for seq, proposed in enumerate(diagnosis.proposed_actions, start=1):
            session.add(
                Action(
                    incident_id=incident_id,
                    seq=seq,
                    tool=proposed.tool.value,
                    namespace=proposed.namespace,
                    deployment=proposed.deployment,
                    args=proposed.tool_args(),
                    rationale=proposed.rationale,
                    # Fail closed: nothing here may look approved before the policy has run.
                    risk=Risk.DENIED.value,
                    policy_reason="not evaluated (policy engine arrives in Phase 4)",
                    status=ActionStatus.PROPOSED.value,
                )
            )
        await session.commit()
