"""Client-side LLM limits, shared by every worker pod through Redis (F6).

- per-model sliding 60 s window in a sorted set (`llm:ratelimit:{model}`)
- one UTC-day counter for all models (`llm:calls:{date}`)
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.llm.base import DailyCapReached, RateLimitedError

WINDOW_S = 60.0
MAX_WAIT_S = 30.0


def daily_key(now: float | None = None) -> str:
    """Redis key of the request counter for the UTC day containing `now`."""
    moment = datetime.fromtimestamp(time.time() if now is None else now, UTC)
    return f"llm:calls:{moment:%Y-%m-%d}"


class RateLimiter:
    """Blocks until a request is allowed, or raises."""

    def __init__(
        self,
        redis: Any,
        rpm: int,
        daily_cap: int,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._redis = redis
        self._rpm = rpm
        self._cap = daily_cap
        self._clock = clock
        self._sleep = sleep

    async def acquire(self, model: str) -> None:
        """Take one request slot for `model`.

        Raises DailyCapReached, or RateLimitedError when the wait would exceed MAX_WAIT_S.
        """
        if int(await self._redis.get(daily_key(self._clock())) or 0) >= self._cap:
            raise DailyCapReached(f"daily cap of {self._cap} LLM calls reached")

        waited = 0.0
        while (wait := await self._try_slot(model)) > 0:
            if waited + wait > MAX_WAIT_S:
                raise RateLimitedError(f"local limit of {self._rpm} rpm for {model}", wait)
            await self._sleep(wait)
            waited += wait

        key = daily_key(self._clock())
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, 172800)
            count, _ = await pipe.execute()
        if count > self._cap:  # another worker took the last call since the check above
            raise DailyCapReached(f"daily cap of {self._cap} LLM calls reached")

    async def _try_slot(self, model: str) -> float:
        """Return 0 if a slot was taken, else the seconds until the oldest entry expires.

        Add-then-count inside one MULTI means concurrent workers can never exceed the limit.
        (Not the rank: entries with equal timestamps are ordered by their random member.)
        """
        key = f"llm:ratelimit:{model}"
        now = self._clock()
        member = uuid.uuid4().hex
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now - WINDOW_S)
            pipe.zadd(key, {member: now})
            pipe.zcard(key)
            pipe.zrange(key, 0, 0, withscores=True)
            pipe.expire(key, 120)
            _, _, count, oldest, _ = await pipe.execute()
        if count <= self._rpm:
            return 0.0
        await self._redis.zrem(key, member)
        return max(0.05, float(oldest[0][1]) + WINDOW_S - now + 0.01)
