"""Slack messages: approval requests, decisions and summaries (F14, F17)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import aiohttp
from slack_sdk.errors import SlackClientError
from slack_sdk.web.async_client import AsyncWebClient

from app.config import Settings
from app.db.enums import ActionStatus, IncidentStatus
from app.db.models import Action, Incident
from app.logging import get_logger

log = get_logger(__name__)

APPROVE, REJECT = "approve", "reject"
MAX_EVIDENCE = 4
_ERRORS = (SlackClientError, aiohttp.ClientError, TimeoutError, OSError)


def escape(text: str) -> str:
    """Cluster text must not turn into Slack links or mentions such as <!channel>."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _mrkdwn(text: str) -> dict[str, str]:
    return {"type": "mrkdwn", "text": text}


def describe_action(action: Action) -> str:
    """`rollout_undo` demo/orders → revision 5"""
    what = f"`{action.tool}` {action.namespace}/{action.deployment}"
    if action.tool == "rollout_undo":
        target = action.args.get("to_revision")
        return f"{what} → {f'revision {target}' if target else 'previous revision'}"
    if action.tool == "scale":
        return f"{what} → {action.args.get('replicas')} replicas"
    return what


def approval_blocks(
    incident: Incident, action: Action, public_url: str, timeout_minutes: int
) -> list[dict[str, Any]]:
    """The approval message (DATA_MODEL 6.7)."""
    ttd = "–"
    if incident.diagnosed_at:
        ttd = f"{(incident.diagnosed_at - incident.received_at).total_seconds():.0f} s"
    evidence = [f"• {escape(str(e))}" for e in (incident.evidence or [])[:MAX_EVIDENCE]]
    title = f"🚨 {incident.alertname} — {incident.namespace}/{incident.deployment}"
    link = f"<{public_url}/incidents/{incident.id}|Open in OpsPilot>"

    def button(text: str, style: str, action_id: str) -> dict[str, Any]:
        return {
            "type": "button",
            "style": style,
            "action_id": action_id,
            "value": str(action.id),
            "text": {"type": "plain_text", "text": text},
        }

    return [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {
            "type": "section",
            "fields": [
                _mrkdwn(f"*Category*\n{incident.category}"),
                _mrkdwn(f"*Confidence*\n{incident.confidence or 0:.2f}"),
                _mrkdwn(f"*Root cause*\n{escape(incident.root_cause or '')}"),
                _mrkdwn(f"*Time to diagnose*\n{ttd}"),
            ],
        },
        {"type": "section", "text": _mrkdwn("*Evidence*\n" + "\n".join(evidence))},
        {"type": "divider"},
        {
            "type": "section",
            "text": _mrkdwn(
                f"*Proposed action:* {describe_action(action)}\n_{escape(action.rationale or '')}_"
            ),
        },
        {
            "type": "actions",
            "block_id": "approval",
            "elements": [
                button("Approve", "primary", APPROVE),
                button("Reject", "danger", REJECT),
            ],
        },
        {
            "type": "context",
            "elements": [_mrkdwn(f"{link} · expires in {timeout_minutes} min")],
        },
    ]


def decision_line(status: str, decided_by: str | None, at: datetime | None) -> str:
    """`✅ Approved by <@U123> at 10:17 UTC`"""
    who = decided_by or "nobody"
    if who.startswith("slack:"):
        who = f"<@{who.removeprefix('slack:')}>"
    when = f" at {at:%H:%M} UTC" if at else ""
    if status == ActionStatus.EXPIRED:
        return f"⌛ Expired{when}"
    if status == ActionStatus.REJECTED:
        return f"❌ Rejected by {who}{when}"
    return f"✅ Approved by {who}{when}"


def with_decision(blocks: list[dict[str, Any]], line: str) -> list[dict[str, Any]]:
    """The same message with the buttons replaced by the decision."""
    return [
        {"type": "context", "elements": [_mrkdwn(line)]} if b.get("type") == "actions" else b
        for b in blocks
    ]


def summary_text(incident: Incident) -> str:
    """One line for the end of an incident."""
    if incident.status == IncidentStatus.RESOLVED and incident.resolved_at:
        ttr = (incident.resolved_at - incident.received_at).total_seconds()
        text = f"✅ Resolved in {ttr:.0f}s — {escape(incident.summary or '')}"
    else:
        cause = escape(incident.root_cause or "no diagnosis")
        text = f"⚠️ Escalated ({incident.escalation_reason}) — {cause}"
    if incident.ticket_url:
        text += f" · <{incident.ticket_url}|GitHub issue>"
    return text


class SlackNotifier:
    """Posts from the worker. Slack being down never stops an incident."""

    def __init__(self, client: AsyncWebClient, channel: str, public_url: str) -> None:
        self._client = client
        self._channel = channel
        self._url = public_url

    async def ask_approval(
        self, incident: Incident, action: Action, timeout_minutes: int
    ) -> tuple[str, str] | None:
        """Post the approval message. Returns (channel id, message ts), or None on failure."""
        try:
            reply = await self._client.chat_postMessage(
                channel=incident.slack_channel or self._channel,
                thread_ts=incident.slack_thread_ts,
                text=f"Approval needed: {describe_action(action)}",
                blocks=approval_blocks(incident, action, self._url, timeout_minutes),
            )
        except _ERRORS as exc:
            log.error("slack_failed", what="approval", error=str(exc)[:300])
            return None
        return str(reply["channel"]), str(reply["ts"])

    async def show_decision(self, incident: Incident, action: Action) -> None:
        """Update an approval message after a decision made outside Slack."""
        line = decision_line(action.status, action.decided_by, action.decided_at)
        try:
            await self._client.chat_update(
                channel=action.slack_channel or self._channel,
                ts=action.slack_message_ts or "",
                text=line,
                blocks=with_decision(approval_blocks(incident, action, self._url, 0)[:-1], line),
            )
        except _ERRORS as exc:
            log.error("slack_failed", what="decision", error=str(exc)[:300])

    async def summarize(self, incident: Incident) -> str | None:
        """Post the final line, in the incident's thread if it has one."""
        try:
            reply = await self._client.chat_postMessage(
                channel=incident.slack_channel or self._channel,
                thread_ts=incident.slack_thread_ts,
                text=summary_text(incident),
            )
        except _ERRORS as exc:
            log.error("slack_failed", what="summary", error=str(exc)[:300])
            return None
        return str(reply["channel"])


def make_slack(settings: Settings) -> SlackNotifier | None:
    """None without a bot token: approvals then happen in the dashboard."""
    if not settings.slack_bot_token:
        return None
    client = AsyncWebClient(token=settings.slack_bot_token, timeout=10)
    return SlackNotifier(client, settings.slack_channel, settings.public_url)
