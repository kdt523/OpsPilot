"""Provider-neutral LLM types: the client protocol, turns, tool specs and errors (F6)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

LOCAL_ID_PREFIX = "local-"  # marks ids we made up because the SDK gave none


@dataclass(frozen=True)
class ToolCall:
    """A function call requested by the model."""

    id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolSpec:
    """A tool offered to the model; `parameters` is an already-flattened JSON schema."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class FailedAttempt:
    """A request that did not produce a turn; kept so the trace shows retries and failovers."""

    model: str
    error: str
    latency_ms: int
    sent: bool = True  # False: stopped by our own limiter or breaker, no request was made


@dataclass
class LLMTurn:
    """One model response."""

    text: str | None
    tool_calls: list[ToolCall]
    model: str
    tokens_in: int
    tokens_out: int
    tokens_thinking: int
    latency_ms: int
    raw: Any  # provider content object, appended back into history verbatim
    failed_attempts: list[FailedAttempt] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        """Prompt + output + thinking tokens."""
        return self.tokens_in + self.tokens_out + self.tokens_thinking


class LLMClient(Protocol):
    """What the agent loop needs from a model."""

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        """Run one model turn."""
        ...

    def user_message(self, text: str) -> Any:
        """A user text message in the provider's history format."""
        ...

    def tool_results_message(self, results: Sequence[tuple[ToolCall, dict[str, Any]]]) -> Any:
        """All results of one turn as a single message.

        Gemini rejects a history where a turn's function responses are split across messages.
        """
        ...


class ModelClient(LLMClient, Protocol):
    """An LLMClient bound to one named model."""

    model: str


class LLMError(Exception):
    """Base class for everything the LLM layer raises."""

    outcome = "error"


class RateLimitedError(LLMError):
    """HTTP 429 / RESOURCE_EXHAUSTED, or our own limiter would wait too long."""

    outcome = "rate_limited"

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TransientLLMError(LLMError):
    """5xx, timeouts, connection errors and empty responses; worth retrying."""


class BadRequestLLMError(LLMError):
    """4xx other than 429; retrying the same request cannot help."""


class DailyCapReached(LLMError):
    """OPSPILOT_LLM_DAILY_CAP requests were already made today (UTC)."""


class LLMUnavailable(LLMError):
    """Every model failed after retries."""

    def __init__(self, message: str, failed_attempts: list[FailedAttempt]) -> None:
        super().__init__(message)
        self.failed_attempts = failed_attempts
