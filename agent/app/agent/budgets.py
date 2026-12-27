"""Hard limits on one investigation: tool steps, tokens and wall clock (F5)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.config import Settings


@dataclass
class Budgets:
    """Counts usage and says when to stop."""

    max_steps: int
    max_tokens: int
    max_seconds: float
    clock: Callable[[], float] = time.monotonic
    steps: int = 0
    tokens: int = 0
    started: float = field(init=False)

    def __post_init__(self) -> None:
        self.started = self.clock()

    @classmethod
    def from_settings(cls, s: Settings, clock: Callable[[], float] = time.monotonic) -> Budgets:
        """Budgets from OPSPILOT_MAX_*."""
        return cls(s.max_steps, s.max_tokens, s.max_seconds, clock)

    @property
    def steps_left(self) -> int:
        """Tool executions still allowed."""
        return max(0, self.max_steps - self.steps)

    def exhausted(self) -> str | None:
        """Name of the first exhausted budget, or None."""
        if self.steps >= self.max_steps:
            return "steps"
        if self.tokens >= self.max_tokens:
            return "tokens"
        if self.clock() - self.started >= self.max_seconds:
            return "seconds"
        return None
