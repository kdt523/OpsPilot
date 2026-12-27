"""The three allowed remediations (F15). Call ONLY from flow.py, after the policy engine.

Every change is a JSON patch. That is how `kubectl rollout undo` works too: a strategic merge
would keep environment variables that only the broken revision had. It also lets each patch
carry a `test` operation, so it fails instead of overwriting a change made in the meantime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import urllib3
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from app.db.enums import ActionTool
from app.tools.k8s_read import API_TIMEOUT_S, REVISION, api_client, iso, owned_by, revision_of

RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"
_REVISION_PATH = "/metadata/annotations/" + REVISION.replace("/", "~1")


@dataclass(frozen=True)
class ExecResult:
    """What happened. `detail` goes to actions.result, `error` to actions.error."""

    ok: bool
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class Executor:
    """Write access to deployments, limited by RBAC to the target namespaces."""

    def __init__(self, apps: Any, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._apps = apps
        self._now = now

    @classmethod
    def from_environment(cls) -> Executor:
        """Same credentials as the reader; the write Role is bound to the same account."""
        return cls(client.AppsV1Api(api_client()))

    async def execute(
        self, tool: ActionTool, namespace: str, deployment: str, args: dict[str, Any]
    ) -> ExecResult:
        """Run one approved action. Never raises for Kubernetes errors."""
        run = {
            ActionTool.ROLLOUT_RESTART: self._restart,
            ActionTool.ROLLOUT_UNDO: self._undo,
            ActionTool.SCALE: self._scale,
        }[tool]
        try:
            return await asyncio.to_thread(run, namespace, deployment, args)
        except ApiException as exc:
            if exc.status == 404:
                return ExecResult(False, error=f"Deployment {deployment} not found")
            if exc.status == 403:
                return ExecResult(False, error="forbidden")
            if exc.status in (409, 422):  # the `test` operation failed
                return ExecResult(False, error="the deployment changed at the same moment")
            return ExecResult(False, error=f"kubernetes api error {exc.status}: {exc.reason}")
        except urllib3.exceptions.HTTPError as exc:
            return ExecResult(False, error=f"kubernetes api unreachable: {type(exc).__name__}")

    def _read(self, namespace: str, name: str) -> Any:
        return self._apps.read_namespaced_deployment(
            name, namespace, _request_timeout=API_TIMEOUT_S
        )

    def _patch(self, namespace: str, name: str, operations: list[dict[str, Any]]) -> None:
        self._apps.patch_namespaced_deployment(
            name, namespace, operations, _request_timeout=API_TIMEOUT_S
        )

    def _restart(self, namespace: str, name: str, _: dict[str, Any]) -> ExecResult:
        current = self._read(namespace, name)
        meta = current.spec.template.metadata
        now = iso(self._now())
        annotations = {**((meta and meta.annotations) or {}), RESTARTED_AT: now}
        self._patch(
            namespace,
            name,
            [{"op": "add", "path": "/spec/template/metadata/annotations", "value": annotations}],
        )
        return ExecResult(True, {"restarted_at": now, "from_revision": revision_of(current)})

    def _undo(self, namespace: str, name: str, args: dict[str, Any]) -> ExecResult:
        current = self._read(namespace, name)
        revision = revision_of(current)
        seen = args.get("from_revision")
        if seen is not None and seen != revision:
            # Someone, or the incident of a second alert, has already changed the deployment.
            # "The previous revision" would now be the broken one, so leave it alone.
            detail = {"noop": True, "from_revision": revision, "expected_revision": seen}
            return ExecResult(True, {**detail, "reason": "already changed since the diagnosis"})

        sets = self._apps.list_namespaced_replica_set(
            namespace, _request_timeout=API_TIMEOUT_S
        ).items
        older = {
            revision_of(rs): rs
            for rs in sets
            if owned_by(rs, current) and 0 < revision_of(rs) < revision
        }
        if not older:
            return ExecResult(False, error="no previous revision")
        wanted = args.get("to_revision")
        if wanted is not None and wanted not in older:
            return ExecResult(False, error=f"revision {wanted} no longer exists")
        target = wanted if wanted is not None else max(older)

        old = client.ApiClient().sanitize_for_serialization(current.spec.template)
        new = client.ApiClient().sanitize_for_serialization(older[target].spec.template)
        for template in (old, new):
            (template.get("metadata", {}).get("labels") or {}).pop("pod-template-hash", None)
        detail = {
            "from_revision": revision,
            "to_revision": target,
            "image_before": _images(old),
            "image_after": _images(new),
        }
        if old == new:
            return ExecResult(True, {**detail, "noop": True})
        self._patch(
            namespace,
            name,
            [
                {"op": "test", "path": _REVISION_PATH, "value": str(revision)},
                {"op": "replace", "path": "/spec/template", "value": new},
            ],
        )
        return ExecResult(True, detail)

    def _scale(self, namespace: str, name: str, args: dict[str, Any]) -> ExecResult:
        before = self._read(namespace, name).spec.replicas
        after = args["replicas"]
        detail = {"replicas_before": before, "replicas_after": after}
        if before == after:
            return ExecResult(True, {**detail, "noop": True})
        # `add`, not `replace`: the API omits spec.replicas when it is 0.
        self._apps.patch_namespaced_deployment_scale(
            name,
            namespace,
            [{"op": "add", "path": "/spec/replicas", "value": after}],
            _request_timeout=API_TIMEOUT_S,
        )
        return ExecResult(True, detail)


def _images(template: dict[str, Any]) -> str:
    return ", ".join(c.get("image", "") for c in template["spec"]["containers"])
