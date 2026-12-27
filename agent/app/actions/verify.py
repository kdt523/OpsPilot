"""Recovery verification: an incident is resolved only when the system is healthy (F16)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any

import httpx

from app.logging import get_logger
from app.tools.k8s_read import ClusterReader, K8sError

log = get_logger(__name__)

POLL_S = 10
HEALTHY_POLLS = 2


@dataclass(frozen=True)
class AlertRef:
    """Identifies the alert that has to clear. Built from the incident."""

    alertname: str
    namespace: str
    deployment: str | None
    service: str | None
    pod: str | None

    def matches(self, labels: dict[str, str]) -> bool:
        """Does this firing series belong to the incident's target?"""
        if not (self.deployment or self.service or self.pod):
            return True
        if self.deployment and labels.get("deployment") == self.deployment:
            return True
        if self.service and labels.get("service") == self.service:
            return True
        pod = labels.get("pod", "")
        if self.deployment and pod.startswith(f"{self.deployment}-"):
            return True
        return bool(self.pod) and pod == self.pod


@dataclass(frozen=True)
class Verification:
    """The verdict with the last observation."""

    ok: bool
    detail: str
    polls: int


class Verifier:
    """Polls the rollout and Prometheus until both are healthy twice in a row."""

    def __init__(
        self,
        cluster: ClusterReader,
        prometheus_url: str,
        budget_s: float,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._cluster = cluster
        self._url = f"{prometheus_url}/api/v1/query"
        self._budget = budget_s
        self._http = http_client or httpx.AsyncClient(timeout=10)
        self._clock = clock
        self._sleep = sleep

    async def verify(
        self,
        deployments: Collection[tuple[str, str]],
        alert: AlertRef | None,
        upstream_resolved: Callable[[], Awaitable[bool]],
    ) -> Verification:
        """`alert` is None for manual incidents, which have nothing to clear."""
        deadline = self._clock() + self._budget
        streak = polls = 0
        while True:
            polls += 1
            problems = [p for ns, name in deployments if (p := await self._rollout(ns, name))]
            if alert and (p := await self._firing(alert, upstream_resolved)):
                problems.append(p)
            streak = 0 if problems else streak + 1
            if streak >= HEALTHY_POLLS:
                cleared = "alert cleared" if alert else "no alert to check"
                return Verification(True, f"rollout healthy, {cleared}", polls)
            if self._clock() + POLL_S > deadline:
                detail = "; ".join(problems) or "healthy only once before the time ran out"
                return Verification(False, detail, polls)
            await self._sleep(POLL_S)

    async def _rollout(self, namespace: str, name: str) -> str | None:
        """None when healthy, else what is wrong."""
        try:
            return await self._cluster.rollout_problem(namespace, name)
        except K8sError as exc:
            return f"rollout of {name}: {exc}"

    async def _firing(
        self, alert: AlertRef, upstream_resolved: Callable[[], Awaitable[bool]]
    ) -> str | None:
        if await upstream_resolved():
            return None
        query = (
            f'ALERTS{{alertstate="firing",namespace={json.dumps(alert.namespace)},'
            f"alertname={json.dumps(alert.alertname)}}}"
        )
        try:
            response = await self._http.get(self._url, params={"query": query})
            body: dict[str, Any] = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return f"prometheus unavailable: {type(exc).__name__}"  # unknown is not healthy
        if body.get("status") != "success":
            return "prometheus query failed"
        if any(alert.matches(s.get("metric", {})) for s in body["data"]["result"]):
            return f"alert {alert.alertname} is still firing"
        return None
