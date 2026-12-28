"""Primary/fallback failover with retries and a circuit breaker per model (F6)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import yaml
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app import metrics
from app.llm.base import (
    DailyCapReached,
    FailedAttempt,
    LLMError,
    LLMTurn,
    LLMUnavailable,
    ModelClient,
    RateLimitedError,
    ToolCall,
    ToolSpec,
    TransientLLMError,
)
from app.llm.ratelimit import WINDOW_S, RateLimiter
from app.logging import get_logger

log = get_logger(__name__)

ATTEMPTS = 3
BREAKER_FAILURES = 3
BREAKER_OPEN_S = 60
MAX_BACKOFF_S = 8.0

_backoff = wait_exponential_jitter(initial=2, max=MAX_BACKOFF_S)


def _retryable(exc: BaseException) -> bool:
    """Retry transient errors; for 429s only when the server's delay is short enough to be useful.

    Investigations have a 120 s budget, so a long Retry-After is better spent on the fallback.
    """
    if isinstance(exc, RateLimitedError):
        return exc.retry_after is None or exc.retry_after <= MAX_BACKOFF_S
    return isinstance(exc, TransientLLMError)


def _wait(state: RetryCallState) -> float:
    exc = state.outcome.exception() if state.outcome else None
    return max(_backoff(state), getattr(exc, "retry_after", None) or 0.0)


class FailoverLLM:
    """Tries each model in order. The loop only sees the turn; `LLMTurn.model` says who answered."""

    def __init__(
        self,
        models: Sequence[ModelClient],
        limiter: RateLimiter,
        redis: Any,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        prices: dict[str, dict[str, float]] | None = None,
    ) -> None:
        self._models = models
        self._limiter = limiter
        self._redis = redis
        self._clock = clock
        self._sleep = sleep
        self._prices = load_prices() if prices is None else prices
        self._failures: dict[str, int] = {}  # consecutive, per process

    def user_message(self, text: str) -> Any:
        """Delegates to the provider's format."""
        return self._models[0].user_message(text)

    def tool_results_message(self, results: Sequence[tuple[ToolCall, dict[str, Any]]]) -> Any:
        """Delegates to the provider's format."""
        return self._models[0].tool_results_message(results)

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        """One turn from the first model that answers. Raises DailyCapReached or LLMUnavailable.

        If none does, but one is only out of requests for this minute, waits once and tries again.
        """
        failed: list[FailedAttempt] = []
        turn, delay = await self._try_all(failed, system, history, tools)
        if turn is None and delay is not None and delay <= WINDOW_S:
            log.warning("llm_waiting", seconds=round(delay, 1))
            await self._sleep(delay)
            turn, _ = await self._try_all(failed, system, history, tools)
        if turn is None:
            raise LLMUnavailable(failed[-1].error if failed else "no models configured", failed)
        turn.failed_attempts = failed
        return turn

    async def _try_all(
        self,
        failed: list[FailedAttempt],
        system: str,
        history: list[Any],
        tools: Sequence[ToolSpec],
    ) -> tuple[LLMTurn | None, float | None]:
        """A turn, or else the seconds until the first rate limited model may be asked again."""
        delay: float | None = None
        for i, client in enumerate(self._models):
            if i > 0:
                metrics.llm_failover_total.labels(self._models[i - 1].model, client.model).inc()
                log.warning("llm_failover", to=client.model)
            if await self._breaker_open(client.model):
                failed.append(FailedAttempt(client.model, "circuit breaker open", 0, sent=False))
                continue
            try:
                async for attempt in AsyncRetrying(
                    stop=stop_after_attempt(ATTEMPTS),
                    wait=_wait,
                    retry=retry_if_exception(_retryable),
                    sleep=self._sleep,
                    reraise=True,
                ):
                    with attempt:
                        turn = await self._attempt(client, failed, system, history, tools)
            except DailyCapReached:
                raise
            except RateLimitedError as exc:
                delay = exc.retry_after if delay is None else delay
                continue
            except LLMError:
                continue
            return turn, None
        return None, delay

    async def _attempt(
        self,
        client: ModelClient,
        failed: list[FailedAttempt],
        system: str,
        history: list[Any],
        tools: Sequence[ToolSpec],
    ) -> LLMTurn:
        model = client.model
        await self._acquire(model, failed)
        start = time.monotonic()
        try:
            turn = await client.generate(system=system, history=history, tools=tools)
        except LLMError as exc:
            latency = int((time.monotonic() - start) * 1000)
            failed.append(FailedAttempt(model, f"{type(exc).__name__}: {exc}"[:500], latency))
            metrics.llm_requests_total.labels(model, exc.outcome).inc()
            log.warning("llm_error", model=model, error=type(exc).__name__, latency_ms=latency)
            await self._record_failure(model)
            raise
        self._failures[model] = 0
        self._record_success(turn)
        return turn

    async def _acquire(self, model: str, failed: list[FailedAttempt]) -> None:
        """Wait for a slot. Our own throttling is not a model failure, so the breaker ignores it."""
        try:
            await self._limiter.acquire(model)
        except RateLimitedError as exc:
            failed.append(FailedAttempt(model, f"RateLimitedError: {exc}", 0, sent=False))
            raise

    def _record_success(self, turn: LLMTurn) -> None:
        model = turn.model
        metrics.llm_requests_total.labels(model, "ok").inc()
        metrics.llm_tokens_total.labels(model, "in").inc(turn.tokens_in)
        metrics.llm_tokens_total.labels(model, "out").inc(turn.tokens_out)
        metrics.llm_tokens_total.labels(model, "thinking").inc(turn.tokens_thinking)
        metrics.llm_est_cost_usd_total.labels(model).inc(est_cost(turn, self._prices))
        log.info(
            "llm_call",
            model=model,
            latency_ms=turn.latency_ms,
            tokens_in=turn.tokens_in,
            tokens_out=turn.tokens_out,
            tokens_thinking=turn.tokens_thinking,
        )

    async def _record_failure(self, model: str) -> None:
        self._failures[model] = self._failures.get(model, 0) + 1
        if self._failures[model] >= BREAKER_FAILURES:
            self._failures[model] = 0
            until = self._clock() + BREAKER_OPEN_S
            await self._redis.set(f"llm:breaker:{model}", str(until), ex=BREAKER_OPEN_S)
            log.warning("llm_breaker_open", model=model, seconds=BREAKER_OPEN_S)

    async def _breaker_open(self, model: str) -> bool:
        until = await self._redis.get(f"llm:breaker:{model}")
        return until is not None and float(until) > self._clock()


def load_prices() -> dict[str, dict[str, float]]:
    """USD per 1M tokens from pricing.yaml."""
    path = Path(__file__).parents[1] / "pricing.yaml"
    prices: dict[str, dict[str, float]] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return prices


def est_cost(turn: LLMTurn, prices: dict[str, dict[str, float]]) -> float:
    """Estimated USD for one turn; 0 when the model has no price."""
    price = prices.get(turn.model, {})
    output = turn.tokens_out + turn.tokens_thinking
    return (turn.tokens_in * price.get("input", 0) + output * price.get("output", 0)) / 1e6
