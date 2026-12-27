"""Application settings. The only place environment variables are read (OPSPILOT_* prefix)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration (SPEC section 6.3)."""

    model_config = SettingsConfigDict(env_prefix="OPSPILOT_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://opspilot:opspilot@postgres:5432/opspilot"
    redis_url: str = "redis://redis:6379/0"

    gemini_api_key: str = ""
    # SPEC pinned the 2.5 models; gemini-2.5-flash was retired 2026-12-01 (docs/adr/006).
    llm_primary_model: str = "gemini-3.6-flash"
    llm_fallback_model: str = "gemini-3.5-flash-lite"
    llm_rpm: int = 5  # free tier of gemini-3.6-flash
    llm_daily_cap: int = 200
    llm_thinking_level: Literal["minimal", "low", "medium", "high"] = "low"  # Gemini 3+
    llm_thinking_budget: int = 1024  # Gemini 2.5 only
    llm_temperature: float = 0.2  # Gemini 2.5 only
    llm_mode: Literal["live", "record", "replay"] = "live"
    llm_cassette: str = "tests/cassettes/default.json"  # used by record/replay

    max_steps: int = 12
    max_tokens: int = 60000
    max_seconds: int = 120
    confidence_threshold: float = Field(default=0.6, ge=0, le=1)

    webhook_token: str = ""
    prometheus_url: str = "http://kube-prometheus-stack-prometheus.monitoring.svc:9090"
    probe_url: str = "http://opspilot-probe.opspilot.svc:8080"
    target_namespaces: str = "demo"

    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_channel: str = "#incidents"
    github_token: str = ""
    github_repo: str = "kdt523/opspilot"

    # Optional tracing (app/tracing.py). Content means tool output and arguments, redacted.
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_project_id: str = ""
    langfuse_secret_key: str = ""
    langfuse_log_content: bool = False

    auto_approve: bool = False
    ablation: Literal["none", "no_rag"] = "none"  # eval only: leave out search_runbooks
    verify_seconds: int = 180
    public_url: str = "http://localhost:8080"
    runbooks_dir: str = "/runbooks"
    embedding_cache: str = ""  # directory holding the fastembed model; baked into the image
    dev_mode: bool = False  # serves /api/docs and allows the Vite dev origin

    @property
    def target_namespace_list(self) -> list[str]:
        """Comma-separated OPSPILOT_TARGET_NAMESPACES as a list."""
        return [n.strip() for n in self.target_namespaces.split(",") if n.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor."""
    return Settings()
