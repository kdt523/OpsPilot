"""Liveness, readiness and Prometheus metrics."""

from __future__ import annotations

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from app.api.deps import RedisDep, SessionsDep

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, bool]:
    """The process is up."""
    return {"ok": True}


@router.get("/readyz")
async def readyz(sessions: SessionsDep, redis: RedisDep) -> dict[str, bool]:
    """Postgres and Redis both answer; otherwise the exception handlers return 503."""
    async with sessions() as session:
        await session.execute(text("SELECT 1"))
    await redis.ping()
    return {"ok": True}


@router.get("/metrics")
async def metrics() -> Response:
    """Prometheus exposition (ClusterIP only)."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
