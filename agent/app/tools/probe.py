"""probe_network: DNS, TCP and HTTP checks through the Go probe (F11)."""

from __future__ import annotations

from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, Field, model_validator

from app.tools.registry import Tool

TIMEOUT_S = 8  # above the probe's own timeouts


class ProbeArgs(BaseModel):
    """Arguments of probe_network."""

    kind: Literal["dns", "tcp", "http"]
    target: str = Field(
        min_length=1,
        max_length=300,
        description="Service name such as orders or orders.demo; for http also a full http:// URL.",
    )
    port: int | None = Field(default=None, ge=1, le=65535, description="Required for tcp.")

    @model_validator(mode="after")
    def _port_for_tcp(self) -> Self:
        if self.kind == "tcp" and self.port is None:
            raise ValueError("port is required for tcp")
        return self


def probe_tool(
    probe_url: str, namespaces: list[str], http_client: httpx.AsyncClient | None = None
) -> Tool:
    """Build probe_network. Bare service names mean the first target namespace."""
    client = http_client or httpx.AsyncClient(timeout=TIMEOUT_S)

    def qualify(host: str) -> str:
        # The probe runs in another namespace, where `orders` alone would not resolve.
        return host if "." in host else f"{host}.{namespaces[0]}"

    async def probe_network(args: ProbeArgs) -> dict[str, Any]:
        params: dict[str, str | int] = {}
        if args.kind == "dns":
            params["host"] = qualify(args.target)
        elif args.kind == "tcp":
            params |= {"host": qualify(args.target), "port": args.port or 0}
        elif args.target.startswith("http://"):
            try:
                url = httpx.URL(args.target)
                params["url"] = str(url.copy_with(host=qualify(url.host)))
            except httpx.InvalidURL:
                return {"ok": False, "error": "invalid url"}
        else:
            params["url"] = f"http://{qualify(args.target)}:{args.port or 8000}/healthz"
        try:
            response = await client.get(f"{probe_url}/{args.kind}", params=params)
            result = response.json()
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "error": "probe unavailable"}
        if not isinstance(result, dict):
            return {"ok": False, "error": "probe unavailable"}
        return {**result, "ok": bool(result.get("ok"))}

    return Tool(
        "probe_network",
        "Check from inside the cluster whether a service name resolves (dns), accepts connections "
        "(tcp, needs port) or answers (http). Tells a wrong name from a dependency that is down. "
        "ok=false means that the check failed, which is evidence, not a tool problem.",
        ProbeArgs,
        probe_network,
    )
