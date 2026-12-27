"""Runbook reindex and search endpoints (F10)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from app.tools.runbooks import KnowledgeBase

router = APIRouter(prefix="/api/runbooks")


def _knowledge(request: Request) -> KnowledgeBase:
    knowledge: KnowledgeBase = request.app.state.knowledge
    return knowledge


@router.post("/reindex")
async def reindex(request: Request) -> dict[str, int]:
    """Re-read the runbooks and embed the chunks that changed."""
    return await _knowledge(request).reindex()


@router.get("/search")
async def search(
    request: Request,
    q: Annotated[str, Query(min_length=3, max_length=300)],
    k: Annotated[int, Query(ge=1, le=5)] = 3,
) -> dict[str, list[dict[str, Any]]]:
    """The same search the agent uses."""
    return {"results": await _knowledge(request).search(q, k)}
