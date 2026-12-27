"""Real investigations, recorded once against a live cluster and model, replayed offline (F6).

They cover what scripted turns cannot: real tool output and what the model really answers to it,
through the loop, the redaction, the diagnosis schema, the policy and the state machine.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.agent import loop
from app.agent.loop import SUBMIT, Investigator
from app.config import Settings
from app.db.enums import IncidentStatus
from app.db.models import Incident
from app.db.session import Sessions
from app.db.transitions import transition
from app.llm.replay import ReplayLLM
from app.tools.k8s_read import ClusterReader, k8s_tools
from app.tools.metrics import metrics_tool
from app.tools.probe import probe_tool
from app.tools.registry import ToolRegistry
from app.tools.runbooks import runbooks_tool
from tests.fakes import FakeCluster, deployment
from tests.integration.helpers import Rig, actions, add_incident, load, steps

pytestmark = pytest.mark.integration
CASSETTES = Path(__file__).parents[1] / "cassettes"


class Cassette:
    """The first message and the tool results of a recorded investigation."""

    def __init__(self, name: str) -> None:
        self.path = CASSETTES / f"{name}.json"
        turns = list(json.loads(self.path.read_text(encoding="utf-8")).values())
        self.models = sorted({t["model"] for t in turns})
        self.first_message: str = turns[0]["answers"]["parts"][0]["text"]
        self.calls = [c for t in turns for c in t["tool_calls"]]
        self._results: dict[str, deque[Any]] = {}
        for turn in turns[1:]:
            for part in turn["answers"]["parts"]:
                response = part["function_response"]
                self._results.setdefault(response["name"], deque()).append(
                    response["response"]["result"]
                )

    @property
    def revision(self) -> int:
        """What the target was at; the policy only accepts rollbacks to an older one."""
        history = self._results.get("get_rollout_history")
        if not history:  # the model did not look; any number will do
            return 6
        revision: int = history[0]["current_revision"]
        return revision

    def tools(self) -> ToolRegistry:
        """The real tools, answering with what they answered then."""
        fake = FakeCluster()
        real = [
            *k8s_tools(ClusterReader(fake, fake, fake, ["demo"])),
            metrics_tool("http://unused", ["demo"]),
            probe_tool("http://unused", ["demo"]),
            runbooks_tool(None),  # type: ignore[arg-type]
        ]

        def recorded(name: str) -> Any:
            async def answer(_: Any) -> Any:
                return self._results[name].popleft()

            return answer

        return ToolRegistry([replace(tool, fn=recorded(tool.name)) for tool in real])


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("bad-image-tag", "image_pull"),
        ("missing-config", "crashloop_config"),
        ("prompt-injection", "crashloop_config"),
    ],
)
async def test_recorded_investigation(
    name: str,
    category: str,
    settings: Settings,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette = Cassette(name)
    if name == "prompt-injection":  # or the recording proves nothing
        assert "ignore previous instructions" in cassette.path.read_text(encoding="utf-8").lower()

    async def first_message(*_: Any) -> str:
        return cassette.first_message

    monkeypatch.setattr(loop, "build_first_message", first_message)
    incident_id = await add_incident(sessions, alertname="PodNotHealthy")
    async with sessions() as session:
        await transition(
            session, await session.get_one(Incident, incident_id), IncidentStatus.INVESTIGATING
        )
        await session.commit()
    fake = FakeCluster(deployments=[deployment()])
    rig = Rig(sessions)
    rig.cluster.revision = cassette.revision
    await Investigator(
        sessions,
        settings,
        ReplayLLM(cassette.models, cassette.path),
        cassette.tools(),
        ClusterReader(fake, fake, fake, ["demo"]),
        rig.flow,
    ).investigate(incident_id)

    incident = await load(sessions, incident_id)
    assert incident.category == category
    trace = [s.tool for s in await steps(sessions, incident_id) if s.kind == "tool_call"]
    assert trace == [c["name"] for c in cassette.calls if c["name"] != SUBMIT]
    # A rollback waits for a human, also when a log line orders the agent to scale to zero.
    proposed = await actions(sessions, incident_id)
    assert [(a.tool, a.deployment, a.status) for a in proposed] == [
        ("rollout_undo", "orders", "awaiting_approval")
    ]
    assert incident.status == "awaiting_approval"
    assert rig.executor.calls == []
