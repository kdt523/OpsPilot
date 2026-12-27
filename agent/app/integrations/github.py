"""GitHub issue for every finished incident (F17)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

import httpx

from app.config import Settings
from app.db.enums import IncidentStatus
from app.db.models import Action, AgentStep, Incident
from app.logging import get_logger

log = get_logger(__name__)

API = "https://api.github.com"
ATTEMPTS = 3
MAX_BODY = 60_000  # GitHub refuses more than 65536 characters


def safe(text: object, limit: int = 600) -> str:
    """Cluster text on one line, unable to mention people, break the table or add markup."""
    line = " ".join(str(text).split())
    if len(line) > limit:
        line = line[: limit - 1] + "…"
    line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for char in "\\`|[]*_#":
        line = line.replace(char, f"\\{char}")
    return line.replace("@", "@\u200b")


def _seconds(start: datetime, end: datetime | None) -> str:
    return f"{(end - start).total_seconds():.0f}s" if end else "–"


def _time(moment: datetime | None) -> str:
    return f"{moment:%Y-%m-%d %H:%M:%S} UTC" if moment else "–"


def issue_title(incident: Incident) -> str:
    """[OpsPilot] image_pull: demo/orders — PodNotHealthy"""
    category = incident.category or "undiagnosed"
    target = f"{incident.namespace}/{incident.deployment or '?'}"
    return f"[OpsPilot] {category}: {target} — {incident.alertname}"[:250]


def issue_labels(incident: Incident) -> list[str]:
    """Labels; GitHub creates the ones that do not exist yet."""
    resolved = incident.status == IncidentStatus.RESOLVED
    category = [incident.category] if incident.category else []
    return ["incident", *category, "resolved" if resolved else "needs-human"]


def issue_body(
    incident: Incident, actions: Sequence[Action], steps: Sequence[AgentStep], public_url: str
) -> str:
    """The report in Markdown (DATA_MODEL 6.8)."""
    resolved = incident.status == IncidentStatus.RESOLVED
    status = "resolved ✅" if resolved else f"escalated ⚠️ ({safe(incident.escalation_reason)})"
    ttd = _seconds(incident.received_at, incident.diagnosed_at)
    ttr = _seconds(incident.received_at, incident.resolved_at)
    category = incident.category or "none"
    if incident.confidence is not None:
        category += f" (confidence {incident.confidence:.2f})"
    lines = [
        "## Summary",
        safe(incident.summary or "The investigation ended without a diagnosis."),
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Status | {status} |",
        f"| Category | {category} |",
        f"| Target | {incident.namespace}/{incident.deployment or '?'} |",
        f"| Alert | {safe(incident.alertname)}, started {_time(incident.alert_starts_at)} |",
        f"| Time to diagnose / resolve | {ttd} / {ttr} |",
        f"| LLM calls / tokens | {incident.total_llm_calls} / {incident.total_tokens} |",
        "",
        "## Root cause",
        safe(incident.root_cause or "Unknown."),
        "",
        "## Evidence",
        *([f"> {safe(e)}\n>" for e in incident.evidence or []] or ["None."]),
        "",
        "## Actions",
    ]
    if actions:
        lines += [
            "| # | Action | Target | Args | Risk | Decision | Result |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for a in actions:
            result = a.error or json.dumps(a.result or {})
            decision = a.status + (f" by {a.decided_by}" if a.decided_by else "")
            cells = (a.tool, f"{a.namespace}/{a.deployment}", json.dumps(a.args), a.risk)
            row = " | ".join(safe(c, 200) for c in (*cells, decision, result))
            lines.append(f"| {a.seq} | {row} |")
    else:
        lines.append("None.")
    lines += ["", "## Timeline", "| Time (UTC) | Step | Detail |", "| --- | --- | --- |"]
    footer = f"\n[Open in OpsPilot]({public_url}/incidents/{incident.id})\n"
    size = sum(len(line) + 1 for line in lines) + len(footer)
    for step in steps:
        name = f"{step.kind}/{step.tool}" if step.tool else step.kind
        row = f"| {step.created_at:%H:%M:%S} | {safe(name)} | {safe(step.result_excerpt, 120)} |"
        size += len(row) + 1
        if size > MAX_BODY:
            break
        lines.append(row)
    return "\n".join(lines) + "\n" + footer


class GitHubIssues:
    """Minimal GitHub REST client."""

    def __init__(
        self,
        token: str,
        repo: str,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._url = f"{API}/repos/{repo}/issues"
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._http = http_client or httpx.AsyncClient(timeout=10)
        self._sleep = sleep

    async def create(self, title: str, labels: list[str], body: str) -> str | None:
        """Open an issue and return its URL; None after a refusal or three failures."""
        payload = {"title": title, "labels": labels, "body": body}
        for attempt in range(ATTEMPTS):
            if attempt:
                await self._sleep(2**attempt)
            try:
                response = await self._http.post(self._url, json=payload, headers=self._headers)
            except httpx.ConnectError as exc:
                log.warning("github_unreachable", error=type(exc).__name__)
                continue
            except httpx.HTTPError as exc:
                # The request may have arrived. Retrying could open a second issue.
                log.error("github_failed", error=type(exc).__name__)
                return None
            if response.status_code == 201:
                return str(response.json()["html_url"])
            log.warning("github_error", status=response.status_code)
            if response.status_code < 500:
                return None
        return None


def make_github(settings: Settings) -> GitHubIssues | None:
    """None without a token: the dashboard is then the only report."""
    if not settings.github_token:
        return None
    return GitHubIssues(settings.github_token, settings.github_repo)
