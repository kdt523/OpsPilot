"""Gemini client on the google-genai SDK (function calling, manual tool execution)."""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

from app.config import Settings
from app.llm.base import (
    LOCAL_ID_PREFIX,
    BadRequestLLMError,
    LLMError,
    LLMTurn,
    RateLimitedError,
    ToolCall,
    ToolSpec,
    TransientLLMError,
)

REQUEST_TIMEOUT_S = 45


def user_message(text: str) -> types.Content:
    """A user text message."""
    return types.Content(role="user", parts=[types.Part(text=text)])


def tool_results_message(results: Sequence[tuple[ToolCall, dict[str, Any]]]) -> types.Content:
    """One user message holding a function response per call, in call order."""
    parts = [
        types.Part(
            function_response=types.FunctionResponse(
                id=None if call.id.startswith(LOCAL_ID_PREFIX) else call.id,
                name=call.name,
                response={"result": result},
            )
        )
        for call, result in results
    ]
    return types.Content(role="user", parts=parts)


def uses_thinking_level(model: str) -> bool:
    """Gemini 3+ takes `thinking_level` and deprecates temperature; 2.5 takes a token budget."""
    match = re.match(r"gemini-(\d+)", model)
    return match is None or int(match.group(1)) >= 3


class GeminiLLM:
    """One Gemini model. Retries, rate limits and failover live in failover.py."""

    def __init__(
        self, model: str, settings: Settings, http_client: httpx.AsyncClient | None = None
    ) -> None:
        self.model = model
        self._settings = settings
        # Our own httpx client keeps the SDK off aiohttp: one error family, mockable with respx.
        self._client = genai.Client(
            api_key=settings.gemini_api_key or "unset",
            http_options=types.HttpOptions(
                timeout=REQUEST_TIMEOUT_S * 1000,
                httpx_async_client=http_client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S),
            ),
        )

    user_message = staticmethod(user_message)
    tool_results_message = staticmethod(tool_results_message)

    def _config(self, system: str, tools: Sequence[ToolSpec]) -> types.GenerateContentConfig:
        s = self._settings
        if uses_thinking_level(self.model):
            thinking = types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(s.llm_thinking_level.upper())
            )
            temperature = None
        else:
            thinking = types.ThinkingConfig(thinking_budget=s.llm_thinking_budget)
            temperature = s.llm_temperature
        declarations = [
            types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=types.Schema.model_validate(t.parameters),
            )
            for t in tools
        ]
        return types.GenerateContentConfig(
            system_instruction=system,
            tools=[types.Tool(function_declarations=declarations)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=temperature,
            thinking_config=thinking,
        )

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        """Run one turn, mapping SDK failures onto our error types."""
        start = time.monotonic()
        try:
            response = await self._client.aio.models.generate_content(
                model=self.model, contents=history, config=self._config(system, tools)
            )
        except errors.APIError as exc:
            raise _map_error(exc) from exc
        except (httpx.TransportError, TimeoutError) as exc:
            raise TransientLLMError(f"{type(exc).__name__}: {exc}") from exc
        return self._to_turn(response, int((time.monotonic() - start) * 1000))

    def _to_turn(self, response: types.GenerateContentResponse, latency_ms: int) -> LLMTurn:
        candidate = response.candidates[0] if response.candidates else None
        content = candidate.content if candidate else None
        if content is None or not content.parts:
            # Safety blocks and MALFORMED_FUNCTION_CALL come back with no content.
            reason = candidate.finish_reason if candidate else "no candidates"
            raise TransientLLMError(f"empty response: {reason}")
        calls = [
            ToolCall(id=c.id or f"{LOCAL_ID_PREFIX}{i}", name=c.name or "", args=dict(c.args or {}))
            for i, c in enumerate(p.function_call for p in content.parts if p.function_call)
        ]
        text = "".join(p.text for p in content.parts if p.text and not p.thought) or None
        usage = response.usage_metadata
        return LLMTurn(
            text=text,
            tool_calls=calls,
            model=self.model,
            tokens_in=(usage and usage.prompt_token_count) or 0,
            tokens_out=(usage and usage.candidates_token_count) or 0,
            tokens_thinking=(usage and usage.thoughts_token_count) or 0,
            latency_ms=latency_ms,
            raw=content,
        )


def _map_error(exc: errors.APIError) -> LLMError:
    message = f"{exc.code} {exc.status}: {exc.message}"[:500]
    if exc.code == 429 or exc.status == "RESOURCE_EXHAUSTED":
        return RateLimitedError(message, retry_after=_retry_after(exc))
    if exc.code == 408 or exc.code >= 500:
        return TransientLLMError(message)
    return BadRequestLLMError(message)


def _retry_after(exc: errors.APIError) -> float | None:
    """Seconds to wait, from the Retry-After header or google.rpc.RetryInfo ("17s")."""
    headers = getattr(exc.response, "headers", None) or {}
    if (header := headers.get("retry-after")) and str(header).isdigit():
        return float(header)
    details = exc.details.get("error", {}) if isinstance(exc.details, dict) else {}
    for item in details.get("details") or []:
        delay = str(item.get("retryDelay", "")) if isinstance(item, dict) else ""
        if match := re.fullmatch(r"(\d+(?:\.\d+)?)s", delay):
            return float(match.group(1))
    return None
