"""Read-only cluster views for the agent (F7).

Everything goes through `ClusterReader`, which wraps the blocking kubernetes client in threads.
Environment variable VALUES and Secret contents are never returned, only names.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.utils.quantity import parse_quantity
from pydantic import BaseModel, Field

from app.tools.registry import Tool

API_TIMEOUT_S = 10
REVISION = "deployment.kubernetes.io/revision"
MAX_PODS = 20
MAX_EVENTS = 25
MAX_REVISIONS = 5
MAX_MESSAGE = 300

K8sName = Annotated[str, Field(pattern=r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")]


class K8sError(Exception):
    """A Kubernetes API failure with a message that is safe to show the model."""

    def __init__(self, message: str, not_found: bool = False) -> None:
        super().__init__(message)
        self.not_found = not_found


# ───────────────────────────── formatting helpers ─────────────────────────────


def humanize(seconds: float) -> str:
    """Compact ages: 45s, 3m, 1h12m, 2d3h."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60}m"
    return f"{s // 86400}d{s % 86400 // 3600}h"


def iso(moment: datetime | None) -> str | None:
    """UTC ISO-8601 with second precision."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def _age(moment: datetime | None, now: datetime) -> str | None:
    return humanize((now - moment).total_seconds()) if moment else None


def owned_by(obj: Any, owner: Any) -> bool:
    """True if `owner` controls `obj` (matched by uid, so a recreated owner does not count)."""
    return any(r.uid == owner.metadata.uid for r in obj.metadata.owner_references or [])


def revision_of(obj: Any) -> int:
    """The rollout revision of a Deployment or ReplicaSet, 0 if it has none yet."""
    return int((obj.metadata.annotations or {}).get(REVISION, 0))


def _probe(probe: Any) -> str | None:
    """`httpGet /healthz :8000 period 5s`."""
    if probe is None:
        return None
    if probe.http_get:
        what = f"httpGet {probe.http_get.path} :{probe.http_get.port}"
    elif probe.tcp_socket:
        what = f"tcpSocket :{probe.tcp_socket.port}"
    elif probe._exec:
        what = f"exec {' '.join(probe._exec.command or [])}"[:120]
    else:
        what = "grpc"
    return f"{what} period {probe.period_seconds or 10}s"


def _resources(container: Any) -> dict[str, Any]:
    r = container.resources
    return {"requests": (r and r.requests) or {}, "limits": (r and r.limits) or {}}


def _state(status: Any) -> dict[str, Any]:
    """Current state plus the last termination of one container."""
    out: dict[str, Any] = {"name": status.name, "state": "unknown"}
    state = status.state
    if state and state.waiting:
        out |= {"state": "waiting", "reason": state.waiting.reason}
        out["message"] = (state.waiting.message or "")[:MAX_MESSAGE] or None
    elif state and state.terminated:
        out |= {
            "state": "terminated",
            "reason": state.terminated.reason,
            "exit_code": state.terminated.exit_code,
            "message": (state.terminated.message or "")[:MAX_MESSAGE] or None,
        }
    elif state and state.running:
        out["state"] = "running"
    last = status.last_state.terminated if status.last_state else None
    out["last_terminated"] = (
        {"reason": last.reason, "exit_code": last.exit_code, "finished_at": iso(last.finished_at)}
        if last
        else None
    )
    return out


def lenient_client(configuration: Any) -> Any:
    """An ApiClient that accepts whatever the API server sends.

    With client-side validation on, listing events fails as soon as one has `eventTime: null`,
    which is normal for events from the kubelet and the controllers.
    """
    configuration.client_side_validation = False
    return client.ApiClient(configuration)


def api_client() -> Any:
    """In-cluster credentials, or the local kubeconfig when run outside a pod."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return lenient_client(client.Configuration.get_default_copy())


# ───────────────────────────────── the reader ─────────────────────────────────


