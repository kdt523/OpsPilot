"""FastAPI application: webhook, REST API, health."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException

from app.api import actions, evals, health, incidents, runbooks, webhooks
from app.api.deps import ApiError
from app.config import Settings, get_settings
from app.db.session import Sessions, is_unavailable, make_engine, make_sessions
from app.embeddings import make_embedder
from app.logging import configure_logging, get_logger
from app.queue import make_redis
from app.tools.runbooks import KnowledgeBase

log = get_logger(__name__)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


async def _api_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return JSONResponse(exc.body, status_code=exc.status)


async def _invalid(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    first = exc.errors()[0]
    where = ".".join(map(str, first["loc"]))
    return _error(422, "validation_error", f"{where}: {first['msg']}")


async def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    code = "not_found" if exc.status_code == 404 else "validation_error"
    return _error(exc.status_code, code, str(exc.detail))


async def _unavailable(request: Request, exc: Exception) -> JSONResponse:
    """Postgres or Redis is down. Alertmanager retries on 503."""
    if not isinstance(exc, RedisError) and not is_unavailable(exc):
        return await _internal(request, exc)
    log.error("dependency_unavailable", path=request.url.path, error=type(exc).__name__)
    return _error(503, "unavailable", "a backing service is unavailable")


async def _internal(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_error", path=request.url.path, exc_info=exc)
    return _error(500, "internal", "internal error")


def create_app(
    settings: Settings | None = None, sessions: Sessions | None = None, redis: Any = None
) -> FastAPI:
    """Build the app. Tests inject `sessions` and `redis`; nothing connects until first use."""
    settings = settings or get_settings()
    engine = None
    if sessions is None:
        engine = make_engine(settings)
        sessions = make_sessions(engine)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        yield
        if engine is not None:
            await engine.dispose()

    app = FastAPI(
        title="OpsPilot",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.dev_mode else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.dev_mode else None,
    )
    app.state.settings = settings
    app.state.sessions = sessions
    app.state.redis = redis if redis is not None else make_redis(settings)
    app.state.knowledge = KnowledgeBase(
        sessions, make_embedder(settings), Path(settings.runbooks_dir)
    )
    if settings.dev_mode:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173"],
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(HTTPException, _http_error)
    for unavailable in (DBAPIError, PoolTimeout, RedisError, OSError):
        app.add_exception_handler(unavailable, _unavailable)
    app.add_exception_handler(Exception, _internal)
    app.include_router(health.router)
    app.include_router(webhooks.router)
    app.include_router(incidents.router)
    app.include_router(actions.router)
    app.include_router(runbooks.router)
    app.include_router(evals.router)
    return app


app = create_app()
