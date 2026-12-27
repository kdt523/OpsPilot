"""Verification against a fake cluster, a mocked Prometheus and a fake clock (F16)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from app.actions.verify import AlertRef, Verification, Verifier
from app.tools.k8s_read import ClusterReader
from tests.fakes import FakeClock, FakeCluster, deployment

PROM = "http://prom:9090"
ALERT = AlertRef("PodNotHealthy", "demo", "orders", None, "orders-old-1")


def healthy(**status: Any) -> Any:
    dep = deployment()
    dep.metadata.generation = 4
    s = dep.status
    s.observed_generation = 4
    s.replicas = s.ready_replicas = s.updated_replicas = s.available_replicas = 1
    for name, value in status.items():
        setattr(s, name, value)
    return dep


def firing(**labels: str) -> httpx.Response:
    series = [{"metric": labels, "value": [0, "1"]}] if labels else []
    return httpx.Response(200, json={"status": "success", "data": {"result": series}})


class Case:
    def __init__(self, dep: Any = None, upstream: bool = False) -> None:
        self.clock = FakeClock()
        self.api = FakeCluster(deployments=[dep or healthy()])
        self.upstream = upstream

    async def run(self, alert: AlertRef | None = ALERT, budget: float = 60) -> Verification:
        async def upstream() -> bool:
            return self.upstream

        reader = ClusterReader(self.api, self.api, self.api, ["demo"])
        verifier = Verifier(reader, PROM, budget, clock=self.clock, sleep=self.clock.sleep)
        return await verifier.verify([("demo", "orders")], alert, upstream)


@respx.mock
async def test_two_healthy_polls_in_a_row() -> None:
    route = respx.get(f"{PROM}/api/v1/query").mock(
        side_effect=[firing(), firing(pod="orders-new-1"), firing(), firing()]
    )
    case = Case()
    verdict = await case.run()
    assert verdict.ok and verdict.polls == 4  # the second poll reset the streak
    assert case.clock.slept == [10, 10, 10]
    query = route.calls[0].request.url.params["query"]
    assert 'alertname="PodNotHealthy"' in query and 'namespace="demo"' in query


@respx.mock
async def test_timeout_says_what_is_wrong() -> None:
    respx.get(f"{PROM}/api/v1/query").mock(return_value=firing(deployment="orders"))
    case = Case(healthy(unavailable_replicas=1, available_replicas=0))
    verdict = await case.run()
    assert not verdict.ok and sum(case.clock.slept) <= 60
    assert "0 available" in verdict.detail and "PodNotHealthy is still firing" in verdict.detail


@respx.mock
@pytest.mark.parametrize(
    ("labels", "ok"),
    [
        ({"deployment": "orders"}, False),
        ({"pod": "orders-7c9-x"}, False),
        ({"deployment": "gateway"}, True),
        ({"pod": "orders2-7c9-x"}, True),
    ],
)
async def test_only_alerts_of_the_target_count(labels: dict[str, str], ok: bool) -> None:
    respx.get(f"{PROM}/api/v1/query").mock(return_value=firing(**labels))
    assert (await Case().run()).ok is ok


@respx.mock
async def test_prometheus_problems_are_not_health() -> None:
    respx.get(f"{PROM}/api/v1/query").mock(side_effect=httpx.ConnectError("down"))
    verdict = await Case().run()
    assert not verdict.ok and "prometheus unavailable" in verdict.detail


@respx.mock
async def test_prometheus_is_skipped_when_resolved_upstream_or_manual() -> None:
    assert (await Case(upstream=True).run()).ok
    assert (await Case().run(alert=None)).ok
    assert not respx.calls


async def test_rollout_states_that_are_not_healthy() -> None:
    zero = healthy()
    zero.spec.replicas = 0
    for dep, text in (
        (healthy(observed_generation=3), "not observed"),
        (healthy(updated_replicas=None), "0 updated"),
        (healthy(replicas=2), "2 running"),
        (zero, "scaled to zero"),
    ):
        verdict = await Case(dep).run(alert=None)
        assert not verdict.ok and text in verdict.detail
    gone = Case()
    gone.api.deployments = []
    assert "not found" in (await gone.run(alert=None)).detail
