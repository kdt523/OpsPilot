"""What happens after a diagnosis (F12): policy, approvals, execution, verification, report.

This is the only module that may call the executor, and it only runs actions whose status is
`approved`, which nothing but the policy engine or a human decision can set.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.actions.executor import ExecResult, Executor
from app.actions.policy import (
    ActionRequest,
    Decision,
    Facts,
    PolicyConfig,
    PolicyEngine,
    rollback_target,
)
from app.actions.verify import AlertRef, Verifier
from app.agent.schemas import Diagnosis, ProposedAction
from app.config import Settings
from app.db.enums import (
    TERMINAL_STATUSES,
    ActionStatus,
    ActionTool,
    Category,
    EscalationReason,
    IncidentSource,
    IncidentStatus,
    Risk,
    StepKind,
)
from app.db.models import Action, AgentStep, Incident, utcnow
from app.db.session import Sessions
from app.db.transitions import add_step, transition
from app.integrations.github import (
    GitHubIssues,
    issue_body,
    issue_labels,
    issue_title,
    make_github,
)
from app.integrations.slack import SlackNotifier, make_slack
from app.logging import get_logger
from app.redact import redact
from app.tools.k8s_read import ClusterReader
from app.tools.registry import result_json
from app.tracing import Tracer, make_tracer

log = get_logger(__name__)

POLICY = "policy"
EVAL_AUTO = "eval-auto"
CHECK_ONLY = "check_only"  # in Action.args: verify, but do not touch the cluster


class ClusterFacts(Protocol):
    """The cluster reads the policy decision needs."""

    async def deployment_state(self, namespace: str, name: str) -> tuple[int, int] | None: ...

    async def older_revisions(self, namespace: str, name: str) -> tuple[datetime, set[int]]: ...


class Flow:
    """Moves incidents from `diagnosed` to a terminal status."""

    def __init__(
        self,
        sessions: Sessions,
        settings: Settings,
        policy: PolicyEngine,
        cluster: ClusterFacts,
        executor: Executor,
        verifier: Verifier,
        slack: SlackNotifier | None = None,
        github: GitHubIssues | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._policy = policy
        self._cluster = cluster
        self._executor = executor
        self._verifier = verifier
        self._slack = slack
        self._github = github
        self._tracer = tracer

    # ── entry points ──

    async def escalate(
        self, incident_id: uuid.UUID, reason: EscalationReason, detail: str | None = None
    ) -> bool:
        """Hand the incident to a human. False if it had already reached a terminal status."""
        text = f"{reason}:{detail}" if detail else reason.value
        async with self._sessions() as session:
            incident = await _locked(session, incident_id)
            if IncidentStatus(incident.status) in TERMINAL_STATUSES:
                return False
            await transition(session, incident, IncidentStatus.ESCALATED, escalation_reason=text)
            await session.commit()
        log.info("escalated", incident_id=str(incident_id), reason=text)
        await self._report(incident_id)
        return True

    async def decide_and_act(
        self, incident_id: uuid.UUID, diagnosis: Diagnosis, seen_revision: int | None = None
    ) -> None:
        """Route a saved diagnosis (incident status is `diagnosed`).

        `seen_revision` is the revision of the target when the investigation started. A rollback
        is relative to it, so it must not run if somebody changed the deployment since.
        """
        if diagnosis.confidence < self._settings.confidence_threshold:
            await self.escalate(incident_id, EscalationReason.LOW_CONFIDENCE)
            return
        if diagnosis.category is Category.UNKNOWN:
            await self.escalate(incident_id, EscalationReason.UNKNOWN_CATEGORY)
            return
        if not diagnosis.proposed_actions:
            await self.escalate(incident_id, EscalationReason.NO_ACTIONS_PROPOSED)
            return

        judged = [(p, await self._facts(p)) for p in diagnosis.proposed_actions]
        async with self._sessions() as session:
            incident = await session.get_one(Incident, incident_id)
            actions = [
                await self._judge(session, incident, seq, proposed, facts, seen_revision)
                for seq, (proposed, facts) in enumerate(judged, start=1)
            ]
            statuses = {a.status for a in actions}
            waiting = ActionStatus.AWAITING_APPROVAL.value in statuses
            if waiting:
                await transition(session, incident, IncidentStatus.AWAITING_APPROVAL)
            await session.commit()

        if statuses == {ActionStatus.BLOCKED.value}:
            await self.escalate(incident_id, EscalationReason.NO_ACTIONS_PROPOSED, "all_blocked")
        elif waiting:  # all-or-wait: nothing runs until every decision is in
            await self._ask(incident_id)
        else:
            await self._execute(incident_id, IncidentStatus.DIAGNOSED)

    async def on_decision(self, action_id: uuid.UUID) -> None:
        """A human decided. Runs the actions once nothing is waiting any more."""
        async with self._sessions() as session:
            action = await session.get(Action, action_id)
        if action is None:
            log.warning("decision_for_unknown_action", action_id=str(action_id))
            return
        if not (action.decided_by or "").startswith("slack:"):  # the bot updates its own clicks
            await self._mark_message(action)
        await self.resume(action.incident_id)

    async def resume(self, incident_id: uuid.UUID, verifying: bool = False) -> None:
        """Continue an incident from what the database says. Safe to call repeatedly.

        With `verifying`, also restart a verification whose worker died. It only reads.
        """
        async with self._sessions() as session:
            incident = await session.get(Incident, incident_id)
            actions = await _actions(session, incident_id)
        if incident is None:
            return
        if verifying and incident.status == IncidentStatus.VERIFYING:
            await self._verify(incident_id)
            return
        if incident.status != IncidentStatus.AWAITING_APPROVAL:
            return
        statuses = {a.status for a in actions}
        if ActionStatus.REJECTED.value in statuses:
            await self._withdraw(incident_id)
            await self.escalate(incident_id, EscalationReason.REJECTED_BY_HUMAN)
        elif ActionStatus.EXPIRED.value in statuses:
            await self.escalate(incident_id, EscalationReason.APPROVAL_TIMEOUT)
        elif ActionStatus.AWAITING_APPROVAL.value not in statuses:
            await self._execute(incident_id, IncidentStatus.AWAITING_APPROVAL)

    async def on_expired(self, action: Action) -> None:
        """Housekeeping expired this approval."""
        await self._mark_message(action)
        await self.escalate(action.incident_id, EscalationReason.APPROVAL_TIMEOUT)

    # ── policy ──

    async def _facts(self, proposed: ProposedAction) -> Facts:
        state = await self._cluster.deployment_state(proposed.namespace, proposed.deployment)
        if state is None:
            return Facts(deployment_exists=False)
        facts = Facts(True, current_replicas=state[0], current_revision=state[1])
        if proposed.tool is not ActionTool.ROLLOUT_UNDO:
            return facts
        created, older = await self._cluster.older_revisions(
            proposed.namespace, proposed.deployment
        )
        return replace(
            facts,
            older_revisions=frozenset(older),
            bad_revisions=await self._bad_revisions(proposed, created),
        )

    async def _bad_revisions(self, proposed: ProposedAction, since: datetime) -> frozenset[int]:
        """Revisions whose rollback resolved an incident. Numbers start again at 1 when a
        deployment is created anew, so older rollbacks do not count."""
        async with self._sessions() as session:
            results: Sequence[dict[str, Any] | None] = (
                await session.scalars(
                    select(Action.result)
                    .join(Incident, Incident.id == Action.incident_id)
                    .where(
                        Action.namespace == proposed.namespace,
                        Action.deployment == proposed.deployment,
                        Action.tool == ActionTool.ROLLOUT_UNDO.value,
                        Action.status == ActionStatus.EXECUTED.value,
                        Action.executed_at >= since,
                        Incident.status == IncidentStatus.RESOLVED.value,
                    )
                )
            ).all()
        return frozenset(
            r["from_revision"] for r in results if r and "to_revision" in r and not r.get("noop")
        )

    async def _judge(
        self,
        session: AsyncSession,
        incident: Incident,
        seq: int,
        proposed: ProposedAction,
        facts: Facts,
        seen_revision: int | None,
    ) -> Action:
        """Ask the policy engine about one action and record the answer."""
        tool = proposed.tool
        args: dict[str, Any] = dict(proposed.tool_args())
        wanted = args.get("to_revision")
        if tool is ActionTool.ROLLOUT_UNDO:
            target = rollback_target(args.pop("to_revision", None), facts)
            args |= {"to_revision": target} if target is not None else {}
        request = ActionRequest(tool.value, proposed.namespace, proposed.deployment, args)
        if recent := await self._recent_change(session, incident, proposed, facts):
            decision = Decision(Risk.AUTO, recent)
            args = {CHECK_ONLY: True}
        else:
            decision = self._policy.evaluate(request, facts)
            if wanted in facts.bad_revisions:
                reason = f"revision {wanted} was proposed, but was rolled back before as broken"
                decision = replace(decision, reason=f"{decision.reason}; {reason}")
        decided_by = None
        if decision.risk is Risk.DENIED:
            status = ActionStatus.BLOCKED
        elif decision.risk is Risk.AUTO:
            status, decided_by = ActionStatus.APPROVED, POLICY
        elif self._settings.auto_approve:
            status, decided_by = ActionStatus.APPROVED, EVAL_AUTO
        else:
            status = ActionStatus.AWAITING_APPROVAL
        if tool is ActionTool.ROLLOUT_UNDO and CHECK_ONLY not in args:
            same = proposed.deployment == incident.deployment
            seen = seen_revision if same and seen_revision else facts.current_revision
            args = {**args, "from_revision": seen}
        action = Action(
            incident_id=incident.id,
            seq=seq,
            tool=tool.value,
            namespace=proposed.namespace,
            deployment=proposed.deployment,
            args=args,
            rationale=proposed.rationale,
            risk=decision.risk.value,
            policy_reason=decision.reason,
            status=status.value,
            decided_by=decided_by,
            decided_at=utcnow() if decided_by else None,
        )
        session.add(action)
        await add_step(
            session,
            incident.id,
            StepKind.POLICY,
            tool=tool.value,
            args={"namespace": proposed.namespace, "deployment": proposed.deployment, **args},
            result_excerpt=f"{decision.risk}: {decision.reason} → {status}",
            ok=decision.risk is not Risk.DENIED,
        )
        if status is ActionStatus.BLOCKED:
            metrics.actions_total.labels(tool.value, decision.risk.value, status.value).inc()
        return action

    async def _recent_change(
        self, session: AsyncSession, incident: Incident, proposed: ProposedAction, facts: Facts
    ) -> str | None:
        """Why this action must not run: another incident has just changed the deployment.

        Late alerts of a fault arrive after its repair. The evidence still shows the fault, and
        the "previous revision" is by then the broken one. If the deployment was changed again
        since the repair, this is a new fault and needs a repair of its own.
        """
        if proposed.tool is ActionTool.SCALE:  # sets a number, so repeating it is harmless
            return None
        since = utcnow() - timedelta(minutes=self._policy.config.cooldown_minutes)
        rows = await session.scalars(
            select(Action)
            .where(
                Action.incident_id != incident.id,
                Action.namespace == proposed.namespace,
                Action.deployment == proposed.deployment,
                Action.tool != ActionTool.SCALE.value,
                Action.status == ActionStatus.EXECUTED.value,
                Action.executed_at >= since,
            )
            .order_by(Action.executed_at.desc())
        )
        for action in rows:
            result = action.result or {}
            # A restart and a rollback each create exactly one new revision.
            repaired = result.get("from_revision", facts.current_revision or 0) + 1
            if (facts.current_revision or 0) > repaired:
                continue
            if action.executed_at and not result.get("noop"):
                age = int((utcnow() - action.executed_at).total_seconds())
                return (
                    f"incident {str(action.incident_id)[:8]} changed {proposed.deployment} "
                    f"{age} s ago; only checking whether that was the fix"
                )
        return None

    # ── approvals ──

    async def _ask(self, incident_id: uuid.UUID) -> None:
        """Post one Slack message per waiting action. The dashboard works without Slack."""
        if self._slack is None:
            log.warning("slack_not_configured", incident_id=str(incident_id))
            return
        async with self._sessions() as session:
            incident = await session.get_one(Incident, incident_id)
            actions = await _actions(session, incident_id)
        for action in actions:
            if action.status != ActionStatus.AWAITING_APPROVAL:
                continue
            posted = await self._slack.ask_approval(
                incident, action, self._policy.config.approval_timeout_minutes
            )
            if posted is not None and incident.slack_thread_ts is None:
                incident.slack_channel, incident.slack_thread_ts = posted
            # Short transactions that never hold two row locks: a click can arrive at any moment.
            async with self._sessions() as session:
                if posted is None:
                    await add_step(
                        session,
                        incident_id,
                        StepKind.NOTE,
                        ok=False,
                        result_excerpt="slack message failed; approve in the dashboard",
                    )
                else:
                    await session.execute(
                        update(Action)
                        .where(Action.id == action.id)
                        .values(slack_channel=posted[0], slack_message_ts=posted[1])
                    )
                await session.commit()
        async with self._sessions() as session:
            await session.execute(
                update(Incident)
                .where(Incident.id == incident_id)
                .values(
                    slack_channel=incident.slack_channel,
                    slack_thread_ts=incident.slack_thread_ts,
                )
            )
            await session.commit()

    async def _withdraw(self, incident_id: uuid.UUID) -> None:
        """One action was rejected, so the others will not run either."""
        async with self._sessions() as session:
            withdrawn = list(
                await session.scalars(
                    update(Action)
                    .where(
                        Action.incident_id == incident_id,
                        Action.status == ActionStatus.AWAITING_APPROVAL.value,
                    )
                    .values(
                        status=ActionStatus.REJECTED.value,
                        decided_by=POLICY,
                        decided_at=utcnow(),
                        error="withdrawn: another action was rejected",
                    )
                    .returning(Action)
                )
            )
            await session.commit()
        for action in withdrawn:
            await self._mark_message(action)

    async def _mark_message(self, action: Action) -> None:
        """Replace the buttons of an approval message with the decision."""
        if self._slack is None or not action.slack_message_ts:
            return
        async with self._sessions() as session:
            incident = await session.get_one(Incident, action.incident_id)
        await self._slack.show_decision(incident, action)

    # ── execution ──

    async def _execute(self, incident_id: uuid.UUID, expected: IncidentStatus) -> None:
        """Run every approved action in order, then verify."""
        if not await self._move(incident_id, expected, IncidentStatus.REMEDIATING):
            return  # another worker got here first
        async with self._sessions() as session:
            approved = [
                a for a in await _actions(session, incident_id) if a.status == ActionStatus.APPROVED
            ]
        failed: str | None = None
        for action in approved:
            if failed is not None:
                await self._finish(action, None, "not run: an earlier action failed")
                continue
            log.info("executing", tool=action.tool, deployment=action.deployment)
            if action.args.get(CHECK_ONLY):
                result = ExecResult(True, {"noop": True, "reason": action.policy_reason})
            else:
                result = await self._executor.execute(
                    ActionTool(action.tool), action.namespace, action.deployment, action.args
                )
            await self._finish(action, result.detail or None, result.error)
            if not result.ok:
                failed = f"{action.tool}: {result.error}"
        if failed is not None:
            await self.escalate(incident_id, EscalationReason.ACTION_FAILED, failed)
        elif await self._move(incident_id, IncidentStatus.REMEDIATING, IncidentStatus.VERIFYING):
            await self._verify(incident_id)

    async def _finish(
        self, action: Action, detail: dict[str, Any] | None, error: str | None
    ) -> None:
        """Store the outcome of one action."""
        status = ActionStatus.FAILED if error else ActionStatus.EXECUTED
        async with self._sessions() as session:
            row = await session.get_one(Action, action.id)
            row.status, row.result, row.error = status.value, detail, error
            row.executed_at = None if error else utcnow()
            await add_step(
                session,
                action.incident_id,
                StepKind.ACTION,
                tool=action.tool,
                args={
                    "namespace": action.namespace,
                    "deployment": action.deployment,
                    **action.args,
                },
                result_excerpt=redact(error or result_json(detail or {})),
                ok=error is None,
            )
            await session.commit()
        metrics.actions_total.labels(action.tool, action.risk, status.value).inc()

    # ── verification and report ──

    async def _verify(self, incident_id: uuid.UUID) -> None:
        async with self._sessions() as session:
            incident = await session.get_one(Incident, incident_id)
            touched = {
                (a.namespace, a.deployment)
                for a in await _actions(session, incident_id)
                if a.status == ActionStatus.EXECUTED
            }

        async def upstream_resolved() -> bool:
            async with self._sessions() as session:
                return (
                    await session.scalar(
                        select(Incident.upstream_resolved_at).where(Incident.id == incident_id)
                    )
                    is not None
                )

        alert = None
        if incident.source != IncidentSource.MANUAL and incident.alertname:
            alert = AlertRef(
                incident.alertname,
                incident.namespace,
                incident.deployment,
                incident.service,
                incident.pod,
            )
        verdict = await self._verifier.verify(sorted(touched), alert, upstream_resolved)
        async with self._sessions() as session:
            await add_step(
                session,
                incident_id,
                StepKind.VERIFY,
                result_excerpt=redact(f"{verdict.detail} ({verdict.polls} polls)"),
                ok=verdict.ok,
            )
            await session.commit()
        if not verdict.ok:
            await self.escalate(incident_id, EscalationReason.VERIFY_TIMEOUT)
        elif await self._move(incident_id, IncidentStatus.VERIFYING, IncidentStatus.RESOLVED):
            await self._report(incident_id)

    async def _report(self, incident_id: uuid.UUID) -> None:
        """GitHub issue and Slack summary (F17). Problems here never change the outcome."""
        async with self._sessions() as session:
            incident = await session.get_one(Incident, incident_id)
            actions = await _actions(session, incident_id)
            steps = list(
                await session.scalars(
                    select(AgentStep)
                    .where(AgentStep.incident_id == incident_id)
                    .order_by(AgentStep.step_no)
                )
            )
        if self._tracer is not None:
            await self._tracer.send(incident, steps)
        if self._settings.auto_approve:  # eval runs would open dozens of issues
            return
        notes = []
        if incident.ticket_url is None and self._github is not None:
            url = await self._github.create(
                issue_title(incident),
                issue_labels(incident),
                issue_body(incident, actions, steps, self._settings.public_url),
            )
            if url is None:
                notes.append("github issue could not be created")
            incident.ticket_url = url
        if self._slack is not None:
            channel = await self._slack.summarize(incident)
            if channel is None:
                notes.append("slack summary could not be posted")
        async with self._sessions() as session:
            if incident.ticket_url:
                await session.execute(
                    update(Incident)
                    .where(Incident.id == incident_id)
                    .values(ticket_url=incident.ticket_url)
                )
            for note in notes:
                await add_step(session, incident_id, StepKind.NOTE, result_excerpt=note, ok=False)
            await session.commit()

    async def _move(
        self, incident_id: uuid.UUID, expected: IncidentStatus, to: IncidentStatus
    ) -> bool:
        """Transition only if nobody else has moved the incident in the meantime."""
        async with self._sessions() as session:
            incident = await _locked(session, incident_id)
            if incident.status != expected:
                log.info("already_moved", incident_id=str(incident_id), status=incident.status)
                return False
            await transition(session, incident, to)
            await session.commit()
        return True


def build_flow(
    sessions: Sessions, settings: Settings, policy: PolicyConfig, cluster: ClusterReader
) -> Flow:
    """The real wiring. It lives here so that no other module touches the executor."""
    return Flow(
        sessions,
        settings,
        PolicyEngine(policy, settings.target_namespace_list),
        cluster,
        Executor.from_environment(),
        Verifier(cluster, settings.prometheus_url, settings.verify_seconds),
        make_slack(settings),
        make_github(settings),
        make_tracer(settings),
    )


async def _locked(session: AsyncSession, incident_id: uuid.UUID) -> Incident:
    return await session.get_one(Incident, incident_id, with_for_update=True)


async def _actions(session: AsyncSession, incident_id: uuid.UUID) -> Sequence[Action]:
    return list(
        await session.scalars(
            select(Action).where(Action.incident_id == incident_id).order_by(Action.seq)
        )
    )
