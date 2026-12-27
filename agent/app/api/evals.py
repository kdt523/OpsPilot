"""Eval results for the dashboard (F20)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, select

from app.api.deps import ApiError, SessionsDep
from app.api.schemas import EvalAttempt, EvalDetail, EvalRunSummary
from app.db.models import EvalRun
from app.evals import load_run

router = APIRouter(prefix="/api/evals")


@router.get("")
async def list_evals(sessions: SessionsDep) -> list[EvalRunSummary]:
    """The 50 newest runs."""
    newest = (
        select(EvalRun.run_id)
        .group_by(EvalRun.run_id)
        .order_by(func.max(EvalRun.created_at).desc())
        .limit(50)
    )
    async with sessions() as session:
        loaded = [await load_run(session, i) for i in list(await session.scalars(newest))]
    return [_row(run[0]) for run in loaded if run]


def _row(summary: dict[str, Any]) -> EvalRunSummary:
    return EvalRunSummary.model_validate({**summary, **summary["totals"]})


@router.get("/{run_id}")
async def get_eval(run_id: uuid.UUID, sessions: SessionsDep) -> EvalDetail:
    """The content of latest.json for one run, plus its attempts."""
    async with sessions() as session:
        run = await load_run(session, run_id)
    if run is None:
        raise ApiError(404, "not_found", f"eval run {run_id} not found")
    summary, rows = run
    return EvalDetail(**summary, attempts=[EvalAttempt.model_validate(r) for r in rows])
