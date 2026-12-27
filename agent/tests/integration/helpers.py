"""Row helpers for integration tests."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.actions.executor import ExecResult
from app.actions.flow import Flow
from app.actions.policy import PolicyEngine, load_policy
from app.actions.verify import Verification
from app.config import Settings
from app.db.enums import ActionTool
from app.db.models import Action, AgentStep, Incident
from app.db.session import Sessions
from app.main_worker import Worker


class StubCluster:
    """orders and redis-demo exist, at the same revision."""

    revision = 6
    created = datetime(2026, 1, 1, tzinfo=UTC)

    async def older_revisions(self, namespace: str, name: str) -> tuple[datetime, set[int]]:
        return self.created, set(range(1, self.revision))

    async def deployment_state(self, namespace: str, name: str) -> tuple[int, int] | None:
        return (1, self.revision) if name in ("orders", "redis-demo") else None


class StubExecutor:
    """Remembers what it was asked to do."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.errors: dict[str, str] = {}
        self.result: dict[str, Any] = {"done": True}

    async def execute(
        self, tool: ActionTool, namespace: str, deployment: str, args: dict[str, Any]
    ) -> ExecResult:
        self.calls.append((tool.value, deployment, args))
        error = self.errors.get(tool.value)
        return ExecResult(error is None, {} if error else self.result, error)


class StubVerifier:
    """Says what `ok` says."""

    def __init__(self) -> None:
        self.ok = True
        self.calls: list[tuple[Any, Any]] = []

    async def verify(self, deployments: Any, alert: Any, upstream: Any) -> Verification:
        self.calls.append((deployments, alert))
        await upstream()
        return Verification(self.ok, "rollout healthy" if self.ok else "still firing", 2)


class StubSlack:
    """Collects messages."""

    def __init__(self) -> None:
        self.asked: list[Action] = []
        self.decisions: list[tuple[str, str]] = []
        self.summaries: list[Incident] = []
        self.down = False

    async def ask_approval(
        self, incident: Incident, action: Action, timeout_minutes: int
    ) -> tuple[str, str] | None:
        self.asked.append(action)
        return None if self.down else ("C1", f"ts-{action.seq}")

    async def show_decision(self, incident: Incident, action: Action) -> None:
        self.decisions.append((action.slack_message_ts or "", action.status))

    async def summarize(self, incident: Incident) -> str | None:
        self.summaries.append(incident)
        return None if self.down else "C1"


class StubGitHub:
    """Collects issues."""

    def __init__(self) -> None:
        self.issues: list[tuple[str, list[str], str]] = []

    async def create(self, title: str, labels: list[str], body: str) -> str | None:
        self.issues.append((title, labels, body))
        return "https://github.com/me/repo/issues/1"


class Rig:
    """A Flow with every outside connection replaced."""

    def __init__(self, sessions: Sessions, **settings: Any) -> None:
        self.executor, self.verifier = StubExecutor(), StubVerifier()
        self.slack, self.github = StubSlack(), StubGitHub()
        self.cluster = StubCluster()
        self.flow = Flow(
            sessions,
            Settings(_env_file=None, **settings),
            PolicyEngine(load_policy(), ["demo"]),
            self.cluster,
            self.executor,  # type: ignore[arg-type]
            self.verifier,  # type: ignore[arg-type]
            self.slack,  # type: ignore[arg-type]
            self.github,  # type: ignore[arg-type]
        )


def make_worker(
    sessions: Sessions,
    redis: Any,
    investigate: Callable[[uuid.UUID], Awaitable[None]],
    name: str,
    **kwargs: Any,
) -> Worker:
    """A worker around a stub investigation."""
    flow = kwargs.pop("flow", None) or Rig(sessions).flow
    return Worker(sessions, redis, investigate, flow, name, **kwargs)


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
