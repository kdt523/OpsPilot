"""Shared API plumbing: app state access and the error shape (DATA_MODEL 6.6)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request

from app.config import Settings
from app.db.session import Sessions


class ApiError(Exception):
    """Rendered as `{"error": {"code", "message", ...}}`."""

    def __init__(self, status: int, code: str, message: str, **extra: str) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": {"code": code, "message": message, **extra}}


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _sessions(request: Request) -> Sessions:
    sessions: Sessions = request.app.state.sessions
    return sessions


def _redis(request: Request) -> Any:
    return request.app.state.redis


SettingsDep = Annotated[Settings, Depends(_settings)]
SessionsDep = Annotated[Sessions, Depends(_sessions)]
RedisDep = Annotated[Any, Depends(_redis)]
