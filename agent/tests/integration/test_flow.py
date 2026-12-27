"""From diagnosis to a terminal status: policy, approvals, execution, reports (F12, F14, F26)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from app import queue
from app.agent.schemas import Diagnosis
from app.config import Settings
from app.db.enums import EscalationReason
from app.db.models import Action, AgentStep, Incident, utcnow
from app.db.session import Sessions
from app.housekeeping import Housekeeping
from app.main_api import create_app
from app.main_slackbot import Clicks
from tests.fakes import diagnosis_args
from tests.integration.helpers import Rig, actions, add_incident, load, make_worker, steps

pytestmark = pytest.mark.integration

RESTART = {"tool": "rollout_restart"}
UNDO = {"tool": "rollout_undo"}
SCALE = {"tool": "scale", "deployment": "redis-demo", "replicas": 1}


def diagnosis(*proposed: dict[str, Any], **overrides: Any) -> Diagnosis:
    base = {"namespace": "demo", "deployment": "orders", "rationale": "because"}
    args = diagnosis_args(proposed_actions=[{**base, **p} for p in proposed], **overrides)
    return Diagnosis.model_validate(args)


@pytest.fixture
async def incident(sessions: Sessions) -> uuid.UUID:
    return await add_incident(
        sessions, status="diagnosed", alertname="PodNotHealthy", category="image_pull"
    )


async def state(sessions: Sessions, incident_id: uuid.UUID) -> tuple[Any, list[str]]:
    row = await load(sessions, incident_id)
    return (row.status, row.escalation_reason), [
        a.status for a in await actions(sessions, incident_id)
    ]


async def click(
    settings: Settings, sessions: Sessions, redis: Any, action_id: Any, decision: str
) -> httpx.Response:
    """What the dashboard does."""
    transport = httpx.ASGITransport(create_app(settings, sessions, redis))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/api/actions/{action_id}/decision", json={"decision": decision})


async def deliver(sessions: Sessions, redis: Any, rig: Rig) -> None:
    """Let a worker process every queued decision, all at once."""

    async def unused(_: uuid.UUID) -> None: ...

    await queue.ensure_groups(redis)
    worker = make_worker(sessions, redis, unused, "w", flow=rig.flow)
    messages = []
    while await redis.xlen("actions_approved") > len(messages):
        messages.append(await queue.read_one(redis, "actions_approved", "w"))
    await asyncio.gather(*(worker.handle_decision(m) for m in messages if m))
    assert await redis.xlen("actions_approved") == 0


async def test_auto_action_runs_and_is_verified(sessions: Sessions, incident: uuid.UUID) -> None:
    rig = Rig(sessions)
    await rig.flow.decide_and_act(incident, diagnosis(RESTART))
    assert await state(sessions, incident) == (("resolved", None), ["executed"])
    [action] = await actions(sessions, incident)
    assert (action.risk, action.decided_by, action.result) == ("auto", "policy", {"done": True})
    assert action.executed_at is not None
    [(touched, alert)] = rig.verifier.calls
    assert touched == [("demo", "orders")] and alert.alertname == "PodNotHealthy"
    trace = await steps(sessions, incident)
    assert [s.kind for s in trace if s.kind != "note"] == ["policy", "action", "verify"]
    row = await load(sessions, incident)
    assert row.ticket_url == "https://github.com/me/repo/issues/1"
    [(title, labels, body)] = rig.github.issues
    assert "image_pull" in title and labels[-1] == "resolved" and "| verify |" in body
    assert [i.ticket_url for i in rig.slack.summaries] == [row.ticket_url]


async def test_approval_from_the_dashboard(
    settings: Settings, sessions: Sessions, redis: Any, incident: uuid.UUID
) -> None:
    rig = Rig(sessions)
    await rig.flow.decide_and_act(incident, diagnosis(UNDO), seen_revision=6)
    assert await state(sessions, incident) == (
        ("awaiting_approval", None),
        ["awaiting_approval"],
    )
    assert rig.executor.calls == [] and len(rig.slack.asked) == 1
    [action] = await actions(sessions, incident)
    row = await load(sessions, incident)
    assert (action.slack_message_ts, row.slack_thread_ts) == ("ts-1", "ts-1")

    first, second = await asyncio.gather(
        *(click(settings, sessions, redis, action.id, "approved") for _ in range(2))
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    assert await redis.xlen("actions_approved") == 1
    await deliver(sessions, redis, rig)
    assert await state(sessions, incident) == (("resolved", None), ["executed"])
    assert rig.executor.calls == [
        ("rollout_undo", "orders", {"to_revision": 5, "from_revision": 6})
    ]
    assert rig.slack.decisions == [("ts-1", "approved")]
    assert (await actions(sessions, incident))[0].decided_by == "dashboard"

    late = await click(settings, sessions, redis, action.id, "rejected")
    assert late.status_code == 409 and "executed" in late.json()["error"]["message"]
    assert (await click(settings, sessions, redis, uuid.uuid4(), "approved")).status_code == 404
    assert (await click(settings, sessions, redis, action.id, "maybe")).status_code == 422


async def test_nothing_runs_until_everything_is_decided(
    settings: Settings, sessions: Sessions, redis: Any, incident: uuid.UUID
) -> None:
    rig = Rig(sessions)
    await rig.flow.decide_and_act(incident, diagnosis(RESTART, UNDO, SCALE))
    assert (await state(sessions, incident))[1] == [
        "approved",
        "awaiting_approval",
        "awaiting_approval",
    ]
    _, undo, scale = await actions(sessions, incident)
    await click(settings, sessions, redis, undo.id, "approved")
    await deliver(sessions, redis, rig)
    assert rig.executor.calls == []
    # Both messages are processed at the same moment, yet the actions run once.
    await click(settings, sessions, redis, scale.id, "approved")
    await queue.enqueue_decision(redis, undo.id, "approved", "dashboard")
    await deliver(sessions, redis, rig)
    assert [c[0] for c in rig.executor.calls] == ["rollout_restart", "rollout_undo", "scale"]
    assert (await state(sessions, incident))[0] == ("resolved", None)


async def test_one_rejection_stops_everything(
    settings: Settings, sessions: Sessions, redis: Any, incident: uuid.UUID
) -> None:
    rig = Rig(sessions)
    await rig.flow.decide_and_act(incident, diagnosis(UNDO, SCALE))
    undo, _ = await actions(sessions, incident)
    await click(settings, sessions, redis, undo.id, "rejected")
    await deliver(sessions, redis, rig)
    assert await state(sessions, incident) == (
        ("escalated", "rejected_by_human"),
        ["rejected", "rejected"],
    )
    assert rig.executor.calls == [] and rig.github.issues[0][1][-1] == "needs-human"
    assert rig.slack.decisions == [("ts-1", "rejected"), ("ts-2", "rejected")]


async def test_blocked_actions_never_run(sessions: Sessions, incident: uuid.UUID) -> None:
    rig = Rig(sessions, auto_approve=True)
    zero, gone = {**SCALE, "replicas": 0}, {**RESTART, "deployment": "nope"}
    await rig.flow.decide_and_act(incident, diagnosis(zero, gone))
    assert await state(sessions, incident) == (
        ("escalated", "no_actions_proposed:all_blocked"),
        ["blocked", "blocked"],
    )
    assert rig.executor.calls == []


async def test_eval_mode_approves_but_does_not_report(
    sessions: Sessions, incident: uuid.UUID
) -> None:
    rig = Rig(sessions, auto_approve=True)
    await rig.flow.decide_and_act(incident, diagnosis({**SCALE, "replicas": 9}, UNDO))
    assert await state(sessions, incident) == (("resolved", None), ["blocked", "executed"])
    assert (await actions(sessions, incident))[1].decided_by == "eval-auto"
    assert rig.github.issues == [] and rig.slack.summaries == []


async def test_weak_diagnoses_go_to_a_human(sessions: Sessions) -> None:
    for d, reason in (
        (diagnosis(RESTART, confidence=0.59), "low_confidence"),
        (diagnosis(RESTART, category="unknown"), "unknown_category"),
        (diagnosis(), "no_actions_proposed"),
    ):
        rig = Rig(sessions)
        incident_id = await add_incident(sessions, status="diagnosed")
        await rig.flow.decide_and_act(incident_id, d)
        assert await state(sessions, incident_id) == (("escalated", reason), [])
        assert rig.executor.calls == [] and len(rig.slack.summaries) == 1


async def test_failures_escalate(sessions: Sessions, incident: uuid.UUID) -> None:
    rig = Rig(sessions, auto_approve=True)
    rig.executor.errors["rollout_undo"] = "no previous revision"
    await rig.flow.decide_and_act(incident, diagnosis(UNDO, RESTART))
    assert await state(sessions, incident) == (
        ("escalated", "action_failed:rollout_undo: no previous revision"),
        ["failed", "failed"],
    )
    assert len(rig.executor.calls) == 1

    other = await add_incident(sessions, status="diagnosed")
    rig = Rig(sessions)
    rig.verifier.ok = False
    await rig.flow.decide_and_act(other, diagnosis(RESTART))
    assert await state(sessions, other) == (("escalated", "verify_timeout"), ["executed"])
    assert not await rig.flow.escalate(other, EscalationReason.INTERNAL_ERROR)


async def test_slack_outage_leaves_the_dashboard(sessions: Sessions, incident: uuid.UUID) -> None:
    rig = Rig(sessions)
    rig.slack.down = True
    await rig.flow.decide_and_act(incident, diagnosis(UNDO))
    assert (await state(sessions, incident))[0] == ("awaiting_approval", None)
    assert "approve in the dashboard" in (
        (await steps(sessions, incident))[-1].result_excerpt or ""
    )


async def test_slack_click(sessions: Sessions, redis: Any, incident: uuid.UUID) -> None:
    class Client:
        def __init__(self) -> None:
            self.updates: list[dict[str, Any]] = []
            self.ephemeral: list[str] = []

        async def chat_update(self, **kwargs: Any) -> None:
            self.updates.append(kwargs)

        async def chat_postEphemeral(self, **kwargs: Any) -> None:
            self.ephemeral.append(kwargs["text"])

    acks = []

    async def ack() -> None:
        acks.append(1)

    rig, client = Rig(sessions), Client()
    await rig.flow.decide_and_act(incident, diagnosis(UNDO))
    [action] = await actions(sessions, incident)
    body = {
        "user": {"id": "U1"},
        "channel": {"id": "C1"},
        "actions": [{"value": str(action.id)}],
        "message": {"ts": "ts-1", "blocks": [{"type": "header"}, {"type": "actions"}]},
    }
    clicks = Clicks(sessions, redis)
    await clicks.approve(ack, body, client)
    await clicks.reject(ack, body, client)
    assert len(acks) == 2 and client.ephemeral == ["Already decided"]
    [update_] = client.updates
    assert update_["ts"] == "ts-1" and "Approved by <@U1>" in update_["text"]
    assert [b["type"] for b in update_["blocks"]] == ["header", "context"]
    assert await redis.xlen("actions_approved") == 1
    await deliver(sessions, redis, rig)
    assert rig.slack.decisions == []  # the bot has already updated the message
    assert (await actions(sessions, incident))[0].decided_by == "slack:U1"


async def test_housekeeping(
    settings: Settings, sessions: Sessions, redis: Any, incident: uuid.UUID
) -> None:
    async def tick() -> bool:
        await redis.delete("housekeeping:lock")
        return await Housekeeping(sessions, redis, rig.flow, 30).tick()

    async def age(model: Any, column: str, key: Any, **delta: float) -> None:
        async with sessions() as session:
            query = update(model).where(key).values({column: utcnow() - timedelta(**delta)})
            await session.execute(query)
            await session.commit()

    rig = Rig(sessions)
    await rig.flow.decide_and_act(incident, diagnosis(UNDO))
    assert await tick() and (await state(sessions, incident))[0][0] == "awaiting_approval"
    assert not await Housekeeping(sessions, redis, rig.flow, 30).tick()  # locked

    await age(AgentStep, "created_at", AgentStep.incident_id == incident, minutes=25)
    await tick()  # waiting for a human is not "stuck"
    assert (await state(sessions, incident))[0][0] == "awaiting_approval"
    await age(Action, "created_at", Action.incident_id == incident, minutes=31)
    await tick()
    assert await state(sessions, incident) == (("escalated", "approval_timeout"), ["expired"])
    assert rig.slack.decisions == [("ts-1", "expired")]

    # A decision that never reached the queue is picked up from the database.
    lost = await add_incident(sessions, status="diagnosed")
    await rig.flow.decide_and_act(lost, diagnosis(UNDO))
    [action] = await actions(sessions, lost)
    await click(settings, sessions, redis, action.id, "approved")
    await age(Incident, "updated_at", Incident.id == lost, minutes=2)
    await tick()
    assert (await state(sessions, lost))[0] == ("resolved", None)

    stuck = await add_incident(sessions, status="remediating")
    fresh = await add_incident(sessions, status="investigating")
    old = await add_incident(sessions, status="resolved", resolved_at=utcnow())
    kept = await add_incident(sessions, status="resolved", resolved_at=utcnow(), source="eval")
    await age(Incident, "received_at", Incident.id == stuck, minutes=21)
    await age(Incident, "received_at", Incident.id.in_([old, kept]), days=31)
    for key in await redis.keys("housekeeping:*"):
        await redis.delete(key)
    await tick()
    assert (await state(sessions, stuck))[0] == ("escalated", "internal_error:stuck")
    assert (await state(sessions, fresh))[0] == ("investigating", None)
    assert (await load(sessions, kept)).id == kept
    async with sessions() as session:
        assert await session.get(Incident, old) is None


async def test_verification_survives_a_worker_crash(sessions: Sessions, redis: Any) -> None:
    incident_id = await add_incident(sessions, status="verifying")
    rig = Rig(sessions)

    async def unused(_: uuid.UUID) -> None:
        raise AssertionError("must not investigate again")

    await queue.ensure_groups(redis)
    worker = make_worker(sessions, redis, unused, "w", flow=rig.flow)
    message = ("1-0", {"incident_id": str(incident_id)})
    await worker.handle(message)
    assert (await state(sessions, incident_id))[0] == ("verifying", None)
    await worker.handle(message, reclaimed=True)
    assert (await state(sessions, incident_id))[0] == ("resolved", None)


async def age_actions(sessions: Sessions, minutes: int) -> None:
    async with sessions() as session:
        await session.execute(
            update(Action).values(executed_at=Action.executed_at - timedelta(minutes=minutes))
        )
        await session.commit()


async def test_late_alerts_do_not_undo_a_repair(sessions: Sessions) -> None:
    """Seen live: the second alert of a fault rolled the repaired deployment back to the broken
    revision, once as "the previous one" and once by its number."""
    rig = Rig(sessions, auto_approve=True)
    rig.executor.result = {"from_revision": 6, "to_revision": 5}

    async def handle(proposed: dict[str, Any], seen: int) -> tuple[Any, Any]:
        ident = await add_incident(sessions, status="diagnosed", alertname="A", category="oom")
        await rig.flow.decide_and_act(ident, diagnosis(proposed), seen_revision=seen)
        (action,) = await actions(sessions, ident)
        return await load(sessions, ident), action

    row, action = await handle(UNDO, 6)
    assert (row.status, action.args) == ("resolved", {"to_revision": 5, "from_revision": 6})
    assert len(rig.executor.calls) == 1
    rig.cluster.revision = 7  # revision 5 again, under a new number; 6 is the broken one

    for proposed in (UNDO, {**UNDO, "to_revision": 6}, RESTART):  # within the cooldown: check only
        row, action = await handle(proposed, 7)
        assert (row.status, action.status) == ("resolved", "executed")
        assert action.result["noop"] and "only checking" in action.policy_reason
    rig.verifier.ok = False  # and if that was not the fix, a human takes over
    assert (await handle(UNDO, 7))[0].status == "escalated"
    rig.verifier.ok = True
    assert len(rig.executor.calls) == 1

    await age_actions(sessions, 10)
    _, action = await handle({**UNDO, "to_revision": 6}, 7)  # later: 6 is still known to be bad
    assert action.args["to_revision"] == 5 and len(rig.executor.calls) == 2
    assert "revision 6 was proposed" in action.policy_reason

    await age_actions(sessions, 10)
    rig.cluster.created = utcnow()  # recreated: numbers started again, 6 is another revision now
    _, action = await handle({**UNDO, "to_revision": 6}, 7)
    assert action.status == "executed" and len(rig.executor.calls) == 3


@pytest.mark.parametrize("first", [UNDO, RESTART])
async def test_a_new_fault_during_the_cooldown_is_repaired(
    sessions: Sessions, first: dict[str, Any]
) -> None:
    """Seen live: a bad release minutes after an unrelated repair was only watched, not fixed."""
    rig = Rig(sessions, auto_approve=True)
    rig.executor.result = {"from_revision": 6, "to_revision": 5}
    ident = await add_incident(sessions, status="diagnosed", alertname="A", category="oom")
    await rig.flow.decide_and_act(ident, diagnosis(first), seen_revision=6)

    rig.cluster.revision = 8  # 7 is the repair, 8 was deployed after it
    ident = await add_incident(sessions, status="diagnosed", alertname="B", category="bad_deploy")
    await rig.flow.decide_and_act(ident, diagnosis(UNDO), seen_revision=8)
    (action,) = await actions(sessions, ident)
    assert (action.status, action.args) == ("executed", {"to_revision": 7, "from_revision": 8})
    assert len(rig.executor.calls) == 2
