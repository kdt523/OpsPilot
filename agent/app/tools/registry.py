"""Tool registry: Gemini-ready schemas, argument validation, output shaping (F6, F9).

`ToolRegistry.run` never raises: every failure becomes `{"ok": false, "error": ...}`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app import metrics
from app.llm.base import ToolSpec
from app.logging import get_logger
from app.redact import redact_obj

log = get_logger(__name__)

MAX_RESULT_CHARS = 6000
_KEEP = {
    "type",
    "description",
    "enum",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "pattern",
}


def flatten_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic JSON schema reduced to what Gemini function declarations accept.

    Inlines `$ref`, turns `X | None` into X with `nullable: true`, drops everything unsupported.
    """
    root = model.model_json_schema()
    defs = root.get("$defs", {})

    def walk(node: dict[str, Any]) -> dict[str, Any]:
        if ref := node.get("$ref"):
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            return walk({**defs[ref.rsplit("/", 1)[-1]], **siblings})
        if options := node.get("anyOf"):
            real = [o for o in options if o.get("type") != "null"]
            if len(real) != 1:
                raise ValueError("only `X | None` unions are supported in tool schemas")
            siblings = {k: v for k, v in node.items() if k != "anyOf"}
            out = walk({**real[0], **siblings})
            if len(real) < len(options):
                out["nullable"] = True
            return out
        out = {k: v for k, v in node.items() if k in _KEEP}
        if "const" in node:
            out["enum"] = [node["const"]]
        if "properties" in node:
            out["properties"] = {k: walk(v) for k, v in node["properties"].items()}
            out["required"] = list(node.get("required", []))
        if "items" in node:
            out["items"] = walk(node["items"])
        return out

    return walk(root)


@dataclass(frozen=True)
class Tool:
    """A read tool: an args model plus an async function taking that model."""

    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[Any], Awaitable[dict[str, Any]]]

    @property
    def spec(self) -> ToolSpec:
        """The declaration sent to the model."""
        return ToolSpec(self.name, self.description, flatten_schema(self.args_model))


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def shape(result: dict[str, Any], limit: int = MAX_RESULT_CHARS) -> dict[str, Any]:
    """Redact, then trim list fields from the end until the JSON fits in `limit` characters.

    Exception: `lines` (pod logs) loses its oldest entries, because the newest matter most.
    """
    out: dict[str, Any] = redact_obj(result)
    size = len(_dumps(out))
    if size <= limit:
        return out
    out["truncated"] = True
    size += len(', "truncated": true')
    # Measure each item once; ", " separates items in the JSON.
    items = {k: [len(_dumps(i)) + 2 for i in v] for k, v in out.items() if isinstance(v, list)}
    totals = {k: sum(sizes) for k, sizes in items.items()}
    cut = dict.fromkeys(items, 0)
    while size > limit:
        key = max((k for k in items if cut[k] < len(items[k])), key=totals.__getitem__, default="")
        if not key:
            break
        dropped = items[key][cut[key] if key == "lines" else -1 - cut[key]]
        cut[key] += 1
        totals[key] -= dropped
        size -= dropped
    for key, n in cut.items():
        kept = out[key][n:] if key == "lines" else out[key][: len(out[key]) - n]
        if n and not kept:  # even one item was too big: show the start of it
            kept = [_dumps(out[key][-1 if key == "lines" else 0])[: limit // 2] + "…"]
        out[key] = kept
    text = _dumps(out)
    if len(text) > limit:
        return {"ok": out.get("ok", True), "truncated": True, "text": text[: limit // 2]}
    return out


class ToolRegistry:
    """The set of tools offered to the agent."""

    def __init__(self, tools: Sequence[Tool]) -> None:
        self._tools = {t.name: t for t in tools}

    @property
    def specs(self) -> list[ToolSpec]:
        """Declarations for every registered tool."""
        return [t.spec for t in self._tools.values()]

    async def run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Validate, execute, redact and shape. Never raises."""
        start = time.monotonic()
        tool = self._tools.get(name)
        if tool is None:
            # The name is model output, so it must not become a metric label.
            return {"ok": False, "error": f"unknown tool {name[:64]!r}"}
        try:
            result = await tool.fn(tool.args_model.model_validate(args))
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'args'}: {e['msg']}" for e in exc.errors()
            )
            result = {"ok": False, "error": f"invalid arguments: {problems}"[:1000]}
        except Exception as exc:
            log.exception("tool_failed", tool=name)
            result = {"ok": False, "error": f"internal tool error: {type(exc).__name__}"}
        shaped = shape(result)
        ok = bool(shaped.get("ok"))
        metrics.tool_calls_total.labels(name, str(ok).lower()).inc()
        metrics.tool_latency_seconds.labels(name).observe(time.monotonic() - start)
        return shaped


def result_json(result: dict[str, Any]) -> str:
    """The shaped result as stored in `agent_steps.result_excerpt`."""
    return _dumps(result)
