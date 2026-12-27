"""Target resolution paths and the rendered first message (F4)."""

import uuid
from typing import Any

import pytest

from app.agent.budgets import Budgets
from app.agent.context import TargetNotFound, build_first_message, resolve_deployment
from app.agent.schemas import AlertContext, Diagnosis, ProposedAction
from app.db.enums import IncidentSource, Severity
from app.tools.k8s_read import ClusterReader
from tests.fakes import (
    NOW,
    FakeClock,
    FakeCluster,
    ago,
    deployment,
    diagnosis_args,
    pod,
    replica_set,
)


def reader(cluster: FakeCluster) -> ClusterReader:
    return ClusterReader(cluster, cluster, cluster, ["demo"], now=lambda: NOW)


def alert(**fields: Any) -> AlertContext:
    base: dict[str, Any] = {
        "incident_id": uuid.UUID(int=1),
        "source": IncidentSource.ALERTMANAGER,
        "alertname": "PodNotHealthy",
        "severity": Severity.CRITICAL,
        "namespace": "demo",
        "deployment": None,
        "pod": None,
        "service": None,
        "labels": {},
        "summary": None,
        "starts_at": ago(minutes=2),
    }
    return AlertContext(**{**base, **fields})


async def resolve(cluster: FakeCluster, **fields: Any) -> str | None:
    return await resolve_deployment(alert(**fields), reader(cluster))


async def test_resolves_from_the_deployment_label() -> None:
    assert await resolve(FakeCluster(deployments=[deployment()]), deployment="orders") == "orders"


async def test_resolves_from_pod_owners() -> None:
    cluster = FakeCluster(
        deployments=[deployment()],
        pods=[pod("weird-name", owner="orders-a")],
        replica_sets=[replica_set("orders-a", 1, NOW)],
    )
    assert await resolve(cluster, pod="weird-name", deployment="gone") == "orders"


async def test_resolves_from_the_service_name() -> None:
    assert await resolve(FakeCluster(deployments=[deployment()]), service="orders") == "orders"


async def test_resolves_from_the_pod_name_pattern() -> None:
    cluster = FakeCluster(deployments=[deployment()])  # the pod itself is already gone
    assert await resolve(cluster, pod="orders-7c9d8f6b5-x2k4q") == "orders"


async def test_unresolvable_target_and_missing_namespace() -> None:
    assert await resolve(FakeCluster(), pod="mystery", service="x", deployment="y") is None
    with pytest.raises(TargetNotFound):
        await resolve(FakeCluster(namespaces=()), deployment="orders")


async def test_first_message_snapshot() -> None:
    old_env = {"DATABASE_URL": "postgresql://demo:pw@db/demo"}
    cluster = FakeCluster(
        deployments=[deployment()],
        replica_sets=[
            replica_set("a", 5, ago(minutes=47), image="shop:v1", env=old_env),
            replica_set("b", 6, ago(minutes=3), image="shop:nope", memory="64Mi"),
        ],
    )
    message = await build_first_message(
        alert(
            deployment="orders",
            pod="orders-7c9d8f6b5-x2k4q",
            summary="Container shop is {ImagePullBackOff} password=hunter2",
            labels={"namespace": "demo", "reason": "ImagePullBackOff", "container": "shop"},
        ),
        reader(cluster),
        now=NOW,
    )
    assert (
        message.strip()
        == """\
ALERT
- name: PodNotHealthy  severity: critical  started: 2026-10-03T10:15:40Z (2m ago)
- namespace: demo  deployment: orders  pod: orders-7c9d8f6b5-x2k4q  service: -
- summary: Container shop is {ImagePullBackOff} password=[REDACTED]
- labels: container=shop, reason=ImagePullBackOff

RECENT ROLLOUTS of orders (newest first)
- rev 6 at 2026-10-03T10:14:40Z (3m ago): images=shop:nope; changed=env removed DATABASE_URL; resources
- rev 5 at 2026-10-03T09:30:40Z (47m ago): images=shop:v1; changed=none

NOW: 2026-10-03T10:17:40Z
Investigate and call submit_diagnosis."""  # noqa: E501
    )


async def test_first_message_without_a_deployment() -> None:
    message = await build_first_message(alert(), reader(FakeCluster()), now=NOW)
    assert "deployment: unknown" in message and "- none found" in message


def test_budgets() -> None:
    clock = FakeClock()
    b = Budgets(max_steps=2, max_tokens=100, max_seconds=10, clock=clock)
    assert b.exhausted() is None and b.steps_left == 2
    b.steps = 2
    assert b.exhausted() == "steps" and b.steps_left == 0
    b.steps, b.tokens = 0, 100
    assert b.exhausted() == "tokens"
    b.tokens = 0
    clock.now += 10
    assert b.exhausted() == "seconds"


@pytest.mark.parametrize(
    "bad",
    [
        {"confidence": 1.7},
        {"category": "gremlins"},
        {"evidence": []},
        {"evidence": ["x" * 301]},
        {"root_cause": "x" * 301},
        {"proposed_actions": [{"tool": "delete", "namespace": "a", "deployment": "b"}]},
    ],
)
def test_invalid_diagnoses(bad: dict[str, Any]) -> None:
    Diagnosis.model_validate(diagnosis_args())
    with pytest.raises(ValueError):
        Diagnosis.model_validate(diagnosis_args(**bad))


def test_action_args_belong_to_the_tool() -> None:
    def args(tool: str) -> dict[str, int]:
        return ProposedAction(
            tool=tool,  # type: ignore[arg-type]
            namespace="demo",
            deployment="orders",
            to_revision=4,
            replicas=2,
            rationale="r",
        ).tool_args()

    assert args("rollout_undo") == {"to_revision": 4}
    assert args("scale") == {"replicas": 2}
    assert args("rollout_restart") == {}
