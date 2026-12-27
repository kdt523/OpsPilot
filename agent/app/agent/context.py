"""Target resolution and the first LLM message (F4)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.agent.schemas import AlertContext
from app.db.models import Incident
from app.redact import redact
from app.tools.k8s_read import ClusterReader, K8sError, deployment_from_pod_name, humanize, iso

PROMPTS = Path(__file__).parent / "prompts"
RECENT_REVISIONS = 3
_SHOWN = {"alertname", "severity", "namespace", "deployment", "pod", "service"}


class TargetNotFound(Exception):
    """The alert's namespace does not exist."""


def load_prompt(name: str) -> str:
    """Read a prompt file from app/agent/prompts."""
    return (PROMPTS / name).read_text(encoding="utf-8")


def alert_context(incident: Incident) -> AlertContext:
    """Normalize an incident row."""
    return AlertContext.model_validate(
        {
            "incident_id": incident.id,
            "source": incident.source,
            "alertname": incident.alertname,
            "severity": incident.severity,
            "namespace": incident.namespace,
            "deployment": incident.deployment,
            "pod": incident.pod,
            "service": incident.service,
            "labels": incident.alert_labels,
            "summary": incident.alert_annotations.get("summary") or incident.description,
            "starts_at": incident.alert_starts_at or incident.received_at,
        }
    )


async def resolve_deployment(alert: AlertContext, cluster: ClusterReader) -> str | None:
    """The Deployment behind an alert; the first rule that finds an existing one wins."""
    ns = alert.namespace
    if not await cluster.namespace_exists(ns):
        raise TargetNotFound(ns)
    if alert.deployment and await cluster.deployment_exists(ns, alert.deployment):
        return alert.deployment
    if alert.pod and (owner := await cluster.owner_deployment(ns, alert.pod)):
        return owner
    if alert.service and await cluster.deployment_exists(ns, alert.service):
        return alert.service
    if (
        alert.pod
        and (guess := deployment_from_pod_name(alert.pod))
        and await cluster.deployment_exists(ns, guess)
    ):
        return guess
    return None


def _changes(revision: dict[str, Any]) -> str:
    parts = [
        f"env {verb} {', '.join(revision[key])}"
        for verb, key in (
            ("added", "env_names_added"),
            ("removed", "env_names_removed"),
            ("changed", "env_names_changed"),
        )
        if revision[key]
    ]
    parts += [what for what in ("resources", "probes") if revision[f"{what}_changed"]]
    return "; ".join(parts) or "none"


async def _rollouts(alert: AlertContext, cluster: ClusterReader) -> str:
    if alert.deployment is None:
        return "- none found"
    try:
        history = await cluster.get_rollout_history(
            alert.namespace, alert.deployment, limit=RECENT_REVISIONS
        )
    except K8sError as exc:
        return f"- unavailable ({exc})"
    lines = [
        f"- rev {r['revision']} at {r['created']} ({r['age']} ago): "
        f"images={', '.join(r['images'])}; changed={_changes(r)}"
        for r in history["revisions"]
    ]
    return "\n".join(lines) or "- none found"


async def build_first_message(
    alert: AlertContext, cluster: ClusterReader, now: datetime | None = None
) -> str:
    """Render prompts/first_message.md. Alert text is untrusted, so the result is redacted."""
    now = now or datetime.now(UTC)
    labels = ", ".join(f"{k}={v}" for k, v in sorted(alert.labels.items()) if k not in _SHOWN)
    started = alert.starts_at or now
    return redact(
        load_prompt("first_message.md").format(
            alertname=alert.alertname or "unknown",
            severity=alert.severity or "unknown",
            starts_at=iso(started),
            age=humanize((now - started).total_seconds()),
            namespace=alert.namespace,
            deployment=alert.deployment or "unknown",
            pod=alert.pod or "-",
            service=alert.service or "-",
            summary=alert.summary or "-",
            labels=labels or "-",
            rollouts=await _rollouts(alert, cluster),
            now=iso(now),
        )
    )
