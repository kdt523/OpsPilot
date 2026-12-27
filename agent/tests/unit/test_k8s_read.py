"""Cluster read tools against a fake API (F7)."""

import json
from types import SimpleNamespace
from typing import Any

import pytest
import urllib3
from kubernetes import client as k8s
from kubernetes.client.exceptions import ApiException

from app.tools.k8s_read import (
    ClusterReader,
    deployment_from_pod_name,
    humanize,
    k8s_tools,
    lenient_client,
)
from app.tools.registry import ToolRegistry
from tests.fakes import NOW, FakeCluster, ago, container, deployment, event, pod, replica_set


async def run(cluster: FakeCluster, tool: str, **args: Any) -> dict[str, Any]:
    reader = ClusterReader(cluster, cluster, cluster, ["demo"], now=lambda: NOW)
    return await ToolRegistry(k8s_tools(reader)).run(tool, args)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(5, "5s"), (185, "3m"), (4320, "1h12m"), (183600, "2d3h"), (-3, "0s")],
)
def test_humanize(seconds: int, text: str) -> None:
    assert humanize(seconds) == text


def test_deployment_from_pod_name() -> None:
    assert deployment_from_pod_name("orders-7c9d8f6b5c-x2k4q") == "orders"
    assert deployment_from_pod_name("redis-demo-7c9d8f6b5-x2k4q") == "redis-demo"
    assert deployment_from_pod_name("orders") is None


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_pods", {}),
        ("get_pod_logs", {"pod": "x"}),
        ("get_events", {}),
        ("get_rollout_history", {"deployment": "x"}),
        ("describe_deployment", {"deployment": "x"}),
    ],
)
async def test_other_namespaces_are_refused(tool: str, args: dict[str, str]) -> None:
    out = await run(FakeCluster(), tool, namespace="kube-system", **args)
    assert out == {"ok": False, "error": "namespace not allowed"}


async def test_list_pods_puts_unhealthy_first_and_uses_the_selector() -> None:
    cluster = FakeCluster(
        deployments=[deployment()],
        pods=[
            pod("orders-ok-new", ago(minutes=1)),
            pod("orders-ok-restarted", ago(minutes=9), restarts=4, last_exit=("OOMKilled", 137)),
            pod("orders-bad", ago(minutes=2), waiting="ImagePullBackOff"),
            pod("gateway-1", app="gateway"),
        ],
    )
    out = await run(cluster, "list_pods", namespace="demo", deployment="orders")
    assert [p["name"] for p in out["pods"]] == [
        "orders-bad",
        "orders-ok-restarted",
        "orders-ok-new",
    ]
    bad = out["pods"][0]
    assert bad["age"] == "2m" and bad["ready"] is False
    assert bad["containers"][0]["reason"] == "ImagePullBackOff"
    last = out["pods"][1]["containers"][0]["last_terminated"]
    assert last == {"reason": "OOMKilled", "exit_code": 137, "finished_at": "2026-10-03T10:17:40Z"}


async def test_truncation_keeps_not_ready_pods() -> None:
    pods = [pod(f"ok-{i}", ago(minutes=1)) for i in range(40)]
    pods.append(pod("bad", ago(days=3), waiting="CrashLoopBackOff"))
    out = await run(FakeCluster(pods=pods), "list_pods", namespace="demo")
    assert out["pods"][0]["name"] == "bad"
    assert len(out["pods"]) <= 20
    assert out["total_pods"] == 41


async def test_not_found() -> None:
    out = await run(FakeCluster(), "get_pod_logs", namespace="demo", pod="gone")
    assert out == {"ok": False, "error": "Pod gone not found"}
    out = await run(FakeCluster(), "describe_deployment", namespace="demo", deployment="gone")
    assert out == {"ok": False, "error": "Deployment gone not found"}


async def test_logs() -> None:
    cluster = FakeCluster(pods=[pod("p")], logs="a\npassword=hunter2\nFATAL boom\n")
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p", tail=5000)
    assert out["lines"] == ["a", "password=[REDACTED]", "FATAL boom"]
    assert out["line_count"] == 3
    assert cluster.log_calls[0]["tail_lines"] == 300


