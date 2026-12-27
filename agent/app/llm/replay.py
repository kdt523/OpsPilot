"""Record/replay cassettes so agent tests are deterministic and offline (F6)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from google.genai import types

from app.llm import gemini
from app.llm.base import LLMError, LLMTurn, ModelClient, ToolCall, ToolSpec

_FILE_LOCK = threading.Lock()


class CassetteMiss(LLMError):
    """Replay was asked for a request that was never recorded."""


def _serialize(message: Any) -> Any:
    if isinstance(message, types.Content):
        return message.model_dump(mode="json", exclude_none=True)
    return message


def cassette_key(model: str, system: str, history: list[Any], tools: Sequence[ToolSpec]) -> str:
    """sha256 over everything that determines the model's answer."""
    request = {
        "model": model,
        "system": system,
        "tools": [t.name for t in tools],
        "history": [_serialize(m) for m in history],
    }
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


class RecordingLLM:
    """Wraps a live model and saves every turn to a cassette file."""

    def __init__(self, inner: ModelClient, path: Path) -> None:
        self.model = inner.model
        self._inner = inner
        self._path = path

    def user_message(self, text: str) -> Any:
        """Delegates to the wrapped client."""
        return self._inner.user_message(text)

    def tool_results_message(self, results: Sequence[tuple[ToolCall, dict[str, Any]]]) -> Any:
        """Delegates to the wrapped client."""
        return self._inner.tool_results_message(results)

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        """Call the live model, then persist the turn."""
        key = cassette_key(self.model, system, history, tools)
        turn = await self._inner.generate(system=system, history=history, tools=tools)
        await asyncio.to_thread(self._save, key, turn, _serialize(history[-1]))
        return turn

    def _save(self, key: str, turn: LLMTurn, answers: Any) -> None:
        with _FILE_LOCK:  # two investigations may finish a turn at the same moment
            self._write(key, turn, answers)

    def _write(self, key: str, turn: LLMTurn, answers: Any) -> None:
        data = _load(self._path)
        data[key] = {
            # The message this turn answers: lets a replay test rebuild the tool results too.
            "answers": answers,
            "text": turn.text,
            "tool_calls": [{"id": c.id, "name": c.name, "args": c.args} for c in turn.tool_calls],
            "model": turn.model,
            "tokens_in": turn.tokens_in,
            "tokens_out": turn.tokens_out,
            "tokens_thinking": turn.tokens_thinking,
            "latency_ms": turn.latency_ms,
            "raw": _serialize(turn.raw),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )


class ReplayLLM:
    """Answers from a cassette; never touches the network."""

    user_message = staticmethod(gemini.user_message)
    tool_results_message = staticmethod(gemini.tool_results_message)

    def __init__(self, models: Sequence[str], path: Path) -> None:
        self._models = models
        self._path = path
        self._data = _load(path)

    async def generate(
        self, *, system: str, history: list[Any], tools: Sequence[ToolSpec]
    ) -> LLMTurn:
        """Return the recorded turn, or raise CassetteMiss with enough context to re-record."""
        for model in self._models:  # a recording may have failed over mid-investigation
            entry = self._data.get(cassette_key(model, system, history, tools))
            if entry:
                return LLMTurn(
                    **{
                        **{k: v for k, v in entry.items() if k != "answers"},
                        "tool_calls": [ToolCall(**c) for c in entry["tool_calls"]],
                        "raw": types.Content.model_validate(entry["raw"]),
                    }
                )
        key = cassette_key(self._models[0], system, history, tools)
        last = json.dumps(_serialize(history[-1]) if history else None)[:500]
        raise CassetteMiss(f"{self._path.name}: no recording for {key}; last message: {last}")


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data
