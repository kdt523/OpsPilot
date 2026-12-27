"""Rollback, restart and scale against a fake API that applies JSON patches (F15)."""

from __future__ import annotations

from typing import Any

import pytest
import urllib3
from kubernetes import client as k8s
from kubernetes.client.exceptions import ApiException

from app.actions.executor import RESTARTED_AT, ExecResult, Executor
from app.db.enums import ActionTool
from tests.fakes import NOW, FakeCluster, ago, deployment, replica_set

UNDO, RESTART, SCALE = ActionTool.ROLLOUT_UNDO, ActionTool.ROLLOUT_RESTART, ActionTool.SCALE


class WritableCluster(FakeCluster):
    """Records patches instead of applying them."""

    def __init__(self, *args: Any, fail: Exception | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.patches: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.fail = fail

    def patch_namespaced_deployment(self, name: str, ns: str, body: Any, **_: Any) -> None:
        if self.fail:
            raise self.fail
        self.patches.append(("deployment", name, body))

    def patch_namespaced_deployment_scale(self, name: str, ns: str, body: Any, **_: Any) -> None:
        self.patches.append(("scale", name, body))


def labelled(obj: Any, **labels: str) -> Any:
    obj.spec.template.metadata = k8s.V1ObjectMeta(labels={"app": "orders", **labels})
    return obj


def cluster(**kwargs: Any) -> WritableCluster:
    """orders at revision 6 (broken image, extra env var), with revisions 3 to 5 behind it."""
    broken = {"image": "shop:nope", "env": {"A": "1", "BROKEN": "1"}}
    return WritableCluster(
        deployments=[labelled(deployment(revision=6, **broken))],
        replica_sets=[
            labelled(replica_set("orders-c", 3, ago(days=3), image="shop:v0"), **HASH),
            labelled(replica_set("orders-d", 5, ago(days=1), image="shop:v1"), **HASH),
            labelled(replica_set("orders-e", 6, ago(minutes=2), **broken), **HASH),
            labelled(replica_set("gateway-a", 5, NOW, owner="gateway", image="gw:v9"), **HASH),
        ],
        **kwargs,
    )


HASH = {"pod-template-hash": "abc"}


async def run(api: WritableCluster, tool: ActionTool, **args: Any) -> ExecResult:
    return await Executor(api, now=lambda: NOW).execute(tool, "demo", "orders", args)


async def test_undo_goes_to_the_previous_revision() -> None:
    api = cluster()
    result = await run(api, UNDO, from_revision=6)
    assert result.ok and result.detail == {
        "from_revision": 6,
        "to_revision": 5,
        "image_before": "shop:nope",
        "image_after": "shop:v1",
    }
    [(_, name, [guard, change])] = api.patches
    assert name == "orders"
    assert guard == {
        "op": "test",
        "path": "/metadata/annotations/deployment.kubernetes.io~1revision",
        "value": "6",
    }
    assert (change["op"], change["path"]) == ("replace", "/spec/template")
    template = change["value"]
    assert template["metadata"]["labels"] == {"app": "orders"}  # no pod-template-hash
    [shop] = template["spec"]["containers"]
    assert shop["image"] == "shop:v1" and "BROKEN" not in str(shop)


async def test_undo_honors_to_revision() -> None:
    api = cluster()
    assert (await run(api, UNDO, to_revision=3)).detail["image_after"] == "shop:v0"
    # Pruned after the approval: nobody approved another one.
    pruned = await run(cluster(), UNDO, to_revision=4)
    assert (pruned.ok, pruned.error) == (False, "revision 4 no longer exists")


async def test_undo_without_an_older_revision_fails() -> None:
    api = cluster()
    api.replica_sets = api.replica_sets[2:]
    result = await run(api, UNDO)
    assert not result.ok and result.error == "no previous revision" and api.patches == []


async def test_undo_is_skipped_when_nothing_would_change_or_someone_was_faster() -> None:
    api = cluster()
    api.deployments = [labelled(deployment(revision=6, image="shop:v1"))]
    same = await run(api, UNDO)
    assert same.ok and same.detail["noop"] is True
    moved = await run(api, UNDO, from_revision=5)
    assert moved.ok and moved.detail["noop"] is True and moved.detail["expected_revision"] == 5
    assert api.patches == []


async def test_restart_keeps_other_annotations() -> None:
    api = cluster()
    api.deployments[0].spec.template.metadata.annotations = {"team": "shop"}
    result = await run(api, RESTART)
    assert result.detail == {"restarted_at": "2026-10-03T10:17:40Z", "from_revision": 6}
    [(_, _, [change])] = api.patches
    assert change["value"] == {"team": "shop", RESTARTED_AT: "2026-10-03T10:17:40Z"}


async def test_scale_records_before_and_after() -> None:
    api = cluster()
    api.deployments[0].spec.replicas = 0
    result = await run(api, SCALE, replicas=2)
    assert result.detail == {"replicas_before": 0, "replicas_after": 2}
    assert api.patches == [
        ("scale", "orders", [{"op": "add", "path": "/spec/replicas", "value": 2}])
    ]
    assert (await run(api, SCALE, replicas=0)).detail["noop"] is True


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ApiException(status=403, reason="Forbidden"), "forbidden"),
        (ApiException(status=422, reason="test failed"), "changed at the same moment"),
        (ApiException(status=500, reason="boom"), "kubernetes api error 500"),
        (urllib3.exceptions.ProtocolError("reset"), "unreachable"),
    ],
)
async def test_errors_are_reported_not_raised(error: Exception, message: str) -> None:
    result = await run(cluster(fail=error), UNDO)
    assert not result.ok and message in (result.error or "")


async def test_a_deleted_deployment_fails() -> None:
    api = cluster()
    api.deployments = []
    for tool in ActionTool:
        assert (await run(api, tool, replicas=1)).error == "Deployment orders not found"
