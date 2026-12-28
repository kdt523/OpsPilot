"""Schemas the agent exchanges with the model and the rest of the app (DATA_MODEL 6.2, 6.5)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from app.db.enums import ActionTool, Category, IncidentSource, Severity


class ProposedAction(BaseModel):
    """A remediation the model suggests. The policy engine decides whether it runs."""

    tool: ActionTool
    namespace: str
    deployment: str
    to_revision: int | None = Field(
        default=None,
        description="rollout_undo only; omit for the newest one not known to be broken.",
    )
    replicas: int | None = Field(default=None, description="scale only.")
    rationale: str = Field(max_length=300)

    def tool_args(self) -> dict[str, int]:
        """Only the arguments that belong to this tool (stored in actions.args)."""
        if self.tool is ActionTool.ROLLOUT_UNDO and self.to_revision is not None:
            return {"to_revision": self.to_revision}
        if self.tool is ActionTool.SCALE and self.replicas is not None:
            return {"replicas": self.replicas}
        return {}


class Diagnosis(BaseModel):
    """Arguments of the terminal tool, submit_diagnosis."""

    category: Category
    root_cause: str = Field(max_length=300)
    confidence: float = Field(ge=0, le=1)
    evidence: list[Annotated[str, Field(max_length=300)]] = Field(
        min_length=1, max_length=8, description="Quotes from tool results, 300 characters each."
    )
    proposed_actions: list[ProposedAction] = Field(
        max_length=3, description="Empty when no action is safe or you are not confident."
    )
    summary: str = Field(max_length=600)


class AlertContext(BaseModel):
    """A normalized alert, input to the context builder."""

    incident_id: UUID
    source: IncidentSource
    alertname: str | None
    severity: Severity | None
    namespace: str
    deployment: str | None
    pod: str | None
    service: str | None
    labels: dict[str, str]
    summary: str | None
    starts_at: datetime | None
