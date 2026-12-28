"""Limiter, breaker, failover, Gemini mapping and replay (F6)."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from google.genai import types

from app.agent.loop import SUBMIT_SPEC
from app.config import Settings
from app.llm.base import (
    BadRequestLLMError,
    DailyCapReached,
    LLMUnavailable,
    RateLimitedError,
    ToolCall,
    TransientLLMError,
)
from app.llm.failover import FailoverLLM, est_cost
from app.llm.gemini import GeminiLLM, tool_results_message, user_message, uses_thinking_level
from app.llm.ratelimit import RateLimiter, daily_key
from app.llm.replay import CassetteMiss, RecordingLLM, ReplayLLM
from tests.fakes import FakeClock, FakeLLM, FakeRedis, turn

ASK: dict[str, Any] = {"system": "s", "history": [], "tools": []}


def limiter(redis: FakeRedis, clock: FakeClock, rpm: int = 8, cap: int = 200) -> RateLimiter:
    return RateLimiter(redis, rpm, cap, clock=clock, sleep=clock.sleep)


async def test_limiter_blocks_the_ninth_call_in_a_minute() -> None:
    clock, redis = FakeClock(), FakeRedis()
    lim = limiter(redis, clock)
    for _ in range(8):
        await lim.acquire("m")
        clock.now += 5
    assert clock.slept == []
    await lim.acquire("m")  # 40 s after the first call: waits until it leaves the window
    assert sum(clock.slept) == pytest.approx(20, abs=0.1)


async def test_limiter_refuses_long_waits_and_is_per_model() -> None:
    clock, redis = FakeClock(), FakeRedis()
    lim = limiter(redis, clock, rpm=1)
    await lim.acquire("a")
    with pytest.raises(RateLimitedError) as e:
        await lim.acquire("a")
    assert e.value.retry_after == pytest.approx(60, abs=0.1)
    assert clock.slept == []
    await lim.acquire("b")
    assert len(redis.data["llm:ratelimit:a"]) == 1  # the refused request left nothing behind


async def test_limiter_holds_for_equal_timestamps() -> None:
    for _ in range(20):  # members are random, so one round could pass by luck
        lim = limiter(FakeRedis(), FakeClock(), rpm=1)
        await lim.acquire("a")
        with pytest.raises(RateLimitedError):
            await lim.acquire("a")


async def test_daily_cap() -> None:
    clock, redis = FakeClock(), FakeRedis()
    lim = limiter(redis, clock, cap=2)
    await lim.acquire("m")
    await lim.acquire("m")
    with pytest.raises(DailyCapReached):
        await lim.acquire("m")
    assert redis.data[daily_key(clock.now)] == 2
    clock.now += 86_400
    await lim.acquire("m")


def failover(primary: FakeLLM, fallback: FakeLLM, clock: FakeClock, redis: FakeRedis) -> Any:
    primary.model, fallback.model = "primary", "fallback"
    lim = limiter(redis, clock, rpm=1000, cap=1000)
    return FailoverLLM([primary, fallback], lim, redis, clock, clock.sleep, prices={})


async def test_retries_then_fails_over_and_opens_the_breaker() -> None:
    from app import metrics

    clock, redis = FakeClock(), FakeRedis()
    primary, fallback = (
        FakeLLM(TransientLLMError("503")),
        FakeLLM(turn(text="hi", model="fallback")),
    )
    llm = failover(primary, fallback, clock, redis)
    counter = metrics.llm_failover_total.labels("primary", "fallback")
    before = counter._value.get()

    out = await llm.generate(**ASK)
    assert out.model == "fallback"
    assert [a.model for a in out.failed_attempts] == ["primary"] * 3
    assert len(primary.requests) == 3
    assert counter._value.get() == before + 1
    assert len(clock.slept) == 2 and all(2 <= s <= 9 for s in clock.slept)

    await llm.generate(**ASK)  # breaker open: the primary is not called
    assert len(primary.requests) == 3
    clock.now += 61
    await llm.generate(**ASK)
    assert len(primary.requests) == 6


async def test_waits_once_when_every_model_is_out_of_requests_for_this_minute() -> None:
    """Seen live: two incidents at the same second used up the minute, and both were escalated."""
    clock, redis = FakeClock(), FakeRedis()
    primary = FakeLLM(RateLimitedError("429", retry_after=40), turn())
    fallback = FakeLLM(RateLimitedError("daily quota", retry_after=12))
    answer = await failover(primary, fallback, clock, redis).generate(**ASK)
    assert clock.slept == [40]  # the delay of the preferred model
    assert len(primary.requests) == 2 and len(fallback.requests) == 1
    assert len(answer.failed_attempts) == 2


@pytest.mark.parametrize("delay", [None, 3600])
async def test_does_not_wait_for_long_or_unknown_delays(delay: float | None) -> None:
    clock, redis = FakeClock(), FakeRedis()
    limited = [FakeLLM(TransientLLMError("x")), FakeLLM(RateLimitedError("429", delay))]
    with pytest.raises(LLMUnavailable):
        await failover(*limited, clock, redis).generate(**ASK)
    assert all(s <= 9 for s in clock.slept)  # only the short pauses between attempts


async def test_both_models_down() -> None:
    clock, redis = FakeClock(), FakeRedis()
    llm = failover(FakeLLM(RateLimitedError("429")), FakeLLM(TransientLLMError("x")), clock, redis)
    with pytest.raises(LLMUnavailable) as e:
        await llm.generate(**ASK)
    assert len(e.value.failed_attempts) == 6


async def test_bad_request_and_long_retry_after_skip_retries() -> None:
    for error in (BadRequestLLMError("404 model gone"), RateLimitedError("429", retry_after=40)):
        clock, redis = FakeClock(), FakeRedis()
        primary = FakeLLM(error)
        llm = failover(primary, FakeLLM(turn(text="ok", model="fallback")), clock, redis)
        assert (await llm.generate(**ASK)).model == "fallback"
        assert len(primary.requests) == 1 and clock.slept == []


async def test_short_retry_after_is_honored() -> None:
    clock, redis = FakeClock(), FakeRedis()
    primary = FakeLLM(RateLimitedError("429", retry_after=7), turn(text="ok", model="primary"))
    llm = failover(primary, FakeLLM(turn()), clock, redis)
    assert (await llm.generate(**ASK)).model == "primary"
    assert clock.slept[0] >= 7


async def test_daily_cap_is_not_retried() -> None:
    clock, redis = FakeClock(), FakeRedis()
    primary = FakeLLM(turn())
    primary.model = "primary"
    llm = FailoverLLM([primary], limiter(redis, clock, cap=0), redis, clock, clock.sleep, prices={})
    with pytest.raises(DailyCapReached):
        await llm.generate(**ASK)
    assert primary.requests == []


def test_cost() -> None:
    t = turn(tokens=1_000_000)
    assert est_cost(t, {"fake": {"input": 1.0, "output": 2.0}}) == 3.0
    assert est_cost(t, {}) == 0


# ── Gemini over a mocked HTTP transport ──

SETTINGS = Settings(_env_file=None, gemini_api_key="k")  # type: ignore[call-arg]
CALL_PART = {
    "functionCall": {"id": "abc", "name": "list_pods", "args": {"namespace": "demo"}},
    "thoughtSignature": "c2ln",
}


def gemini_response(*parts: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"role": "model", "parts": list(parts)}}],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 30,
            },
        },
    )


def url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


@respx.mock
async def test_gemini_round_trip() -> None:
    model = "gemini-3.6-flash"
    route = respx.post(url(model)).mock(gemini_response(CALL_PART))
    llm = GeminiLLM(model, SETTINGS)
    history: list[Any] = [user_message("alert")]
    first = await llm.generate(system="sys", history=history, tools=[SUBMIT_SPEC])
    assert first.tool_calls == [ToolCall("abc", "list_pods", {"namespace": "demo"})]
    assert (first.tokens_in, first.tokens_out, first.tokens_thinking) == (100, 20, 30)

    history += [first.raw, tool_results_message([(first.tool_calls[0], {"ok": True})])]
    await llm.generate(system="sys", history=history, tools=[SUBMIT_SPEC])
    body = json.loads(route.calls[1].request.content)
    sent_back = body["contents"][1]["parts"][0]
    assert sent_back["thoughtSignature"].rstrip("=") == "c2ln"  # must survive the round trip
    response = body["contents"][2]["parts"][0]["functionResponse"]
    assert response == {"id": "abc", "name": "list_pods", "response": {"result": {"ok": True}}}
    config = body["generationConfig"]
    assert config["thinkingConfig"] == {"thinking_level": "LOW"}  # proto JSON takes either case
    assert "temperature" not in config


@respx.mock
async def test_gemini_25_uses_a_budget_and_temperature() -> None:
    model = "gemini-2.5-flash-lite"
    route = respx.post(url(model)).mock(gemini_response({"text": "hi"}))
    out = await GeminiLLM(model, SETTINGS).generate(
        system="s", history=[user_message("x")], tools=[SUBMIT_SPEC]
    )
    assert out.text == "hi" and out.tool_calls == []
    config = json.loads(route.calls[0].request.content)["generationConfig"]
    assert config["thinkingConfig"] == {"thinking_budget": 1024}
    assert config["temperature"] == 0.2


@respx.mock
@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(429, json={"error": {"code": 429, "message": "q"}}), RateLimitedError),
        (httpx.Response(503, json={"error": {"code": 503, "message": "x"}}), TransientLLMError),
        (httpx.Response(400, json={"error": {"code": 400, "message": "x"}}), BadRequestLLMError),
        (httpx.Response(404, json={"error": {"code": 404, "message": "x"}}), BadRequestLLMError),
        (httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}), TransientLLMError),
        (httpx.ReadTimeout("slow"), TransientLLMError),
    ],
)
async def test_gemini_errors(response: Any, error: type[Exception]) -> None:
    respx.post(url("gemini-3.6-flash")).mock(side_effect=[response])
    with pytest.raises(error):
        await GeminiLLM("gemini-3.6-flash", SETTINGS).generate(
            system="s", history=[user_message("x")], tools=[SUBMIT_SPEC]
        )


@respx.mock
async def test_gemini_retry_delay_is_parsed() -> None:
    detail = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"}
    body = {"error": {"code": 429, "message": "q", "details": [detail]}}
    respx.post(url("gemini-3.6-flash")).mock(httpx.Response(429, json=body))
    with pytest.raises(RateLimitedError) as e:
        await GeminiLLM("gemini-3.6-flash", SETTINGS).generate(
            system="s", history=[user_message("x")], tools=[SUBMIT_SPEC]
        )
    assert e.value.retry_after == 17


def test_thinking_style_by_model() -> None:
    assert uses_thinking_level("gemini-3.5-flash-lite")
    assert not uses_thinking_level("gemini-2.5-flash")


async def test_record_then_replay(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    live = FakeLLM(turn(("list_pods", {"namespace": "demo"}), model="m"))
    live.model = "m"
    live.script[0].raw = types.Content(  # type: ignore[union-attr]
        role="model", parts=[types.Part(text="t", thought_signature=b"sig")]
    )
    ask: dict[str, Any] = {"system": "s", "history": [user_message("a")], "tools": [SUBMIT_SPEC]}
    recorded = await RecordingLLM(live, path).generate(**ask)
    replayed = await ReplayLLM(["other", "m"], path).generate(**ask)
    assert replayed.tool_calls == recorded.tool_calls
    assert replayed.raw == recorded.raw
    with pytest.raises(CassetteMiss, match="last message"):
        await ReplayLLM(["m"], path).generate(**{**ask, "history": [user_message("b")]})
