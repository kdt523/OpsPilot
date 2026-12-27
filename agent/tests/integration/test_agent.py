"""The agent loop with a scripted LLM, a fake cluster and a real database (F5, F12)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.agent.loop import FORCE_FINAL, NUDGE, Investigator
from app.config import Settings
from app.db.enums import IncidentStatus
from app.db.models import Incident
from app.db.session import Sessions
from app.db.transitions import transition
from app.llm.base import DailyCapReached, FailedAttempt, LLMTurn, LLMUnavailable
from app.tools.k8s_read import ClusterReader, k8s_tools
from app.tools.registry import ToolRegistry
from tests.fakes import NOW, FakeCluster, FakeLLM, deployment, diagnosis_args, event, pod, turn
from tests.integration.helpers import Rig, actions, add_incident, load, steps

pytestmark = pytest.mark.integration

PODS = ("list_pods", {"namespace": "demo", "deployment": "orders"})
EVENTS = ("get_events", {"namespace": "demo", "involved_object": "orders"})


def submit(**overrides: Any) -> LLMTurn:
    return turn(("submit_diagnosis", diagnosis_args(**overrides)))


class Result:
    """Everything a test wants to look at after an investigation."""

    def __init__(
        self, incident: Incident, trace: Any, proposed: Any, llm: FakeLLM, rig: Rig
    ) -> None:
        self.incident, self.steps, self.actions = incident, trace, proposed
        self.llm, self.rig = llm, rig

    def kinds(self) -> list[str]:
        return [s.kind for s in self.steps if s.kind in ("llm_call", "tool_call")]


@pytest.fixture
def investigate(settings: Settings, sessions: Sessions) -> Any:
    async def run(
        *script: LLMTurn | Exception,
        cluster: FakeCluster | None = None,
        incident: dict[str, Any] | None = None,
        **config: Any,
    ) -> Result:
        fake = cluster or FakeCluster(
            deployments=[deployment(), deployment("redis-demo"), deployment("gateway")],
            pods=[pod("orders-1", waiting="ImagePullBackOff")],
            events=[event("orders-1", "Back-off pulling image password=hunter2", NOW)],
        )
        reader = ClusterReader(fake, fake, fake, ["demo"])
        llm = FakeLLM(*script)
        incident_id = await add_incident(sessions, **(incident or {}))
        async with sessions() as session:
            row = await session.get_one(Incident, incident_id)
            await transition(session, row, IncidentStatus.INVESTIGATING)
            await session.commit()
        rig = Rig(sessions)
        await Investigator(
            sessions,
            settings.model_copy(update=config),
            llm,
            ToolRegistry(k8s_tools(reader)),
            reader,
            rig.flow,
        ).investigate(incident_id)
        return Result(
            await load(sessions, incident_id),
            await steps(sessions, incident_id),
            await actions(sessions, incident_id),
            llm,
            rig,
        )

    return run


def outcome(result: Result) -> tuple[str, str | None]:
    return result.incident.status, result.incident.escalation_reason


async def test_1_investigates_and_diagnoses(investigate: Any) -> None:
    r = await investigate(turn(PODS), turn(EVENTS), submit())
    assert outcome(r) == ("awaiting_approval", None)
    assert r.kinds() == ["llm_call", "tool_call", "llm_call", "tool_call", "llm_call"]
    i = r.incident
    assert (i.category, round(i.confidence, 2)) == ("image_pull", 0.93)
    assert i.evidence == diagnosis_args()["evidence"] and i.diagnosed_at is not None
    assert (i.total_llm_calls, i.total_tokens) == (3, 60)
    tool_step = next(s for s in r.steps if s.tool == "list_pods")
    assert json.loads(tool_step.result_excerpt)["pods"][0]["name"] == "orders-1"
    [action] = r.actions
    assert (action.tool, action.args) == ("rollout_undo", {"to_revision": 5, "from_revision": 6})
    assert (action.status, action.risk) == ("awaiting_approval", "approval")
    assert r.rig.executor.calls == []
    everything = json.dumps([s.result_excerpt for s in r.steps]) + json.dumps(r.llm.requests)
    assert "hunter2" not in everything and "[REDACTED]" in everything


async def test_2_step_budget_forces_a_final_answer(investigate: Any) -> None:
    calls = [turn(("get_events", {"namespace": "demo", "involved_object": f"x{i}"})) for i in "ab"]
    r = await investigate(*calls, submit(), max_steps=2)
    assert outcome(r) == ("awaiting_approval", None)
    history, tools = r.llm.requests[-1]
    assert tools == ["submit_diagnosis"]
    assert history[-1] == {"role": "user", "text": FORCE_FINAL}

    r = await investigate(turn(EVENTS), turn(PODS), turn(text="hmm"), max_steps=2)
    assert outcome(r) == ("escalated", "budget_exhausted")


async def test_2b_token_budget_and_oversized_turns(investigate: Any) -> None:
    r = await investigate(turn(PODS, tokens=500), submit(), max_tokens=900)
    assert r.llm.requests[-1][1] == ["submit_diagnosis"]
    many = [("get_events", {"namespace": "demo", "involved_object": f"x{i}"}) for i in range(5)]
    r = await investigate(turn(*many), submit(), max_steps=2)
    results = [s for s in r.steps if s.kind == "tool_call"]
    assert [s.ok for s in results] == [True, True, False, False, False]


async def test_3_one_repair(investigate: Any) -> None:
    r = await investigate(submit(confidence=1.7), submit())
    assert outcome(r) == ("awaiting_approval", None)
    [(name, answer)] = r.llm.requests[1][0][-1]["results"]
    assert name == "submit_diagnosis" and "confidence" in answer["error"]


async def test_4_invalid_twice(investigate: Any) -> None:
    r = await investigate(submit(confidence=1.7), submit(category="gremlins"))
    assert outcome(r) == ("escalated", "invalid_diagnosis")


async def test_5_text_only_twice(investigate: Any) -> None:
    r = await investigate(turn(text="I think"), turn(text="well"))
    assert outcome(r) == ("escalated", "no_diagnosis")
    assert r.llm.requests[1][0][-1] == {"role": "user", "text": NUDGE}


async def test_6_duplicate_calls_are_not_executed(investigate: Any) -> None:
    same = ("list_pods", {"deployment": "orders", "namespace": "demo"})
    r = await investigate(turn(PODS), turn(same), submit())
    first, second = [s for s in r.steps if s.kind == "tool_call"]
    assert first.ok and not second.ok and "duplicate call" in second.result_excerpt


async def test_7_out_of_scope_actions_are_dropped(investigate: Any) -> None:
    def action(tool: str, namespace: str, name: str) -> dict[str, Any]:
        return {"tool": tool, "namespace": namespace, "deployment": name, "rationale": "r"}

    r = await investigate(
        submit(
            proposed_actions=[
                action("rollout_undo", "kube-system", "orders"),
                action("rollout_undo", "demo", "gateway"),
                {**action("scale", "demo", "redis-demo"), "replicas": 1},
            ]
        )
    )
    assert outcome(r) == ("awaiting_approval", None)
    notes = [s.result_excerpt for s in r.steps if "dropped action" in (s.result_excerpt or "")]
    assert notes == [
        "dropped action targeting kube-system/orders: outside incident scope",
        "dropped action targeting demo/gateway: outside incident scope",
    ]
    assert [(a.seq, a.tool, a.deployment) for a in r.actions] == [(1, "scale", "redis-demo")]


async def test_8_parallel_calls_keep_their_order(investigate: Any) -> None:
    r = await investigate(turn(EVENTS, PODS, ("nope", {})), submit())
    names = [name for name, _ in r.llm.requests[1][0][-1]["results"]]
    assert names == ["get_events", "list_pods", "nope"]
    assert [s.tool for s in r.steps if s.kind == "tool_call"] == names


async def test_9_llm_unavailable_and_daily_cap(investigate: Any) -> None:
    failed = [
        FailedAttempt("a", "RateLimitedError: 429", 5),
        FailedAttempt("b", "circuit breaker open", 0, sent=False),
    ]
    r = await investigate(LLMUnavailable("down", failed))
    assert outcome(r) == ("escalated", "llm_unavailable")
    assert [(s.model, s.ok) for s in r.steps if s.kind == "llm_call"] == [
        ("a", False),
        ("b", False),
    ]
    assert r.incident.total_llm_calls == 1
    r = await investigate(DailyCapReached("cap"))
    assert outcome(r) == ("escalated", "llm_daily_cap")


async def test_weak_diagnoses_escalate_without_actions(investigate: Any) -> None:
    for overrides, reason in (
        ({"confidence": 0.3}, "low_confidence"),
        ({"category": "unknown"}, "unknown_category"),
        ({"proposed_actions": []}, "no_actions_proposed"),
    ):
        r = await investigate(submit(**overrides))
        assert outcome(r) == ("escalated", reason)
        assert r.incident.root_cause and r.actions == []


async def test_target_resolution_is_saved(investigate: Any) -> None:
    r = await investigate(submit(), incident={"deployment": None, "service": "orders"})
    assert r.incident.deployment == "orders"
    r = await investigate(submit(), cluster=FakeCluster(namespaces=()))
    assert outcome(r) == ("escalated", "target_not_found")
    assert r.llm.requests == []


async def test_redaction_may_exceed_field_limits(investigate: Any) -> None:
    r = await investigate(submit(root_cause="token=x " + "y" * 292))
    assert outcome(r) == ("awaiting_approval", None)
    assert r.incident.root_cause.startswith("token=[REDACTED] ")
