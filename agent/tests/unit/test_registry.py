"""Schema flattening and the never-raise contract (F6, F9)."""

import json
from typing import Any

import pytest
from google.genai import types
from pydantic import BaseModel

from app.agent.schemas import Diagnosis
from app.tools.k8s_read import ClusterReader, k8s_tools
from app.tools.metrics import metrics_tool
from app.tools.registry import Tool, ToolRegistry, flatten_schema
from tests.fakes import FakeCluster


def test_diagnosis_schema_is_flat() -> None:
    schema = flatten_schema(Diagnosis)
    text = json.dumps(schema)
    for unsupported in ("$ref", "$defs", "anyOf", '"title"', '"default"'):
        assert unsupported not in text
    action = schema["properties"]["proposed_actions"]["items"]
    assert action["properties"]["to_revision"]["nullable"] is True
    assert action["properties"]["tool"]["enum"] == ["rollout_restart", "rollout_undo", "scale"]
    assert "to_revision" not in action["required"]
    assert schema["properties"]["confidence"]["maximum"] == 1


def test_every_tool_schema_is_accepted_by_the_sdk() -> None:
    fake = FakeCluster()
    tools = [*k8s_tools(ClusterReader(fake, fake, fake, ["demo"])), metrics_tool("http://p", [])]
    specs = ToolRegistry(tools).specs
    assert {s.name for s in specs} == {
        "list_pods",
        "get_pod_logs",
        "get_events",
        "get_rollout_history",
        "describe_deployment",
        "get_node_conditions",
        "query_metrics",
    }
    for parameters in [*(s.parameters for s in specs), flatten_schema(Diagnosis)]:
        types.Schema.model_validate(parameters)


def test_real_unions_are_rejected() -> None:
    class Bad(BaseModel):
        x: int | str

    with pytest.raises(ValueError, match="unions"):
        flatten_schema(Bad)


class Args(BaseModel):
    n: int


async def test_run_never_raises() -> None:
    async def boom(_: Args) -> dict[str, Any]:
        raise RuntimeError("password=hunter2")

    registry = ToolRegistry([Tool("boom", "", Args, boom)])
    assert await registry.run("boom", {"n": 1}) == {
        "ok": False,
        "error": "internal tool error: RuntimeError",
    }
    bad = await registry.run("boom", {"n": "x"})
    assert bad["ok"] is False and "n:" in bad["error"]
    assert (await registry.run("nope", {}))["error"] == "unknown tool 'nope'"
