"""The investigation loop: alert in, Diagnosis or escalation out (F5)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import update

from app import metrics
from app.actions.flow import Flow
from app.agent.budgets import Budgets
from app.agent.context import (
    TargetNotFound,
    alert_context,
    build_first_message,
    load_prompt,
    resolve_deployment,
)
from app.agent.schemas import Diagnosis, ProposedAction
from app.config import Settings
from app.db.enums import ActionTool, EscalationReason, IncidentStatus, StepKind
from app.db.models import Incident
from app.db.session import Sessions
from app.db.transitions import add_step, transition
from app.llm.base import (
    DailyCapReached,
    FailedAttempt,
    LLMClient,
    LLMTurn,
    LLMUnavailable,
    ToolCall,
    ToolSpec,
)
from app.logging import get_logger
from app.redact import redact, redact_obj
from app.tools.k8s_read import ClusterReader, K8sError
from app.tools.registry import ToolRegistry, flatten_schema, result_json

log = get_logger(__name__)

SUBMIT = "submit_diagnosis"
SUBMIT_SPEC = ToolSpec(
    SUBMIT,
    "Finish the investigation with your diagnosis. Call exactly once.",
    flatten_schema(Diagnosis),
)
NUDGE = "Call a tool or submit_diagnosis."
FORCE_FINAL = (
    "Budget reached. Call submit_diagnosis now with the evidence you have. "
    "Use category 'unknown' and confidence ≤ 0.4 if unsure."
)
MAX_PARALLEL_TOOLS = 4


@dataclass
class _Run:
    """Mutable state of one investigation."""

    incident_id: uuid.UUID
    namespace: str
    budgets: Budgets
    history: list[Any]
    seen: set[str] = field(default_factory=set)
    nudged: bool = False
    repaired: bool = False
    force_final: bool = False


class Investigator:
    """Runs investigations. Holds no per-incident state."""

    def __init__(
        self,
        sessions: Sessions,
        settings: Settings,
        llm: LLMClient,
        tools: ToolRegistry,
        cluster: ClusterReader,
        flow: Flow,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._llm = llm
        self._tools = tools
        self._cluster = cluster
        self._flow = flow
        self._clock = clock
        self._system = load_prompt("system.md")
        self._repair = load_prompt("repair.md").strip()

    async def investigate(self, incident_id: uuid.UUID) -> None:
        """Investigate one incident that the caller has moved to `investigating`."""
        async with self._sessions() as session:
            incident = await session.get_one(Incident, incident_id)
        alert = alert_context(incident)
        try:
            alert.deployment = await resolve_deployment(alert, self._cluster)
        except TargetNotFound:
            await self._flow.escalate(incident_id, EscalationReason.TARGET_NOT_FOUND)
            return
        if alert.deployment != incident.deployment:
            async with self._sessions() as session:
                await session.execute(
                    update(Incident)
                    .where(Incident.id == incident_id)
                    .values(deployment=alert.deployment)
                )
                await session.commit()

        seen_revision = await self._revision(alert.namespace, alert.deployment)
        first = await build_first_message(alert, self._cluster)
        run = _Run(
            incident_id=incident_id,
            namespace=alert.namespace,
            budgets=Budgets.from_settings(self._settings, self._clock),
            history=[self._llm.user_message(first)],
        )
        try:
            diagnosis = await self._loop(run)
        except DailyCapReached:
            await self._flow.escalate(incident_id, EscalationReason.LLM_DAILY_CAP)
            return
        except LLMUnavailable as exc:
            await self._record_failures(incident_id, exc.failed_attempts)
            await self._flow.escalate(incident_id, EscalationReason.LLM_UNAVAILABLE)
            return
        if isinstance(diagnosis, EscalationReason):
            await self._flow.escalate(incident_id, diagnosis)
            return
        diagnosis = await self._save(run, alert.deployment, diagnosis)
        await self._flow.decide_and_act(incident_id, diagnosis, seen_revision)

    async def _revision(self, namespace: str, deployment: str | None) -> int | None:
        """The target's revision before the model looks at anything."""
        if deployment is None:
            return None
        try:
            state = await self._cluster.deployment_state(namespace, deployment)
        except K8sError:
            return None
        return state[1] if state else None

    # ── the loop ──

    async def _loop(self, run: _Run) -> Diagnosis | EscalationReason:
        while True:
            if (which := run.budgets.exhausted()) and not run.force_final:
                log.info("budget_exhausted", budget=which)
                run.history.append(self._llm.user_message(FORCE_FINAL))
                run.force_final = True
            turn = await self._llm.generate(
                system=self._system,
                history=run.history,
                tools=[SUBMIT_SPEC] if run.force_final else [*self._tools.specs, SUBMIT_SPEC],
            )
            await self._record_turn(run, turn)
            run.history.append(turn.raw)

            submissions = [_parse_diagnosis(c) for c in turn.tool_calls if c.name == SUBMIT]
            if valid := next((s for s in submissions if isinstance(s, Diagnosis)), None):
                return valid
            if run.force_final:
                return EscalationReason.BUDGET_EXHAUSTED
            if not turn.tool_calls:
                if run.nudged:
                    return EscalationReason.NO_DIAGNOSIS
                run.nudged = True
                run.history.append(self._llm.user_message(NUDGE))
                continue
            if submissions:
                if run.repaired:
                    return EscalationReason.INVALID_DIAGNOSIS
                run.repaired = True

            results = await self._run_tools(run, turn.tool_calls)
            run.history.append(
                self._llm.tool_results_message(list(zip(turn.tool_calls, results, strict=True)))
            )

    async def _run_tools(self, run: _Run, calls: Sequence[ToolCall]) -> list[dict[str, Any]]:
        """Answer every call of a turn, running the real ones concurrently, results in order."""
        gate = asyncio.Semaphore(MAX_PARALLEL_TOOLS)

        async def execute(call: ToolCall) -> tuple[dict[str, Any], int]:
            async with gate:
                start = time.monotonic()
                result = await self._tools.run(call.name, call.args)
                return result, int((time.monotonic() - start) * 1000)

        async def fixed(error: str) -> tuple[dict[str, Any], int]:
            return {"ok": False, "error": error}, 0

        jobs = []
        for call in calls:
            if call.name == SUBMIT:
                error = _parse_diagnosis(call)
                jobs.append(fixed(self._repair.replace("{error}", str(error)[:1500])))
                continue
            key = f"{call.name}:{json.dumps(call.args, sort_keys=True, default=str)}"
            if run.budgets.steps_left == 0:
                jobs.append(fixed("step budget reached; not executed"))
                continue
            run.budgets.steps += 1
            if key in run.seen:
                jobs.append(fixed("duplicate call; you already have this result"))
                continue
            run.seen.add(key)
            jobs.append(execute(call))
        outcomes = await asyncio.gather(*jobs)

        async with self._sessions() as session:
            for call, (result, latency_ms) in zip(calls, outcomes, strict=True):
                await add_step(
                    session,
                    run.incident_id,
                    StepKind.TOOL_CALL,
                    tool=call.name[:100],
                    args=redact_obj(call.args),
                    result_excerpt=redact(result_json(result)),
                    ok=bool(result.get("ok")),
                    latency_ms=latency_ms,
                )
            await session.commit()
        return [result for result, _ in outcomes]

    # ── persistence ──

    async def _record_turn(self, run: _Run, turn: LLMTurn) -> None:
        run.budgets.tokens += turn.total_tokens
        await self._record_failures(run.incident_id, turn.failed_attempts)
        wants = ", ".join(c.name for c in turn.tool_calls)
        async with self._sessions() as session:
            await add_step(
                session,
                run.incident_id,
                StepKind.LLM_CALL,
                tool=turn.model,
                model=turn.model,
                result_excerpt=redact(f"calls: {wants}" if wants else f"text: {turn.text or ''}"),
                latency_ms=turn.latency_ms,
                tokens_in=turn.tokens_in,
                tokens_out=turn.tokens_out,
                tokens_thinking=turn.tokens_thinking,
            )
            await _add_usage(session, run.incident_id, calls=1, tokens=turn.total_tokens)
            await session.commit()

    async def _record_failures(
        self, incident_id: uuid.UUID, attempts: Sequence[FailedAttempt]
    ) -> None:
        """Failed requests are part of the trace too."""
        if not attempts:
            return
        async with self._sessions() as session:
            for a in attempts:
                await add_step(
                    session,
                    incident_id,
                    StepKind.LLM_CALL,
                    tool=a.model,
                    model=a.model,
                    result_excerpt=redact(a.error),
                    ok=False,
                    latency_ms=a.latency_ms,
                )
            await _add_usage(session, incident_id, calls=sum(a.sent for a in attempts), tokens=0)
            await session.commit()

    async def _save(self, run: _Run, target: str | None, diagnosis: Diagnosis) -> Diagnosis:
        """Drop out-of-scope actions, persist the diagnosis, move to `diagnosed`."""
        kept: list[ProposedAction] = []
        dropped: list[ProposedAction] = []
        for action in diagnosis.proposed_actions:
            ok = await self._in_scope(action, run.namespace, target)
            (kept if ok else dropped).append(action)
        # model_copy skips validation on purpose: "[REDACTED]" may push a string past max_length.
        diagnosis = diagnosis.model_copy(
            update={
                "root_cause": redact(diagnosis.root_cause),
                "evidence": [redact(e) for e in diagnosis.evidence],
                "summary": redact(diagnosis.summary),
                "proposed_actions": [
                    a.model_copy(update={"rationale": redact(a.rationale)}) for a in kept
                ],
            }
        )

        async with self._sessions() as session:
            incident = await session.get_one(Incident, run.incident_id)
            for action in dropped:
                await add_step(
                    session,
                    run.incident_id,
                    StepKind.NOTE,
                    tool=action.tool.value,
                    result_excerpt=f"dropped action targeting {action.namespace}/"
                    f"{action.deployment}: outside incident scope",
                )
            await transition(
                session,
                incident,
                IncidentStatus.DIAGNOSED,
                category=diagnosis.category.value,
                root_cause=diagnosis.root_cause,
                confidence=diagnosis.confidence,
                evidence=diagnosis.evidence,
                summary=diagnosis.summary,
            )
            await session.commit()
            metrics.diagnosis_seconds.observe(
                (datetime.now(UTC) - incident.received_at).total_seconds()
            )
        return diagnosis

    async def _in_scope(self, action: ProposedAction, namespace: str, target: str | None) -> bool:
        """Same namespace and an existing deployment; other deployments only for `scale`."""
        if action.namespace != namespace:
            return False
        if target and action.deployment != target and action.tool is not ActionTool.SCALE:
            return False
        try:
            return await self._cluster.deployment_exists(namespace, action.deployment)
        except K8sError:
            return False


def _parse_diagnosis(call: ToolCall) -> Diagnosis | str:
    """The diagnosis, or a message describing what is wrong with it."""
    try:
        return Diagnosis.model_validate(call.args)
    except ValidationError as exc:
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())


async def _add_usage(session: Any, incident_id: uuid.UUID, calls: int, tokens: int) -> None:
    await session.execute(
        update(Incident)
        .where(Incident.id == incident_id)
        .values(
            total_llm_calls=Incident.total_llm_calls + calls,
            total_tokens=Incident.total_tokens + tokens,
        )
    )
