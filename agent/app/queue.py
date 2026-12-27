"""Redis Streams queue, webhook dedupe and per-incident locks (F1, F3, DATA_MODEL section 5)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.config import Settings

INCIDENTS = "incidents"
ACTIONS_APPROVED = "actions_approved"
GROUP = "workers"
MAXLEN = 10_000
DEDUPE_TTL_S = 1800
LOCK_TTL_S = 900
BLOCK_MS = 5000

Message = tuple[str, dict[str, str]]


def make_redis(settings: Settings) -> Redis:
    """Redis client with str replies.

    redis-py defaults to a 5 s socket timeout, which would abort every idle 5 s XREADGROUP BLOCK.
    """
    client: Redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=BLOCK_MS / 1000 + 10,
        socket_connect_timeout=3,
    )
    return client


# ── producer side (api) ──


async def claim_fingerprint(redis: Any, fingerprint: str, incident_id: uuid.UUID) -> bool:
    """True if this fingerprint was not seen in the last 30 minutes."""
    return bool(
        await redis.set(f"dedupe:{fingerprint}", str(incident_id), nx=True, ex=DEDUPE_TTL_S)
    )


async def release_fingerprint(redis: Any, fingerprint: str) -> None:
    """Undo claim_fingerprint after a failed insert."""
    await redis.delete(f"dedupe:{fingerprint}")


async def enqueue_incident(redis: Any, incident_id: uuid.UUID) -> None:
    """Hand an incident to the workers."""
    await redis.xadd(
        INCIDENTS,
        {"incident_id": str(incident_id), "enqueued_at": datetime.now(UTC).isoformat()},
        maxlen=MAXLEN,
        approximate=True,
    )


async def enqueue_decision(
    redis: Any, action_id: uuid.UUID, decision: str, decided_by: str
) -> None:
    """Tell the workers that a human approved or rejected an action."""
    await redis.xadd(
        ACTIONS_APPROVED,
        {"action_id": str(action_id), "decision": decision, "decided_by": decided_by},
        maxlen=MAXLEN,
        approximate=True,
    )


# ── consumer side (worker) ──


async def ensure_groups(redis: Any) -> None:
    """Create the consumer groups if needed.

    Starts at 0, not `$`: alerts may be queued before the very first worker comes up.
    """
    for stream in (INCIDENTS, ACTIONS_APPROVED):
        try:
            await redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise


async def read_one(redis: Any, stream: str, consumer: str) -> Message | None:
    """Block up to 5 s for the next new message."""
    reply = await redis.xreadgroup(GROUP, consumer, {stream: ">"}, count=1, block=BLOCK_MS)
    if not reply:
        return None
    _, messages = reply[0]
    message: Message = messages[0]
    return message


async def reclaim(redis: Any, stream: str, consumer: str, min_idle_ms: int) -> list[Message]:
    """Take over messages another consumer read but never acknowledged."""
    reply = await redis.xautoclaim(stream, GROUP, consumer, min_idle_ms, "0-0", count=10)
    return [(mid, fields) for mid, fields in reply[1] if fields]


async def ack(redis: Any, stream: str, message_id: str) -> None:
    """Acknowledge and delete, so XLEN is the real queue depth."""
    await redis.xack(stream, GROUP, message_id)
    await redis.xdel(stream, message_id)


async def acquire_lock(redis: Any, incident_id: uuid.UUID, owner: str) -> str | None:
    """Take the incident lock. Returns None on success, else the current owner."""
    key = f"lock:incident:{incident_id}"
    if await redis.set(key, owner, nx=True, ex=LOCK_TTL_S):
        return None
    holder: str | None = await redis.get(key)
    return holder or "unknown"


async def release_lock(redis: Any, incident_id: uuid.UUID, owner: str) -> None:
    """Drop the lock if we still hold it."""
    key = f"lock:incident:{incident_id}"
    if await redis.get(key) == owner:
        await redis.delete(key)
