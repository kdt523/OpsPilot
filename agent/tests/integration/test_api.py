"""Webhook, REST API, schema and state machine on real Postgres and Redis (F1, F2, F18, F19)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import select

from app import metrics
from app.config import Settings
from app.db.enums import IncidentStatus, StepKind
from app.db.models import Base, EvalRun, Incident, utcnow
from app.db.session import Sessions, make_engine, make_sessions
from app.db.transitions import IllegalTransition, add_step, transition
from app.main_api import create_app
from tests.integration.helpers import add_incident, load, steps

pytestmark = pytest.mark.integration
HEADERS = {"Authorization": "Bearer secret"}


@pytest.fixture
async def api(settings: Settings, sessions: Sessions, redis: Any) -> AsyncIterator[Any]:
    transport = httpx.ASGITransport(create_app(settings, sessions, redis))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def am_payload(status: str = "firing", fingerprint: str = "a1b2") -> dict[str, Any]:
    """DATA_MODEL 6.1 example."""
    return {
        "version": "4",
        "status": status,
        "receiver": "opspilot",
        "alerts": [
            {
                "status": status,
                "labels": {
                    "alertname": "PodNotHealthy",
                    "namespace": "demo",
                    "pod": "orders-7c9d8f6b5-x2k4q",
                    "deployment": "orders",
                    "severity": "critical",
                },
                "annotations": {"summary": "Container shop is ImagePullBackOff"},
                "startsAt": "2026-10-03T10:15:02.123Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": fingerprint,
                "generatorURL": "http://prometheus/graph",
            }
        ],
    }


async def post(api: Any, body: dict[str, Any]) -> dict[str, int]:
    r = await api.post("/webhooks/alertmanager", json=body, headers=HEADERS)
    assert r.status_code == 202
    return {k: v for k, v in r.json().items() if v}


async def test_models_match_the_migration(settings: Settings, sessions: Sessions) -> None:
    engine = make_engine(settings)
    async with engine.connect() as connection:
        diff = await connection.run_sync(
            lambda c: compare_metadata(
                MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata
            )
        )
    await engine.dispose()
    assert diff == []


async def test_firing_alert_creates_one_queued_incident(
    api: Any, sessions: Sessions, redis: Any
) -> None:
    assert await post(api, am_payload()) == {"accepted": 1}
    assert await post(api, am_payload()) == {"deduped": 1}
    async with sessions() as session:
        [incident] = await session.scalars(select(Incident))
    assert (incident.status, incident.deployment, incident.severity) == (
        "received",
        "orders",
        "critical",
    )
    assert incident.alert_starts_at is not None
    [(_, fields)] = await redis.xrange("incidents")
    assert fields["incident_id"] == str(incident.id)
    assert await redis.get("dedupe:a1b2") == str(incident.id)
    assert 1700 < await redis.ttl("dedupe:a1b2") <= 1800


async def test_a_fault_that_returns_after_its_resolution_is_not_ignored(
    api: Any, sessions: Sessions, redis: Any
) -> None:
    """Within the 30 minute dedupe window, only a new firing episode opens a new incident."""
    await add_incident(sessions, fingerprint="a1b2", status="resolved", resolved_at=utcnow())
    await redis.set("dedupe:a1b2", "x", ex=1800)
    assert await post(api, am_payload()) == {"deduped": 1}  # fires since before the resolution
    again = am_payload()
    again["alerts"][0]["startsAt"] = (utcnow() + timedelta(seconds=1)).isoformat()
    assert await post(api, again) == {"accepted": 1}
    assert await post(api, again) == {"deduped": 1}
    assert await redis.xlen("incidents") == 1


async def test_unique_index_backs_up_the_redis_dedupe(api: Any, redis: Any) -> None:
    await post(api, am_payload())
    await redis.flushdb()
    assert await post(api, am_payload()) == {"deduped": 1}
    assert await redis.xlen("incidents") == 0


async def test_same_alert_after_the_incident_closed_is_new(
    api: Any, sessions: Sessions, redis: Any
) -> None:
    await post(api, am_payload())
    async with sessions() as session:
        incident = (await session.scalars(select(Incident))).one()
        await transition(session, incident, IncidentStatus.ESCALATED)
        await session.commit()
    await redis.delete("dedupe:a1b2")
    assert await post(api, am_payload()) == {"accepted": 1}


async def test_resolved_alert_adds_one_note(api: Any, sessions: Sessions) -> None:
    await post(api, am_payload())
    for _ in range(2):
        assert await post(api, am_payload("resolved")) == {"resolved_upstream": 1}
    assert await post(api, am_payload("resolved", "other")) == {"ignored": 1}
    async with sessions() as session:
        incident = (await session.scalars(select(Incident))).one()
    assert incident.upstream_resolved_at is not None and incident.status == "received"
    [step] = await steps(sessions, incident.id)
    assert (step.kind, step.result_excerpt) == ("note", "alert resolved upstream")


async def test_enqueue_failure_leaves_nothing_behind(
    settings: Settings, sessions: Sessions, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import ConnectionError

    async def fail(*_: Any, **__: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(redis, "xadd", fail)
    transport = httpx.ASGITransport(create_app(settings, sessions, redis))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/webhooks/alertmanager", json=am_payload(), headers=HEADERS)
    assert r.status_code == 503
    async with sessions() as session:
        assert (await session.scalars(select(Incident))).all() == []
    assert await redis.exists("dedupe:a1b2") == 0


async def test_manual_incident_and_conflict(api: Any, redis: Any) -> None:
    body = {"namespace": "demo", "deployment": "orders", "description": "checkout is slow"}
    first = await api.post("/api/incidents/manual", json=body)
    if utcnow().second >= 58:  # the fingerprint contains the minute
        await asyncio.sleep(3)
        first = await api.post("/api/incidents/manual", json=body)
    assert first.status_code == 201
    created = first.json()
    assert (created["source"], created["alertname"], created["severity"]) == (
        "manual",
        "Manual",
        "info",
    )
    assert await redis.xlen("incidents") >= 1
    second = await api.post("/api/incidents/manual", json=body)
    assert second.status_code == 409
    assert second.json()["error"]["incident_id"] == created["id"]


async def test_pagination_covers_every_row_once(api: Any, sessions: Sessions) -> None:
    now = utcnow()
    ids = set()
    for i in range(7):  # pairs share a timestamp, so the id has to break ties
        received = now - timedelta(minutes=i // 2)
        ids.add(str(await add_incident(sessions, received_at=received)))
    seen: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = (await api.get(f"/api/incidents?limit=3{cursor}")).json()
        seen += page["items"]
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert len(seen) == 7 and {i["id"] for i in seen} == ids
    times = [i["received_at"] for i in seen]
    assert times == sorted(times, reverse=True)
    assert (await api.get("/api/incidents?namespace=other")).json()["items"] == []
    assert len((await api.get("/api/incidents?status=received")).json()["items"]) == 7


async def test_detail_and_404(api: Any, sessions: Sessions) -> None:
    incident_id = await add_incident(sessions, confidence=0.93, alert_labels={"a": "b"})
    async with sessions() as session:
        for text in ("first", "second"):
            await add_step(session, incident_id, StepKind.NOTE, result_excerpt=text)
        await session.commit()
    body = (await api.get(f"/api/incidents/{incident_id}")).json()
    assert [s["result_excerpt"] for s in body["steps"]] == ["first", "second"]
    assert body["confidence"] == 0.93 and body["alert_labels"] == {"a": "b"}
    assert body["actions"] == []
    missing = await api.get(f"/api/incidents/{uuid.uuid4()}")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "not_found")


async def test_stats(api: Any, sessions: Sessions, redis: Any) -> None:
    assert (await api.get("/api/stats")).json()["median_ttd_s"] is None
    now = utcnow()
    for seconds in (10, 20, 60):
        await add_incident(
            sessions,
            received_at=now - timedelta(hours=1),
            diagnosed_at=now - timedelta(hours=1) + timedelta(seconds=seconds),
            resolved_at=now - timedelta(hours=1) + timedelta(seconds=seconds * 2),
            status="resolved",
        )
    await add_incident(sessions, received_at=now - timedelta(days=2))
    run = uuid.uuid4()
    async with sessions() as session:
        for i, ok in enumerate((True, False)):
            session.add(
                EvalRun(
                    run_id=run,
                    scenario="oom",
                    attempt=i,
                    outcome="scored",
                    expected_category="oom",
                    category_correct=ok,
                    expected_fix=["rollout_undo"],
                    fixed=ok,
                )
            )
        await session.commit()
    await redis.set(f"llm:calls:{now:%Y-%m-%d}", 17)
    body = (await api.get("/api/stats")).json()
    assert (body["incidents_24h"], body["resolved_24h"], body["open_now"]) == (3, 3, 1)
    assert (body["median_ttd_s"], body["p90_ttd_s"], body["median_ttr_s"]) == (20, 52, 40)
    assert (body["llm_calls_today"], body["llm_daily_cap"]) == (17, 200)
    assert body["latest_eval"]["run_id"] == str(run)
    assert (body["latest_eval"]["runs"], body["latest_eval"]["category_accuracy"]) == (2, 0.5)

    listed = (await api.get("/api/evals")).json()
    assert [(r["run_id"], r["scored"], r["fix_rate"]) for r in listed] == [(str(run), 2, 0.5)]
    detail = (await api.get(f"/api/evals/{run}")).json()
    assert detail["totals"]["category_accuracy"] == 0.5
    assert [s["scenario"] for s in detail["per_scenario"]] == ["oom"]
    assert [a["fixed"] for a in detail["attempts"]] == [True, False]
    assert (await api.get(f"/api/evals/{uuid.uuid4()}")).status_code == 404


async def test_open_filter(api: Any, sessions: Sessions) -> None:
    waiting = await add_incident(sessions, status="awaiting_approval")
    await add_incident(sessions, status="resolved", resolved_at=utcnow(), fingerprint="other")
    items = (await api.get("/api/incidents?status=open")).json()["items"]
    assert [i["id"] for i in items] == [str(waiting)]
    assert (await api.get("/api/incidents?status=nope")).status_code == 422


async def test_readyz(api: Any, settings: Settings, redis: Any) -> None:
    assert (await api.get("/readyz")).status_code == 200
    down = settings.model_copy(update={"database_url": "postgresql+asyncpg://x:x@127.0.0.1:1/x"})
    engine = make_engine(down)
    transport = httpx.ASGITransport(create_app(down, make_sessions(engine), redis))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 503


async def test_happy_path_transitions_write_the_audit_trail(sessions: Sessions) -> None:
    incident_id = await add_incident(sessions, category="oom")
    counter = metrics.incidents_total.labels("oom", "resolved")
    before = counter._value.get()
    path = ["investigating", "diagnosed", "awaiting_approval", "remediating", "verifying"]
    async with sessions() as session:
        incident = await session.get_one(Incident, incident_id)
        for to in [*path, "resolved"]:
            await transition(session, incident, IncidentStatus(to))
        await session.commit()
    row = await load(sessions, incident_id)
    assert row.investigation_started_at and row.diagnosed_at and row.resolved_at
    assert row.escalated_at is None
    trace = await steps(sessions, incident_id)
    assert [s.step_no for s in trace] == [1, 2, 3, 4, 5, 6]
    assert trace[0].result_excerpt == "status: received → investigating"
    assert counter._value.get() == before + 1


@pytest.mark.parametrize(
    ("current", "to"),
    [
        ("received", "resolved"),
        ("received", "diagnosed"),
        ("investigating", "received"),
        ("diagnosed", "resolved"),
        ("resolved", "investigating"),
        ("escalated", "resolved"),
    ],
)
async def test_illegal_transitions(sessions: Sessions, current: str, to: str) -> None:
    stamps = {f"{current}_at": utcnow()} if current in ("resolved", "escalated") else {}
    incident_id = await add_incident(sessions, status=current, **stamps)
    async with sessions() as session:
        incident = await session.get_one(Incident, incident_id)
        with pytest.raises(IllegalTransition):
            await transition(session, incident, IncidentStatus(to), summary="must not be saved")
    row = await load(sessions, incident_id)
    assert (row.status, row.summary) == (current, None)
    [step] = await steps(sessions, incident_id)
    assert (step.kind, step.ok) == ("error", False)


async def test_concurrent_steps_get_distinct_numbers(sessions: Sessions) -> None:
    incident_id = await add_incident(sessions)

    async def write(i: int) -> None:
        async with sessions() as session:
            await add_step(session, incident_id, StepKind.NOTE, result_excerpt=str(i))
            await session.commit()

    await asyncio.gather(*(write(i) for i in range(8)))
    assert [s.step_no for s in await steps(sessions, incident_id)] == list(range(1, 9))


async def test_other_sites_cannot_decide(api: Any, sessions: Sessions) -> None:
    """Browsers send basic auth along with cross-site requests, but those cannot be JSON without a
    CORS preflight, which the api does not answer."""
    url = f"/api/actions/{uuid.uuid4()}/decision"
    body = b'{"decision": "approved"}'
    for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
        headers = {"Content-Type": content_type} if content_type else {}
        assert (await api.post(url, content=body, headers=headers)).status_code == 422
    json_type = {"Content-Type": "application/json"}
    assert (await api.post(url, content=body, headers=json_type)).status_code == 404
    preflight = {"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    assert "access-control-allow-origin" not in (await api.options(url, headers=preflight)).headers
