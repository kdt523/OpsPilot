"""query_metrics: fixed PromQL templates only; the model never writes PromQL (F8)."""

from __future__ import annotations

import math
import time
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, Field

from app.tools.registry import Tool

STEP_S = 30
MAX_SERIES = 10
Name = Annotated[str, Field(pattern=r"^[a-z0-9-]+$")]

TEMPLATES: dict[str, str] = {
    "error_rate": (
        'sum by (service) (rate(http_requests_total{namespace="$ns",service=~"$svc",'
        'status=~"5.."}[1m])) / sum by (service) '
        '(rate(http_requests_total{namespace="$ns",service=~"$svc"}[1m]))'
    ),
    "latency_p99": (
        "histogram_quantile(0.99, sum by (le, service) "
        '(rate(http_request_duration_seconds_bucket{namespace="$ns",service=~"$svc"}[2m])))'
    ),
    "restarts": (
        'sum by (pod) (increase(kube_pod_container_status_restarts_total{namespace="$ns"}[5m]))'
    ),
    "memory_vs_limit": (
        'sum by (pod) (container_memory_working_set_bytes{namespace="$ns",container!=""}) / '
        'sum by (pod) (kube_pod_container_resource_limits{namespace="$ns",resource="memory"})'
    ),
    "cpu_throttling": (
        'sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{namespace="$ns"}[2m])) / '
        'sum by (pod) (rate(container_cpu_cfs_periods_total{namespace="$ns"}[2m]))'
    ),
    "upstream_errors": (
        'sum by (service, target) (rate(upstream_errors_total{namespace="$ns"}[2m]))'
    ),
}


class QueryMetricsArgs(BaseModel):
    """Arguments of query_metrics."""

    template: Literal[
        "error_rate",
        "latency_p99",
        "restarts",
        "memory_vs_limit",
        "cpu_throttling",
        "upstream_errors",
    ]
    namespace: Name
    service: Name | None = Field(
        default=None, description="Only for error_rate and latency_p99; omit for all services."
    )
    minutes: int = Field(default=15, ge=1, le=60)


def render(args: QueryMetricsArgs) -> str:
    """Substitute validated names into the template."""
    return (
        TEMPLATES[args.template]
        .replace("$ns", args.namespace)
        .replace("$svc", args.service or ".*")
    )


def _round(value: float) -> float:
    return float(f"{value:.4g}")


def summarize(matrix: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """min/avg/max/last per series, highest max first, at most MAX_SERIES."""
    out: list[dict[str, Any]] = []
    for series in matrix:
        # 0/0 ratios (no traffic) come back as NaN, which is not valid JSON.
        values = [v for _, raw in series.get("values", []) if math.isfinite(v := float(raw))]
        if not values:
            continue
        out.append(
            {
                "labels": {k: v for k, v in series.get("metric", {}).items() if k != "__name__"},
                "min": _round(min(values)),
                "avg": _round(sum(values) / len(values)),
                "max": _round(max(values)),
                "last": _round(values[-1]),
            }
        )
    out.sort(key=lambda s: s["max"], reverse=True)
    return out[:MAX_SERIES]


def metrics_tool(
    prometheus_url: str, namespaces: list[str], http_client: httpx.AsyncClient | None = None
) -> Tool:
    """Build query_metrics against one Prometheus."""
    client = http_client or httpx.AsyncClient(timeout=10)

    async def query_metrics(args: QueryMetricsArgs) -> dict[str, Any]:
        if args.namespace not in namespaces:
            return {"ok": False, "error": "namespace not allowed"}
        now = time.time()
        params: dict[str, str | float] = {
            "query": render(args),
            "start": now - args.minutes * 60,
            "end": now,
            "step": f"{STEP_S}s",
        }
        try:
            response = await client.get(f"{prometheus_url}/api/v1/query_range", params=params)
            body = response.json()
        except httpx.TimeoutException:
            return {"ok": False, "error": "prometheus timeout"}
        except (httpx.HTTPError, ValueError) as exc:
            return {"ok": False, "error": f"prometheus unavailable: {type(exc).__name__}"}
        if body.get("status") != "success":
            return {"ok": False, "error": f"prometheus: {body.get('error', response.status_code)}"}
        result: dict[str, Any] = {
            "ok": True,
            "template": args.template,
            "window_minutes": args.minutes,
            "series": summarize(body["data"]["result"]),
        }
        if not result["series"]:
            result["note"] = "no data (metric may not exist for this workload)"
        return result

    return Tool(
        "query_metrics",
        "Query Prometheus with a fixed template and get min/avg/max/last per series. error_rate "
        "and latency_p99 are per service; restarts, memory_vs_limit (1.0 = at the limit) and "
        "cpu_throttling (fraction of throttled periods) are per pod; upstream_errors shows which "
        "dependency a service fails to reach.",
        QueryMetricsArgs,
        query_metrics,
    )
