"""query_metrics (F8)."""

import json
from typing import Any

import httpx
import respx

from app.tools.metrics import metrics_tool, summarize
from app.tools.registry import ToolRegistry

URL = "http://prom/api/v1/query_range"


async def run(**args: Any) -> dict[str, Any]:
    return await ToolRegistry([metrics_tool("http://prom", ["demo"])]).run("query_metrics", args)


def matrix(*values: str) -> dict[str, Any]:
    series = {"metric": {"service": "orders"}, "values": [[i, v] for i, v in enumerate(values)]}
    return {"status": "success", "data": {"result": [series]}}


@respx.mock
async def test_injection_is_rejected_before_any_request() -> None:
    out = await run(template="error_rate", namespace="demo", service='orders"}) or vector(1')
    assert out["ok"] is False and "service" in out["error"]
    assert (await run(template="up", namespace="demo"))["ok"] is False
    assert (await run(template="restarts", namespace="kube-system"))["error"] == (
        "namespace not allowed"
    )
    assert not respx.calls


@respx.mock
async def test_substitution_and_summary() -> None:
    route = respx.get(URL).mock(httpx.Response(200, json=matrix("0", "0.1", "0.30001", "NaN")))
    out = await run(template="error_rate", namespace="demo", service="orders", minutes=10)
    assert out["series"] == [
        {"labels": {"service": "orders"}, "min": 0.0, "avg": 0.1333, "max": 0.3, "last": 0.3}
    ]
    params = route.calls[0].request.url.params
    assert 'namespace="demo",service=~"orders",status=~"5.."' in params["query"]
    assert params["step"] == "30s"
    assert round(float(params["end"]) - float(params["start"])) == 600
    json.dumps(out, allow_nan=False)


@respx.mock
async def test_missing_service_means_all() -> None:
    route = respx.get(URL).mock(httpx.Response(200, json=matrix("1")))
    await run(template="latency_p99", namespace="demo")
    assert 'service=~".*"' in route.calls[0].request.url.params["query"]


@respx.mock
async def test_empty_and_failing_prometheus() -> None:
    respx.get(URL).mock(httpx.Response(200, json={"status": "success", "data": {"result": []}}))
    out = await run(template="restarts", namespace="demo")
    assert out["ok"] is True and out["series"] == [] and out["note"].startswith("no data")
    respx.get(URL).mock(httpx.Response(400, json={"status": "error", "error": "bad query"}))
    assert (await run(template="restarts", namespace="demo"))["error"] == "prometheus: bad query"
    respx.get(URL).mock(side_effect=httpx.ConnectError("x"))
    assert (await run(template="restarts", namespace="demo"))["ok"] is False
    respx.get(URL).mock(side_effect=httpx.ReadTimeout("x"))
    assert (await run(template="restarts", namespace="demo"))["error"] == "prometheus timeout"


def test_series_are_capped_and_sorted_by_max() -> None:
    many = [{"metric": {"pod": str(i)}, "values": [[0, str(i)]]} for i in range(15)]
    out = summarize(many)
    assert [s["max"] for s in out] == [float(i) for i in range(14, 4, -1)]
