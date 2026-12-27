"""Hand-written fakes shared by the unit tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from kubernetes import client as k8s
from kubernetes.client.exceptions import ApiException

from app.llm.base import LLMTurn, ToolCall, ToolSpec

NOW = datetime(2026, 10, 3, 10, 17, 40, tzinfo=UTC)


class FakeClock:
    """Time that only moves when told to, or when something sleeps on it."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeRedis:
    """The few commands the unit-tested code uses. Streams are covered by integration tests."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.streams: dict[str, list[dict[str, str]]] = {}
        self.fail_on: set[str] = set()

    def _check(self, command: str) -> None:
        if command in self.fail_on:
            from redis.exceptions import ConnectionError

            raise ConnectionError(f"{command} failed")

    async def get(self, key: str) -> Any:
        self._check("get")
        return self.data.get(key)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> Any:
        self._check("set")
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        return sum(self.data.pop(k, None) is not None for k in keys)

    async def xadd(self, stream: str, fields: dict[str, str], **_: Any) -> str:
        self._check("xadd")
        self.streams.setdefault(stream, []).append(fields)
        return f"{len(self.streams[stream])}-0"

    async def zrem(self, key: str, member: str) -> int:
        return int(self.data.get(key, {}).pop(member, None) is not None)

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)


class FakePipeline:
    """Queues commands and applies them on execute()."""

    def __init__(self, redis: FakeRedis) -> None:
        self._data = redis.data
        self._ops: list[Callable[[], Any]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def _ranked(self, key: str) -> list[tuple[str, float]]:
        return sorted(self._data.get(key, {}).items(), key=lambda kv: (kv[1], kv[0]))

    def incr(self, key: str) -> None:
        def op() -> int:
            self._data[key] = int(self._data.get(key, 0)) + 1
            return int(self._data[key])

        self._ops.append(op)

    def expire(self, key: str, seconds: int) -> None:
        self._ops.append(lambda: True)

    def zremrangebyscore(self, key: str, low: str, high: float) -> None:
        def op() -> int:
            kept = {m: s for m, s in self._data.get(key, {}).items() if s > high}
            removed = len(self._data.get(key, {})) - len(kept)
            self._data[key] = kept
            return removed

        self._ops.append(op)

    def zadd(self, key: str, mapping: dict[str, float]) -> None:
        self._ops.append(lambda: self._data.setdefault(key, {}).update(mapping))

    def zcard(self, key: str) -> None:
        self._ops.append(lambda: len(self._data.get(key, {})))

    def zrange(self, key: str, start: int, stop: int, withscores: bool = False) -> None:
        self._ops.append(lambda: self._ranked(key)[start : stop + 1])

    async def execute(self) -> list[Any]:
        return [op() for op in self._ops]


def turn(
    *calls: tuple[str, dict[str, Any]],
    text: str | None = None,
    model: str = "fake",
    tokens: int = 10,
) -> LLMTurn:
    """An LLMTurn requesting `calls`."""
    tool_calls = [ToolCall(f"c{i}", name, args) for i, (name, args) in enumerate(calls)]
    raw = {"role": "model", "calls": [c.name for c in tool_calls], "text": text}
    return LLMTurn(text, tool_calls, model, tokens, tokens, 0, 5, raw)


class FakeLLM:
    """Plays a script of turns or exceptions and records what it was sent."""

    model = "fake"

    def __init__(self, *script: LLMTurn | Exception) -> None:
        self.script = list(script)
        self.requests: list[tuple[list[Any], list[str]]] = []

    def user_message(self, text: str) -> Any:
        return {"role": "user", "text": text}

    def tool_results_message(self, results: Sequence[tuple[ToolCall, dict[str, Any]]]) -> Any:
        return {"role": "tool", "results": [(c.name, r) for c, r in results]}

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        self.requests.append((list(history), [t.name for t in tools]))
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return step


def diagnosis_args(**overrides: Any) -> dict[str, Any]:
    """Valid submit_diagnosis arguments (DATA_MODEL 6.5)."""
    return {
        "category": "image_pull",
        "root_cause": "Deployment orders was updated to image tag 'does-not-exist'.",
        "confidence": 0.93,
        "evidence": ["Pod orders-x waiting: ImagePullBackOff"],
        "proposed_actions": [
            {
                "tool": "rollout_undo",
                "namespace": "demo",
                "deployment": "orders",
                "to_revision": 5,
                "rationale": "Revision 5 ran the working v1 image.",
            }
        ],
        "summary": "orders is stuck on a non-existent image tag.",
        **overrides,
    }


# ───────────────────────────── kubernetes objects ─────────────────────────────


def ago(**delta: float) -> datetime:
    return NOW - timedelta(**delta)


def container(
    image: str = "shop:v1",
    env: dict[str, str] | None = None,
    memory: str = "256Mi",
    probe: str = "/healthz",
    name: str = "shop",
) -> k8s.V1Container:
    return k8s.V1Container(
        name=name,
        image=image,
        env=[k8s.V1EnvVar(name=k, value=v) for k, v in (env or {}).items()],
        resources=k8s.V1ResourceRequirements(
            requests={"cpu": "50m", "memory": "64Mi"}, limits={"memory": memory}
        ),
        readiness_probe=k8s.V1Probe(
            http_get=k8s.V1HTTPGetAction(path=probe, port=8000), period_seconds=5
        ),
    )


def template(*containers: k8s.V1Container) -> k8s.V1PodTemplateSpec:
    return k8s.V1PodTemplateSpec(spec=k8s.V1PodSpec(containers=list(containers)))


def deployment(name: str = "orders", revision: int = 6, **c: Any) -> k8s.V1Deployment:
    return k8s.V1Deployment(
        metadata=k8s.V1ObjectMeta(
            name=name,
            uid=f"uid-{name}",
            annotations={"deployment.kubernetes.io/revision": str(revision)},
        ),
        spec=k8s.V1DeploymentSpec(
            replicas=1,
            selector=k8s.V1LabelSelector(match_labels={"app": name}),
            strategy=k8s.V1DeploymentStrategy(type="RollingUpdate"),
            template=template(container(**c)),
        ),
        status=k8s.V1DeploymentStatus(
            replicas=2, ready_replicas=1, updated_replicas=1, available_replicas=1
        ),
    )


def replica_set(
    name: str, revision: int, created: datetime, owner: str = "orders", **c: Any
) -> k8s.V1ReplicaSet:
    return k8s.V1ReplicaSet(
        metadata=k8s.V1ObjectMeta(
            name=name,
            creation_timestamp=created,
            annotations={"deployment.kubernetes.io/revision": str(revision)},
            owner_references=[
                k8s.V1OwnerReference(
                    api_version="apps/v1", kind="Deployment", name=owner, uid=f"uid-{owner}"
                )
            ],
        ),
        spec=k8s.V1ReplicaSetSpec(
            selector=k8s.V1LabelSelector(), template=template(container(**c))
        ),
    )


def pod(
    name: str,
    created: datetime = NOW,
    waiting: str | None = None,
    restarts: int = 0,
    owner: str | None = None,
    app: str = "orders",
    containers: Sequence[k8s.V1Container] | None = None,
    last_exit: tuple[str, int] | None = None,
    node: str = "node-0",
) -> k8s.V1Pod:
    state = (
        k8s.V1ContainerState(
            waiting=k8s.V1ContainerStateWaiting(reason=waiting, message=f"{waiting} message")
        )
        if waiting
        else k8s.V1ContainerState(running=k8s.V1ContainerStateRunning())
    )
    last = (
        k8s.V1ContainerState(
            terminated=k8s.V1ContainerStateTerminated(
                reason=last_exit[0], exit_code=last_exit[1], finished_at=NOW
            )
        )
        if last_exit
        else None
    )
    owners = (
        [k8s.V1OwnerReference(api_version="apps/v1", kind="ReplicaSet", name=owner, uid="rs")]
        if owner
        else None
    )
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(
            name=name, creation_timestamp=created, labels={"app": app}, owner_references=owners
        ),
        spec=k8s.V1PodSpec(containers=list(containers or [container()]), node_name=node),
        status=k8s.V1PodStatus(
            phase="Pending" if waiting else "Running",
            container_statuses=[
                k8s.V1ContainerStatus(
                    name="shop",
                    image="shop",
                    image_id="",
                    ready=waiting is None,
                    restart_count=restarts,
                    state=state,
                    last_state=last,
                )
            ],
        ),
    )


def event(
    obj: str, note: str, seen: datetime, type_: str = "Warning", count: int = 1
) -> k8s.EventsV1Event:
    return k8s.EventsV1Event(
        metadata=k8s.V1ObjectMeta(name=f"{obj}.{note}", creation_timestamp=seen),
        event_time=seen,
        reason="Failed" if type_ == "Warning" else "Scheduled",
        note=note,
        type=type_,
        deprecated_count=count,
        deprecated_last_timestamp=seen,
        regarding=k8s.V1ObjectReference(kind="Pod", name=obj),
    )


class FakeCluster:
    """Stands in for CoreV1Api, AppsV1Api and EventsV1Api at once."""

    def __init__(
        self,
        pods: Sequence[k8s.V1Pod] = (),
        deployments: Sequence[k8s.V1Deployment] = (),
        replica_sets: Sequence[k8s.V1ReplicaSet] = (),
        events: Sequence[k8s.EventsV1Event] = (),
        nodes: Sequence[k8s.V1Node] = (),
        namespaces: Sequence[str] = ("demo",),
        logs: str | bytes | Exception = "",
    ) -> None:
        self.pods, self.replica_sets = list(pods), list(replica_sets)
        self.deployments, self.events = list(deployments), list(events)
        self.nodes, self.namespaces, self.logs = list(nodes), namespaces, logs
        self.log_calls: list[dict[str, Any]] = []

    @staticmethod
    def _find(items: Sequence[Any], name: str) -> Any:
        for item in items:
            if item.metadata.name == name:
                return item
        raise ApiException(status=404, reason="Not Found")

    def read_namespace(self, name: str, **_: Any) -> Any:
        if name not in self.namespaces:
            raise ApiException(status=404, reason="Not Found")
        return object()

    def read_namespaced_deployment(self, name: str, namespace: str, **_: Any) -> Any:
        return self._find(self.deployments, name)

    def read_namespaced_replica_set(self, name: str, namespace: str, **_: Any) -> Any:
        return self._find(self.replica_sets, name)

    def read_namespaced_pod(self, name: str, namespace: str, **_: Any) -> Any:
        return self._find(self.pods, name)

    def read_namespaced_pod_log(self, name: str, namespace: str, **kwargs: Any) -> Any:
        self.log_calls.append(kwargs)
        if isinstance(self.logs, Exception):
            raise self.logs
        body = self.logs if isinstance(self.logs, bytes) else self.logs.encode()
        if kwargs.get("_preload_content", True):
            return str(body)  # what kubernetes 36 really does
        return SimpleNamespace(data=body)

    def list_namespaced_pod(
        self, namespace: str, label_selector: str | None = None, **_: Any
    ) -> Any:
        wanted = dict(p.split("=") for p in label_selector.split(",")) if label_selector else {}
        items = [p for p in self.pods if wanted.items() <= (p.metadata.labels or {}).items()]
        return k8s.V1PodList(items=items)

    def list_pod_for_all_namespaces(self, **_: Any) -> Any:
        return k8s.V1PodList(items=self.pods)

    def list_namespaced_replica_set(self, namespace: str, **_: Any) -> Any:
        return k8s.V1ReplicaSetList(items=self.replica_sets)

    def list_namespaced_event(self, namespace: str, **_: Any) -> Any:
        return k8s.EventsV1EventList(items=self.events)

    def list_node(self, **_: Any) -> Any:
        return k8s.V1NodeList(items=self.nodes)