class ClusterReader:
    """Typed read access to the target namespaces."""

    def __init__(
        self,
        core: Any,
        apps: Any,
        events: Any,
        namespaces: list[str],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._core = core
        self._apps = apps
        self._events = events
        self.namespaces = namespaces
        self._now = now

    @classmethod
    def from_environment(cls, namespaces: list[str]) -> ClusterReader:
        """Connect with the pod's service account or the local kubeconfig."""
        api = api_client()
        return cls(
            client.CoreV1Api(api), client.AppsV1Api(api), client.EventsV1Api(api), namespaces
        )

    async def _call(self, what: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run one blocking API call in a thread and normalize its errors."""
        try:
            return await asyncio.to_thread(fn, *args, _request_timeout=API_TIMEOUT_S, **kwargs)
        except ApiException as exc:
            if exc.status == 404:
                raise K8sError(f"{what} not found", not_found=True) from exc
            if exc.status == 403:
                raise K8sError("forbidden") from exc
            raise K8sError(f"kubernetes api error {exc.status}: {exc.reason}") from exc
        except urllib3.exceptions.TimeoutError as exc:
            raise K8sError("timeout") from exc
        except urllib3.exceptions.HTTPError as exc:
            if isinstance(getattr(exc, "reason", None), urllib3.exceptions.TimeoutError):
                raise K8sError("timeout") from exc
            raise K8sError("kubernetes api unreachable") from exc

    # ── primitives, also used by the context builder ──

    async def namespace_exists(self, namespace: str) -> bool:
        """False only when the API says 404."""
        return await self._exists(f"Namespace {namespace}", self._core.read_namespace, namespace)

    async def deployment_exists(self, namespace: str, name: str) -> bool:
        """False only when the API says 404."""
        return await self._exists(
            f"Deployment {name}", self._apps.read_namespaced_deployment, name, namespace
        )

    async def _exists(self, what: str, fn: Callable[..., Any], *args: Any) -> bool:
        try:
            await self._call(what, fn, *args)
        except K8sError as exc:
            if exc.not_found:
                return False
            raise
        return True

    async def _deployment(self, namespace: str, name: str) -> Any:
        return await self._call(
            f"Deployment {name}", self._apps.read_namespaced_deployment, name, namespace
        )

    async def _pod(self, namespace: str, name: str) -> Any:
        return await self._call(f"Pod {name}", self._core.read_namespaced_pod, name, namespace)

    async def owner_deployment(self, namespace: str, pod: str) -> str | None:
        """Pod → ReplicaSet → Deployment through ownerReferences; None if any link is missing."""
        try:
            obj = await self._pod(namespace, pod)
            rs_name = _owner(obj, "ReplicaSet")
            if rs_name is None:
                return None
            rs = await self._call(
                f"ReplicaSet {rs_name}", self._apps.read_namespaced_replica_set, rs_name, namespace
            )
        except K8sError as exc:
            if exc.not_found:
                return None
            raise
        return _owner(rs, "Deployment")

    # ── facts for the policy engine and the verifier ──

    async def deployment_state(self, namespace: str, name: str) -> tuple[int, int] | None:
        """(desired replicas, current revision), or None when the deployment does not exist."""
        try:
            dep = await self._deployment(namespace, name)
        except K8sError as exc:
            if exc.not_found:
                return None
            raise
        return dep.spec.replicas or 0, revision_of(dep)

    async def older_revisions(self, namespace: str, name: str) -> tuple[datetime, set[int]]:
        """When the deployment was created, and the revisions a rollback could go to."""
        dep = await self._deployment(namespace, name)
        sets = await self._call("replicasets", self._apps.list_namespaced_replica_set, namespace)
        numbers = {revision_of(rs) for rs in sets.items if owned_by(rs, dep)}
        created: datetime = dep.metadata.creation_timestamp
        return created, {n for n in numbers if 0 < n < revision_of(dep)}

    async def rollout_problem(self, namespace: str, name: str) -> str | None:
        """None when the rollout is complete and every replica is available."""
        dep = await self._deployment(namespace, name)
        want, status = dep.spec.replicas or 0, dep.status
        if want == 0:
            return f"{name} is scaled to zero"
        if (status.observed_generation or 0) < (dep.metadata.generation or 0):
            return f"rollout of {name} not observed yet"
        updated, total = status.updated_replicas or 0, status.replicas or 0
        available = status.available_replicas or 0
        if not (updated == total == available == want) or status.unavailable_replicas:
            return (
                f"rollout of {name}: {want} wanted, {updated} updated, "
                f"{total} running, {available} available"
            )
        return None

    # ── tools ──

    async def list_pods(self, namespace: str, deployment: str | None = None) -> dict[str, Any]:
        """Pods of a namespace or deployment, unhealthy first."""
        selector = {}
        if deployment:
            labels = (await self._deployment(namespace, deployment)).spec.selector.match_labels
            selector["label_selector"] = ",".join(f"{k}={v}" for k, v in (labels or {}).items())
        pods = (
            await self._call("pods", self._core.list_namespaced_pod, namespace, **selector)
        ).items
        now = self._now()

        def summary(pod: Any) -> dict[str, Any]:
            statuses = pod.status.container_statuses or []
            out = {
                "name": pod.metadata.name,
                "phase": pod.status.phase,
                "ready": bool(statuses) and all(s.ready for s in statuses),
                "restarts": sum(s.restart_count for s in statuses),
                "age": _age(pod.metadata.creation_timestamp, now),
                "node": pod.spec.node_name,
                "images": [c.image for c in pod.spec.containers],
                "containers": [_state(s) for s in statuses],
            }
            unscheduled = [
                c.message
                for c in pod.status.conditions or []
                if c.type == "PodScheduled" and c.status == "False" and c.message
            ]
            if unscheduled:
                out["unschedulable"] = unscheduled[0][:MAX_MESSAGE]
            return out

        pods = sorted(pods, key=lambda p: p.metadata.creation_timestamp or now, reverse=True)
        rows = [summary(p) for p in pods]
        rows.sort(key=lambda r: (r["ready"], -r["restarts"]))  # stable: newest first within ties
        out: dict[str, Any] = {"ok": True, "namespace": namespace, "deployment": deployment}
        out["pods"] = rows[:MAX_PODS]
        if len(rows) > MAX_PODS:
            out["total_pods"] = len(rows)
        return out

    async def get_pod_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 200,
        previous: bool = False,
    ) -> dict[str, Any]:
        """The last `tail` log lines of a container."""
        names = [c.name for c in (await self._pod(namespace, pod)).spec.containers]
        if container is None:
            if len(names) > 1:
                return {
                    "ok": False,
                    "error": f"several containers, pass one of: {', '.join(names)}",
                }
            container = names[0]
        elif container not in names:
            return {
                "ok": False,
                "error": f"Container {container} not found; containers: {', '.join(names)}",
            }
        try:
            # The raw body: the generated client would return str(bytes), i.e. "b'...\\n'".
            response = await asyncio.to_thread(
                self._core.read_namespaced_pod_log,
                pod,
                namespace,
                container=container,
                tail_lines=max(1, min(tail, 300)),
                previous=previous,
                _preload_content=False,
                _request_timeout=API_TIMEOUT_S,
            )
            body = await asyncio.to_thread(lambda: response.data)
        except ApiException as exc:
            if exc.status == 400:  # no previous instance, or the container never started
                if previous:
                    return {"ok": False, "error": "no previous container instance"}
                return {"ok": False, "error": f"no logs: container {container} has not started"}
            raise K8sError("forbidden" if exc.status == 403 else f"Pod {pod} not found") from exc
        except urllib3.exceptions.HTTPError as exc:
            raise K8sError("timeout") from exc
        lines = (body or b"").decode("utf-8", errors="replace").splitlines()
        if len(lines) == 1 and lines[0].startswith("unable to retrieve container logs for "):
            # The kubelet answers 200 with this text when the container was already removed.
            hint = "; try previous=false" if previous else ""
            return {"ok": False, "error": f"logs of this container instance are gone{hint}"}
        return {
            "ok": True,
            "pod": pod,
            "container": container,
            "previous": previous,
            "line_count": len(lines),
            "lines": lines,
        }

    async def get_events(
        self, namespace: str, involved_object: str | None = None
    ) -> dict[str, Any]:
        """Recent events, newest first; Warnings win when the list must be cut."""
        items = (await self._call("events", self._events.list_namespaced_event, namespace)).items
        if involved_object:
            # A deployment name also matches its ReplicaSets and pods (`orders-...`).
            items = [
                e
                for e in items
                if e.regarding
                and e.regarding.name
                and (
                    e.regarding.name == involved_object
                    or e.regarding.name.startswith(f"{involved_object}-")
                )
            ]

        def last_seen(event: Any) -> datetime:
            seen = (
                (event.series.last_observed_time if event.series else None)
                or event.deprecated_last_timestamp
                or event.event_time
                or event.metadata.creation_timestamp
            )
            return seen or datetime.min.replace(tzinfo=UTC)

        items = sorted(items, key=last_seen, reverse=True)
        total = len(items)
        if total > MAX_EVENTS:
            items = sorted(items, key=lambda e: e.type != "Warning")[:MAX_EVENTS]
            items.sort(key=last_seen, reverse=True)
        now = self._now()
        events = [
            {
                "type": e.type,
                "reason": e.reason,
                "object": f"{e.regarding.kind}/{e.regarding.name}" if e.regarding else None,
                "message": (e.note or "")[:MAX_MESSAGE],
                "count": (e.series.count if e.series else None) or e.deprecated_count or 1,
                "last_seen": f"{_age(last_seen(e), now)} ago",
            }
            for e in items
        ]
        out: dict[str, Any] = {"ok": True, "namespace": namespace, "events": events}
        if total > MAX_EVENTS:
            out["total_events"] = total
        return out

    async def get_rollout_history(
        self, namespace: str, deployment: str, limit: int = MAX_REVISIONS
    ) -> dict[str, Any]:
        """Revisions from the owned ReplicaSets, newest first, each diffed with the previous one."""
        dep = await self._deployment(namespace, deployment)
        sets = (
            await self._call("replicasets", self._apps.list_namespaced_replica_set, namespace)
        ).items
        owned = [rs for rs in sets if owned_by(rs, dep)]
        owned.sort(key=revision_of, reverse=True)
        now = self._now()
        revisions = []
        for i, rs in enumerate(owned[:limit]):
            older = owned[i + 1] if i + 1 < len(owned) else None
            containers = rs.spec.template.spec.containers
            revisions.append(
                {
                    "revision": revision_of(rs),
                    "created": iso(rs.metadata.creation_timestamp),
                    "age": _age(rs.metadata.creation_timestamp, now),
                    "images": [c.image for c in containers],
                    **_diff(containers, older.spec.template.spec.containers if older else None),
                    "resources": {c.name: _resources(c) for c in containers},
                    "probes": {
                        c.name: {
                            "readiness": _probe(c.readiness_probe),
                            "liveness": _probe(c.liveness_probe),
                        }
                        for c in containers
                    },
                }
            )
        return {
            "ok": True,
            "deployment": deployment,
            "current_revision": revision_of(dep),
            "revisions": revisions,
        }

    async def describe_deployment(self, namespace: str, deployment: str) -> dict[str, Any]:
        """Replica counts, conditions and the container spec without env values."""
        dep = await self._deployment(namespace, deployment)
        status = dep.status
        containers = []
        for c in dep.spec.template.spec.containers:
            sources = [
                f"secret/{s.secret_ref.name}" if s.secret_ref else f"configmap/{ref.name}"
                for s in c.env_from or []
                if (ref := s.secret_ref or s.config_map_ref)
            ]
            containers.append(
                {
                    "name": c.name,
                    "image": c.image,
                    "resources": _resources(c),
                    "readiness_probe": _probe(c.readiness_probe),
                    "liveness_probe": _probe(c.liveness_probe),
                    "env_names": [e.name for e in c.env or []],
                    "env_from": sources,
                }
            )
        return {
            "ok": True,
            "deployment": deployment,
            "replicas": {
                "desired": dep.spec.replicas,
                "ready": status.ready_replicas or 0,
                "updated": status.updated_replicas or 0,
                "available": status.available_replicas or 0,
            },
            "strategy": dep.spec.strategy.type if dep.spec.strategy else None,
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": (c.message or "")[:MAX_MESSAGE],
                }
                for c in status.conditions or []
            ],
            "containers": containers,
        }

    async def get_node_conditions(self) -> dict[str, Any]:
        """Node pressure conditions and how much of each node is requested."""
        nodes, pods = await asyncio.gather(
            self._call("nodes", self._core.list_node),
            self._call("pods", self._core.list_pod_for_all_namespaces),
        )
        cpu: dict[str, float] = {}
        memory: dict[str, float] = {}
        for pod in pods.items:
            node = pod.spec.node_name
            if node is None or pod.status.phase in ("Succeeded", "Failed"):
                continue
            for c in pod.spec.containers:
                requests = _resources(c)["requests"]
                cpu[node] = cpu.get(node, 0) + float(parse_quantity(requests.get("cpu", 0)))
                memory[node] = memory.get(node, 0) + float(
                    parse_quantity(requests.get("memory", 0))
                )
        wanted = ("Ready", "MemoryPressure", "DiskPressure", "PIDPressure")
        rows = []
        for n in nodes.items:
            name = n.metadata.name
            allocatable = n.status.allocatable or {}
            rows.append(
                {
                    "name": name,
                    "conditions": {
                        c.type: c.status for c in n.status.conditions or [] if c.type in wanted
                    },
                    "cpu_cores": {
                        "allocatable": round(float(parse_quantity(allocatable.get("cpu", 0))), 2),
                        "requested": round(cpu.get(name, 0), 2),
                    },
                    "memory_mib": {
                        "allocatable": _mib(float(parse_quantity(allocatable.get("memory", 0)))),
                        "requested": _mib(memory.get(name, 0)),
                    },
                }
            )
        return {"ok": True, "nodes": rows}


def _mib(value: float) -> int:
    return round(value / 1024**2)


def _owner(obj: Any, kind: str) -> str | None:
    return next((r.name for r in obj.metadata.owner_references or [] if r.kind == kind), None)


def _diff(new: list[Any], old: list[Any] | None) -> dict[str, Any]:
    """What changed between two pod templates. Env values are compared but never returned."""

    def env(containers: list[Any]) -> dict[str, Any]:
        return {e.name: (e.value, e.value_from) for c in containers for e in c.env or []}

    def probes(containers: list[Any]) -> list[Any]:
        return [(c.name, c.readiness_probe, c.liveness_probe) for c in containers]

    def resources(containers: list[Any]) -> dict[str, Any]:
        return {c.name: _resources(c) for c in containers}

    before, after = env(old if old is not None else new), env(new)
    base = old if old is not None else new
    return {
        "env_names_added": sorted(after.keys() - before.keys()),
        "env_names_removed": sorted(before.keys() - after.keys()),
        # Not in DATA_MODEL 6.4: without it a wrong service URL is invisible (docs/adr/007).
        "env_names_changed": sorted(
            k for k in after.keys() & before.keys() if after[k] != before[k]
        ),
        "resources_changed": resources(new) != resources(base),
        "probes_changed": probes(new) != probes(base),
    }


# ─────────────────────────────── tool definitions ─────────────────────────────


class ListPodsArgs(BaseModel):
    """Arguments of list_pods."""

    namespace: K8sName
    deployment: K8sName | None = None


class PodLogsArgs(BaseModel):
    """Arguments of get_pod_logs."""

    namespace: K8sName
    pod: K8sName
    container: K8sName | None = None
    tail: int = Field(default=200, description="Lines from the end, 1 to 300.")
    previous: bool = Field(
        default=False, description="Logs of the previous, crashed instance of the container."
    )


class EventsArgs(BaseModel):
    """Arguments of get_events."""

    namespace: K8sName
    involved_object: K8sName | None = Field(
        default=None, description="Name of a pod, ReplicaSet or deployment."
    )


class DeploymentArgs(BaseModel):
    """Arguments of the per-deployment tools."""

    namespace: K8sName
    deployment: K8sName


class NoArgs(BaseModel):
    """For tools without arguments."""


def k8s_tools(reader: ClusterReader) -> list[Tool]:
    """The cluster read tools bound to `reader`, with the namespace allowlist applied."""

    def guarded(
        name: str, description: str, model: type[BaseModel], method: Callable[..., Any]
    ) -> Tool:
        async def fn(args: BaseModel) -> dict[str, Any]:
            values = args.model_dump()
            if "namespace" in values and values["namespace"] not in reader.namespaces:
                return {"ok": False, "error": "namespace not allowed"}
            try:
                result: dict[str, Any] = await method(**values)
            except K8sError as exc:
                return {"ok": False, "error": str(exc)}
            return result

        return Tool(name, description, model, fn)

    return [
        guarded(
            "list_pods",
            "List pods with phase, readiness, restarts and container states (waiting reason, last "
            "termination reason and exit code). Unhealthy pods come first.",
            ListPodsArgs,
            reader.list_pods,
        ),
        guarded(
            "get_pod_logs",
            "Read the last log lines of a pod. For restarting containers use previous=true to see "
            "why the last instance died.",
            PodLogsArgs,
            reader.get_pod_logs,
        ),
        guarded(
            "get_events",
            "List recent Kubernetes events, newest first: image pulls, failed probes, scheduling, "
            "scaling. Filter with involved_object.",
            EventsArgs,
            reader.get_events,
        ),
        guarded(
            "get_rollout_history",
            "List the last revisions of a deployment and what each one changed: images, env var "
            "names added/removed/changed, resources, probes.",
            DeploymentArgs,
            reader.get_rollout_history,
        ),
        guarded(
            "describe_deployment",
            "Show a deployment's replica counts, conditions, images, resources, probes and env var "
            "names (values are never shown).",
            DeploymentArgs,
            reader.describe_deployment,
        ),
        guarded(
            "get_node_conditions",
            "Show node readiness, pressure conditions, and allocatable versus requested CPU and "
            "memory.",
            NoArgs,
            reader.get_node_conditions,
        ),
    ]


POD_NAME = re.compile(r"^(.*)-[a-z0-9]{8,10}-[a-z0-9]{5}$")


def deployment_from_pod_name(pod: str) -> str | None:
    """Strip `-<replicaset hash>-<suffix>` from a pod name."""
    match = POD_NAME.match(pod)
    return match.group(1) if match else None
