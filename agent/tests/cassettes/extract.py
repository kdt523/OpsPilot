"""Cuts one investigation out of a recording, for tests/integration/test_replay.py.

Record with a live model, then copy the file out of the worker before the pod is replaced:

    make opspilot HELM_ARGS='--set evalMode=true --set llm.mode=record'
    make chaos SCENARIO=bad-image-tag
    kubectl -n opspilot exec deploy/opspilot-worker -- cat /tmp/cassette.json > recording.json
    cd agent && uv run python tests/cassettes/extract.py recording.json --list
    uv run python tests/cassettes/extract.py recording.json 705ac211 bad-image-tag

The key of a turn covers the system prompt, the tool names and the conversation so far. After a
change to any of them the replay tests fail with CassetteMiss, and the cassettes are recorded again.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def investigations(recording: dict[str, Any]) -> list[dict[str, Any]]:
    """The recording split into investigations, by matching call ids with their answers."""
    found: list[dict[str, Any]] = []
    waiting: dict[str, dict[str, Any]] = {}
    for key, entry in recording.items():
        parts = entry["answers"]["parts"]
        ids = [p["function_response"]["id"] for p in parts if "function_response" in p]
        if ids:
            chain = waiting.pop(ids[0], None)
            if chain is None:
                continue
        else:
            found.append(chain := {})
        chain[key] = entry
        if entry["tool_calls"]:
            waiting[entry["tool_calls"][0]["id"]] = chain
    return found


def main() -> None:
    """See the module docstring."""
    recording = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    for chain in investigations(recording):
        key = next(iter(chain))
        if sys.argv[2] == "--list":
            calls = [c["name"] for e in chain.values() for c in e["tool_calls"]]
            alert = chain[key]["answers"]["parts"][0]["text"].splitlines()[1:3]
            print(key[:8], *alert, " > ".join(calls), sep="\n  ")
        elif key.startswith(sys.argv[2]):
            path = Path(__file__).parent / f"{sys.argv[3]}.json"
            text = json.dumps(chain, indent=2, ensure_ascii=False) + "\n"
            path.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