async def test_logs_need_a_container_when_there_are_several() -> None:
    two = pod("p", containers=[container(), container(name="sidecar")])
    cluster = FakeCluster(pods=[two], logs="x")
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p")
    assert out["ok"] is False and "shop, sidecar" in out["error"]
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p", container="sidecar")
    assert out["ok"] is True
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p", container="zzz")
    assert out["ok"] is False


async def test_previous_logs_unavailable() -> None:
    cluster = FakeCluster(pods=[pod("p")], logs=ApiException(status=400, reason="Bad Request"))
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p", previous=True)
    assert out == {"ok": False, "error": "no previous container instance"}
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p")
    assert "has not started" in out["error"]


async def test_events_filter_order_and_warning_priority() -> None:
    events = [event("orders-1", f"n{i}", ago(minutes=i), "Normal") for i in range(30)]
    events.append(event("orders-2", "Back-off pulling image", ago(hours=5), count=7))
    events.append(event("gateway-1", "other", NOW))
    out = await run(
        FakeCluster(events=events), "get_events", namespace="demo", involved_object="orders"
    )
    assert len(out["events"]) == 25 and out["total_events"] == 31
    assert out["events"][0]["message"] == "n0"
    oldest = out["events"][-1]
    assert oldest["message"] == "Back-off pulling image" and oldest["count"] == 7
    assert oldest["last_seen"] == "5h0m ago"
    assert all("other" != e["message"] for e in out["events"])


def history_cluster() -> FakeCluster:
    env = {"ROLE": "orders", "DATABASE_URL": "postgresql://demo:s3cret@db/demo", "MODE": "old"}
    return FakeCluster(
        deployments=[deployment(revision=6)],
        replica_sets=[
            replica_set("orders-a", 4, ago(hours=2), env=env),
            replica_set("orders-c", 6, ago(minutes=3), env={"ROLE": "orders", "MODE": "new"}),
            replica_set("orders-b", 5, ago(minutes=47), env=env, memory="64Mi", probe="/x"),
            replica_set("gateway-a", 9, NOW, owner="gateway"),
        ],
    )


async def test_rollout_history_diffs_without_values() -> None:
    out = await run(history_cluster(), "get_rollout_history", namespace="demo", deployment="orders")
    assert out["current_revision"] == 6
    six, five, four = out["revisions"]
    assert [six["revision"], five["revision"], four["revision"]] == [6, 5, 4]
    assert six["age"] == "3m"
    assert six["env_names_removed"] == ["DATABASE_URL"]
    assert six["env_names_changed"] == ["MODE"]
    assert six["resources_changed"] and six["probes_changed"]
    assert five["env_names_removed"] == five["env_names_changed"] == []
    assert five["resources"]["shop"]["limits"] == {"memory": "64Mi"}
    assert five["probes"]["shop"]["readiness"] == "httpGet /x :8000 period 5s"
    assert not four["resources_changed"] and not four["probes_changed"]
    text = json.dumps(out)
    assert "s3cret" not in text and "postgresql" not in text and '"old"' not in text


async def test_older_revisions() -> None:
    cluster = history_cluster()
    cluster.deployments[0].metadata.creation_timestamp = NOW
    reader = ClusterReader(cluster, cluster, cluster, ["demo"])
    assert await reader.older_revisions("demo", "orders") == (NOW, {4, 5})


async def test_describe_deployment_shows_env_names_only() -> None:
    dep = deployment(env={"DATABASE_URL": "postgresql://demo:s3cret@db/demo"})
    dep.spec.template.spec.containers[0].env_from = [
        k8s.V1EnvFromSource(secret_ref=k8s.V1SecretEnvSource(name="shop-secret")),
        k8s.V1EnvFromSource(config_map_ref=k8s.V1ConfigMapEnvSource(name="shop-config")),
    ]
    out = await run(
        FakeCluster(deployments=[dep]), "describe_deployment", namespace="demo", deployment="orders"
    )
    assert out["replicas"] == {"desired": 1, "ready": 1, "updated": 1, "available": 1}
    shop = out["containers"][0]
    assert shop["env_names"] == ["DATABASE_URL"]
    assert shop["env_from"] == ["secret/shop-secret", "configmap/shop-config"]
    assert "s3cret" not in json.dumps(out)


