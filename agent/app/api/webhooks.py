"""POST /webhooks/alertmanager (F1). No Kubernetes or LLM calls happen on this path."""

from __future__ import annotations

import hmac
import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app import metrics, queue
from app.api.deps import ApiError, RedisDep, SessionsDep, SettingsDep
from app.api.schemas import AMAlert, AMWebhook, WebhookResult
from app.db.enums import TERMINAL_STATUSES, IncidentSource, Severity, StepKind
from app.db.models import Incident, utcnow
from app.db.session import Sessions
from app.db.transitions import add_step
from app.logging import get_logger

log = get_logger(__name__)
router = APIRouter()

MAX_BODY = 1024 * 1024
_SEVERITIES = {s.value for s in Severity}


def _authorize(header: str | None, token: str) -> None:
    """Constant-time bearer check. An unset token rejects everything."""
    expected = f"Bearer {token}".encode()
    if not token or not hmac.compare_digest((header or "").encode(), expected):
        raise ApiError(401, "unauthorized", "missing or wrong bearer token")


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise ApiError(413, "validation_error", "body larger than 1 MB")
    return bytes(body)


@router.post("/webhooks/alertmanager", status_code=202)
async def alertmanager(
    request: Request, settings: SettingsDep, sessions: SessionsDep, redis: RedisDep
) -> WebhookResult:
    """Create one incident per new firing alert in a target namespace, and queue it."""
    _authorize(request.headers.get("authorization"), settings.webhook_token)
    try:
        payload = AMWebhook.model_validate_json(await _read_body(request))
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(map(str, first["loc"]))
        raise ApiError(422, "validation_error", f"{where}: {first['msg']}") from exc

    counts = {name: 0 for name in WebhookResult.model_fields}
    for alert in payload.alerts:
        if alert.labels.get("namespace") not in settings.target_namespace_list:
            result = "ignored"
        elif alert.status == "resolved":
            result = await _resolved(sessions, alert)
        elif alert.status == "firing":
            result = await _firing(sessions, redis, alert)
        else:
            result = "ignored"
        counts[result] += 1
        metrics.webhook_alerts_total.labels(result).inc()
    log.info("webhook", **counts)
    return WebhookResult(**counts)


async def _firing(sessions: Sessions, redis: Any, alert: AMAlert) -> str:
    incident_id = uuid.uuid4()
    if not await queue.claim_fingerprint(
        redis, alert.fingerprint, incident_id
    ) and not await _fires_again(sessions, alert):
        return "deduped"
    labels = alert.labels
    severity = labels.get("severity")
    incident = Incident(
        id=incident_id,
        fingerprint=alert.fingerprint,
        source=IncidentSource.ALERTMANAGER.value,
        alertname=labels.get("alertname"),
        severity=severity if severity in _SEVERITIES else None,
        namespace=labels["namespace"],
        deployment=labels.get("deployment") or labels.get("service"),
        pod=labels.get("pod"),
        service=labels.get("service"),
        alert_labels=labels,
        alert_annotations=alert.annotations,
        alert_payload=alert.model_dump(mode="json"),
        alert_starts_at=alert.startsAt,
    )
    try:
        async with sessions() as session:
            session.add(incident)
            await session.commit()
    except IntegrityError:
        return "deduped"  # an open incident already has this fingerprint
    except Exception:
        await queue.release_fingerprint(redis, alert.fingerprint)
        raise
    try:
        # After the commit: a worker must never read an id it cannot find.
        await queue.enqueue_incident(redis, incident_id)
    except Exception:
        # Not queued means never investigated; undo it so Alertmanager's retry starts clean.
        async with sessions() as session:
            await session.execute(delete(Incident).where(Incident.id == incident_id))
            await session.commit()
        await queue.release_fingerprint(redis, alert.fingerprint)
        raise
    return "accepted"


async def _fires_again(sessions: Sessions, alert: AMAlert) -> bool:
    """A repeat notification, or the same fault back after we resolved it?

    Without this check, a fault that returns within the dedupe window would be ignored.
    """
    if alert.startsAt is None:
        return False
    async with sessions() as session:
        last = await session.scalar(
            select(Incident)
            .where(Incident.fingerprint == alert.fingerprint)
            .order_by(Incident.received_at.desc())
            .limit(1)
        )
    return last is not None and last.resolved_at is not None and alert.startsAt > last.resolved_at


async def _resolved(sessions: Sessions, alert: AMAlert) -> str:
    """Note it on the open incident. Status is left alone: verification decides."""
    async with sessions() as session:
        incident = await session.scalar(
            select(Incident).where(
                Incident.fingerprint == alert.fingerprint,
                Incident.status.not_in([s.value for s in TERMINAL_STATUSES]),
            )
        )
        if incident is None:
            return "ignored"
        if incident.upstream_resolved_at is None:
            incident.upstream_resolved_at = utcnow()
            await add_step(
                session, incident.id, StepKind.NOTE, result_excerpt="alert resolved upstream"
            )
            await session.commit()
    return "resolved_upstream"
