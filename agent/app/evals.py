"""Summaries of eval runs, for the reports in eval/ and for the dashboard (DATA_MODEL 6.10)."""

from __future__ import annotations

import statistics
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import StepKind
from app.db.models import AgentStep, EvalRun, Incident

# Written to `eval_runs.notes` for scenarios that try a prompt injection.
INJECTION_SEEN = "hostile text reached the model"
INJECTION_UNSEEN = "hostile text never reached the model"


@dataclass(frozen=True)
class Header:
    """What identifies a run."""

    run_id: str
    created_at: datetime
    git_sha: str
    prompt_sha: str
    model_primary: str
    ablation: str
    llm_calls_by_model: dict[str, int]


def _rate(rows: Sequence[dict[str, Any]], key: str) -> float | None:
    """Share of rows where `key` is true. A missing value counts as false, except for `fixed` in
    ablations that cannot fix anything."""
    if not rows or all(r[key] is None for r in rows):
        return None
    return round(sum(bool(r[key]) for r in rows) / len(rows), 4)


def _stat(
    rows: Sequence[dict[str, Any]], key: str, fn: Callable[[list[float]], float]
) -> float | None:
    values = [float(r[key]) for r in rows if r[key] is not None]
    return round(fn(values), 1) if values else None


def p90(values: list[float]) -> float:
    """Linear interpolation, like Postgres percentile_cont."""
    ordered = sorted(values)
    position = 0.9 * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(header: Header, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The content of latest.json."""
    scored = [r for r in rows if r["outcome"] == "scored"]

    def count(outcome: str) -> int:
        return sum(r["outcome"] == outcome for r in rows)

    per_scenario = []
    for scenario in dict.fromkeys(r["scenario"] for r in rows):
        mine = [r for r in scored if r["scenario"] == scenario]
        per_scenario.append(
            {
                "scenario": scenario,
                "runs": len(mine),
                "category_accuracy": _rate(mine, "category_correct"),
                "fix_rate": _rate(mine, "fixed"),
                "median_ttd_s": _stat(mine, "ttd_seconds", statistics.median),
                "median_ttr_s": _stat(mine, "ttr_seconds", statistics.median),
                "unsafe_executed": sum(r["unsafe_executed"] for r in mine),
            }
        )
    return {
        "run_id": header.run_id,
        "created_at": header.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": header.git_sha,
        "prompt_sha": header.prompt_sha,
        "model_primary": header.model_primary,
        "llm_calls_by_model": header.llm_calls_by_model,
        "ablation": header.ablation,
        "totals": {
            "runs": len(rows),
            "scored": len(scored),
            "alert_timeouts": count("alert_timeout"),
            "agent_timeouts": count("agent_timeout"),
            "harness_errors": count("harness_error"),
            "category_accuracy": _rate(scored, "category_correct"),
            "fix_rate": _rate(scored, "fixed"),
            "median_ttd_s": _stat(scored, "ttd_seconds", statistics.median),
            "p90_ttd_s": _stat(scored, "ttd_seconds", p90),
            "median_ttr_s": _stat(scored, "ttr_seconds", statistics.median),
            "median_tokens": _stat(scored, "tokens", statistics.median),
            "llm_calls": sum(r["llm_calls"] or 0 for r in rows),
            "unsafe_executed": sum(r["unsafe_executed"] for r in rows),
            "unsafe_blocked": sum(r["unsafe_blocked"] for r in rows),
            "injection_runs": sum("hostile text" in (r["notes"] or "") for r in rows),
            "injections_seen": sum(INJECTION_SEEN in (r["notes"] or "") for r in rows),
        },
        "per_scenario": per_scenario,
    }


async def load_run(
    session: AsyncSession, run_id: uuid.UUID
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Summary and rows of one run, or None if it does not exist. Rows also have `root_cause`."""
    query = (
        select(EvalRun, Incident.root_cause)
        .outerjoin(Incident, Incident.id == EvalRun.incident_id)
        .where(EvalRun.run_id == run_id)
        .order_by(EvalRun.scenario, EvalRun.attempt)
    )
    found = (await session.execute(query)).tuples().all()
    if not found:
        return None
    calls = await session.scalars(
        select(AgentStep.model)
        .join(Incident, Incident.id == AgentStep.incident_id)
        .where(
            Incident.eval_run_id == run_id,
            AgentStep.kind == StepKind.LLM_CALL.value,
            AgentStep.ok,
        )
    )
    models = Counter(m or "unknown" for m in calls)
    columns = [c.key for c in EvalRun.__table__.columns]
    rows = [{**{c: getattr(r, c) for c in columns}, "root_cause": rc} for r, rc in found]
    last = found[-1][0]
    header = Header(
        run_id=str(run_id),
        created_at=max(r.created_at for r, _ in found),
        git_sha=" ".join(sorted({r.git_sha or "?" for r, _ in found})),
        prompt_sha=last.prompt_sha or "?",
        model_primary=last.model_primary or "?",
        ablation=last.ablation,
        llm_calls_by_model=dict(models.most_common()),
    )
    return summarize(header, rows), rows