async def test_node_conditions_sum_requests() -> None:
    node = k8s.V1Node(
        metadata=k8s.V1ObjectMeta(name="node-0"),
        status=k8s.V1NodeStatus(
            allocatable={"cpu": "4", "memory": "8Gi"},
            conditions=[
                k8s.V1NodeCondition(type="Ready", status="True"),
                k8s.V1NodeCondition(type="EtcdIsVoter", status="True"),
            ],
        ),
    )
    out = await run(FakeCluster(nodes=[node], pods=[pod("a"), pod("b")]), "get_node_conditions")
    assert out["nodes"] == [
        {
            "name": "node-0",
            "conditions": {"Ready": "True"},
            "cpu_cores": {"allocatable": 4.0, "requested": 0.1},
            "memory_mib": {"allocatable": 8192, "requested": 128},
        }
    ]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ApiException(status=403, reason="Forbidden"), "forbidden"),
        (urllib3.exceptions.ReadTimeoutError(None, "/", "slow"), "timeout"),  # type: ignore[arg-type]
        (ApiException(status=500, reason="Oops"), "kubernetes api error 500: Oops"),
    ],
)
async def test_api_errors_become_results(error: Exception, message: str) -> None:
    cluster = FakeCluster()

    def fail(*_: Any, **__: Any) -> Any:
        raise error

    cluster.list_namespaced_event = fail  # type: ignore[method-assign]
    out = await run(cluster, "get_events", namespace="demo")
    assert out == {"ok": False, "error": message}


async def test_real_event_json_with_null_event_time() -> None:
    """Copied from a k3s cluster; the generated client rejects it by default."""
    item = {
        "metadata": {"name": "orders-1.18", "creationTimestamp": "2026-10-03T10:15:00Z"},
        "eventTime": None,
        "reason": "Failed",
        "type": "Warning",
        "note": "Back-off pulling image",
        "regarding": {"kind": "Pod", "name": "orders-1"},
        "deprecatedCount": 4,
        "deprecatedLastTimestamp": "2026-10-03T10:16:40Z",
    }
    api = lenient_client(k8s.Configuration())
    body = SimpleNamespace(data=json.dumps({"items": [item]}))
    cluster = FakeCluster(events=api.deserialize(body, "EventsV1EventList").items)
    out = await run(cluster, "get_events", namespace="demo", involved_object="orders")
    assert out["events"] == [
        {
            "type": "Warning",
            "reason": "Failed",
            "object": "Pod/orders-1",
            "message": "Back-off pulling image",
            "count": 4,
            "last_seen": "1m ago",
        }
    ]


async def test_logs_are_decoded_text() -> None:
    """The client returns str(bytes) and parses JSON bodies unless told to hand over the body."""
    for raw, expected in (
        (b"one\ntwo\n", ["one", "two"]),
        (b'{"level": "error"}', ['{"level": "error"}']),
        (b"caf\xff\n", ["caf\ufffd"]),
        (b"", []),
    ):
        cluster = FakeCluster(pods=[pod("p")], logs=raw)
        out = await run(cluster, "get_pod_logs", namespace="demo", pod="p")
        assert (out["lines"], out["line_count"]) == (expected, len(expected))


async def test_kubelet_message_about_removed_logs_is_an_error() -> None:
    raw = "unable to retrieve container logs for containerd://f113bc33"
    cluster = FakeCluster(pods=[pod("p")], logs=raw)
    out = await run(cluster, "get_pod_logs", namespace="demo", pod="p", previous=True)
    assert not out["ok"] and "previous=false" in out["error"]
