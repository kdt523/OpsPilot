"""Queue delivery, locking, crash recovery and shutdown (F3)."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app import main_worker, metrics, queue
from app.db.session import Sessions
from app.main_worker import serve_ops
from tests.integration.helpers import add_incident, load, make_worker

pytestmark = pytest.mark.integration


class Recorder:
    """An investigation stub that remembers its calls."""

    def __init__(self, body: Callable[[uuid.UUID], Awaitable[None]] | None = None) -> None:
        self.calls: list[uuid.UUID] = []
        self._body = body

    async def __call__(self, incident_id: uuid.UUID) -> None:
        self.calls.append(incident_id)
        if self._body:
            await self._body(incident_id)


async def until(condition: Callable[[], Any]) -> None:
    async with asyncio.timeout(8):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def pending(redis: Any) -> int:
    return int((await redis.xpending("incidents", "workers"))["pending"])


@pytest.fixture
async def queued(sessions: Sessions, redis: Any) -> uuid.UUID:
    """One incident waiting in the stream, enqueued before any worker existed."""
    incident_id = await add_incident(sessions)
    await queue.enqueue_incident(redis, incident_id)
    await queue.ensure_groups(redis)
    await queue.ensure_groups(redis)  # idempotent
    return incident_id


async def test_two_workers_one_message(sessions: Sessions, redis: Any, queued: uuid.UUID) -> None:
    seen = Recorder()
    workers = [make_worker(sessions, redis, seen, name) for name in ("w1", "w2")]
    runs = [asyncio.create_task(w.run()) for w in workers]
    await until(lambda: seen.calls)
    await queue.enqueue_incident(redis, queued)  # a duplicate delivery is harmless
    await asyncio.sleep(0.5)
    for w in workers:
        w.stopping.set()
    await asyncio.wait_for(asyncio.gather(*runs), 5)
    assert seen.calls == [queued]
    row = await load(sessions, queued)
    assert (row.status, row.investigation_attempts) == ("investigating", 1)
    assert await redis.xlen("incidents") == 0  # acknowledged and deleted
    assert await redis.exists(f"lock:incident:{queued}") == 0


async def test_concurrent_duplicates_are_locked_out(
    sessions: Sessions, redis: Any, queued: uuid.UUID
) -> None:
    gate = asyncio.Event()

    async def wait(_: uuid.UUID) -> None:
        await gate.wait()

    seen = Recorder(wait)
    first, second = (make_worker(sessions, redis, seen, name) for name in ("w1", "w2"))
    message = await queue.read_one(redis, "incidents", "w1")
    assert message is not None
    running = asyncio.create_task(first.handle(message))
    await until(lambda: seen.calls)
    await second.handle(message, reclaimed=True)
    assert await pending(redis) == 1  # kept: the lock holder might be dead
    gate.set()
    await running
    assert seen.calls == [queued] and await pending(redis) == 0


async def test_crashed_message_is_reclaimed_once(
    sessions: Sessions, redis: Any, queued: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def die(_: uuid.UUID) -> None:
        raise asyncio.CancelledError

    dead = make_worker(sessions, redis, Recorder(die), "dead")
    message = await queue.read_one(redis, "incidents", "dead")
    assert message is not None
    with pytest.raises(asyncio.CancelledError):
        await dead.handle(message)
    assert await pending(redis) == 1
    assert (await load(sessions, queued)).status == "investigating"

    monkeypatch.setattr(main_worker, "RECLAIM_IDLE_MS", 0)
    seen = Recorder()
    worker = make_worker(sessions, redis, seen, "alive")
    run = asyncio.create_task(worker.run())
    await until(lambda: seen.calls)
    worker.stopping.set()
    await asyncio.wait_for(run, 5)
    assert seen.calls == [queued]
    assert (await load(sessions, queued)).investigation_attempts == 2
    assert await redis.xlen("incidents") == 0


async def test_second_crash_escalates(sessions: Sessions, redis: Any) -> None:
    incident_id = await add_incident(sessions, status="investigating", investigation_attempts=2)
    seen = Recorder()
    await queue.ensure_groups(redis)
    message = ("1-0", {"incident_id": str(incident_id)})
    await make_worker(sessions, redis, seen, "w").handle(message, reclaimed=True)
    row = await load(sessions, incident_id)
    assert (row.status, row.escalation_reason) == ("escalated", "internal_error:crash_loop")
    assert seen.calls == []


async def test_restarted_container_takes_over_its_own_lock(
    sessions: Sessions, redis: Any, queued: uuid.UUID
) -> None:
    await queue.acquire_lock(redis, queued, "pod-a")  # left behind by the previous container
    message = await queue.read_one(redis, "incidents", "pod-a")
    assert message is not None
    seen = Recorder()
    await make_worker(sessions, redis, seen, "pod-b").handle(message, reclaimed=True)
    assert seen.calls == [] and await pending(redis) == 1
    await make_worker(sessions, redis, seen, "pod-a").handle(message, reclaimed=True)
    assert seen.calls == [queued] and await pending(redis) == 0


async def test_unexpected_errors_escalate(
    sessions: Sessions, redis: Any, queued: uuid.UUID
) -> None:
    async def fail(_: uuid.UUID) -> None:
        raise KeyError("x")

    message = await queue.read_one(redis, "incidents", "w")
    assert message is not None
    await make_worker(sessions, redis, Recorder(fail), "w").handle(message)
    row = await load(sessions, queued)
    assert (row.status, row.escalation_reason) == ("escalated", "internal_error:KeyError")
    assert await pending(redis) == 0


async def test_database_outage_keeps_the_message(
    sessions: Sessions, redis: Any, queued: uuid.UUID
) -> None:
    async def outage(_: uuid.UUID) -> None:
        raise ConnectionRefusedError

    message = await queue.read_one(redis, "incidents", "w")
    assert message is not None
    await make_worker(sessions, redis, Recorder(outage), "w").handle(message)
    assert await pending(redis) == 1
    assert (await load(sessions, queued)).status == "investigating"


async def test_bad_and_missing_incidents_are_acknowledged(sessions: Sessions, redis: Any) -> None:
    await queue.ensure_groups(redis)
    await redis.xadd("incidents", {"incident_id": "junk"})
    await redis.xadd("incidents", {"incident_id": str(uuid.uuid4())})
    seen = Recorder()
    worker = make_worker(sessions, redis, seen, "w")
    for _ in range(2):
        message = await queue.read_one(redis, "incidents", "w")
        assert message is not None
        await worker.handle(message)
    assert seen.calls == [] and await redis.xlen("incidents") == 0


async def test_shutdown_lets_the_investigation_finish(
    sessions: Sessions, redis: Any, queued: uuid.UUID
) -> None:
    finished = []

    async def slow(incident_id: uuid.UUID) -> None:
        await asyncio.sleep(1)
        finished.append(incident_id)

    seen = Recorder(slow)
    worker = make_worker(sessions, redis, seen, "w")
    run = asyncio.create_task(worker.run())
    await until(lambda: seen.calls)
    worker.stopping.set()  # what SIGTERM does
    await asyncio.wait_for(run, 5)
    assert finished == [queued] and await pending(redis) == 0


async def test_gauges_and_ops_server(sessions: Sessions, redis: Any) -> None:
    await add_incident(sessions, status="diagnosed")
    await redis.xadd("incidents", {"incident_id": "x"})
    worker = make_worker(sessions, redis, Recorder(), "w")
    loop = asyncio.create_task(worker.gauges_loop())
    await until(lambda: metrics.open_incidents.labels("diagnosed")._value.get() == 1)
    assert metrics.queue_depth.labels("incidents")._value.get() == 1
    worker.stopping.set()
    await loop

    server = serve_ops(worker, port=0)
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(base + path, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    status, body = await asyncio.to_thread(get, "/metrics")
    assert status == 200 and "opspilot_open_incidents" in body
    status, body = await asyncio.to_thread(get, "/healthz")
    assert (status, json.loads(body)) == (200, {"ok": True})
    worker.heartbeat -= 1000
    assert (await asyncio.to_thread(get, "/healthz"))[0] == 503
    assert (await asyncio.to_thread(get, "/x"))[0] == 404
    server.shutdown()
