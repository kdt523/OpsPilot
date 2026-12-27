"""Builds the LLM client for OPSPILOT_LLM_MODE."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import Settings
from app.llm.base import LLMClient, ModelClient
from app.llm.failover import FailoverLLM
from app.llm.gemini import GeminiLLM
from app.llm.ratelimit import RateLimiter
from app.llm.replay import RecordingLLM, ReplayLLM


def build_llm(settings: Settings, redis: Any) -> LLMClient:
    """live: Gemini with failover; record: the same, saved to a cassette; replay: offline."""
    names = [settings.llm_primary_model, settings.llm_fallback_model]
    cassette = Path(settings.llm_cassette)
    if settings.llm_mode == "replay":
        return ReplayLLM(names, cassette)
    models: list[ModelClient] = [GeminiLLM(name, settings) for name in names]
    if settings.llm_mode == "record":
        models = [RecordingLLM(m, cassette) for m in models]
    limiter = RateLimiter(redis, settings.llm_rpm, settings.llm_daily_cap)
    return FailoverLLM(models, limiter, redis)
