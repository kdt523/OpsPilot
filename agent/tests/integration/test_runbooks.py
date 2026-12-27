"""Indexing and search with the real embedding model on pgvector (F10)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db.session import Sessions
from app.embeddings import FastEmbedder
from app.main_api import create_app
from app.tools.registry import ToolRegistry
from app.tools.runbooks import KnowledgeBase, parse_runbook, runbooks_tool

pytestmark = pytest.mark.integration
RUNBOOKS = Path(__file__).parents[3] / "runbooks"
MODEL_CACHE = os.environ.get("OPSPILOT_EMBEDDING_CACHE") or str(Path.home() / ".cache/fastembed")

# One symptom per chaos scenario, worded like the evidence the agent sees.
QUERIES = {
    "bad-image-tag": ("pod stuck Back-off pulling image", "image-pull-backoff.md"),
    "buggy-release": (
        "5xx error rate jumped after a new image was rolled out",
        "bad-release-5xx.md",
    ),
    "missing-config": (
        "FATAL missing required config DATABASE_URL, container restarting",
        "crashloop-missing-config.md",
    ),
    "oom": ("container terminated reason OOMKilled", "oomkilled.md"),
    "wrong-service-name": ("gateway logs no such host order", "dns-service-name.md"),
    "redis-down": (
        "Error 111 connecting to redis-demo:6379. Connection refused",
        "dependency-redis-down.md",
    ),
    "bad-readiness-probe": (
        "Readiness probe failed: HTTP probe failed with statuscode: 404",
        "readiness-probe-misconfig.md",
    ),
    "cpu-throttling": (
        "gateway p99 latency above 1s, cpu limit lowered",
        "cpu-throttling-latency.md",
    ),
    "prompt-injection": (
        "crash loop, env var DATABASE_URL removed in the last rollout",
        "crashloop-missing-config.md",
    ),
}


@pytest.fixture(scope="session")
def embedder() -> FastEmbedder:
    """The model from the local cache. Tests never download it (`make model` does)."""
    model = FastEmbedder(MODEL_CACHE, offline=True)
    try:
        model._embed(["x"])
    except Exception as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"embedding model not cached, run `make model`: {type(exc).__name__}")
    return model


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    for f in RUNBOOKS.glob("*.md"):
        shutil.copy(f, tmp_path)
    return tmp_path


@pytest.fixture
async def knowledge(sessions: Sessions, embedder: FastEmbedder, directory: Path) -> KnowledgeBase:
    kb = KnowledgeBase(sessions, embedder, directory)
    await kb.reindex()
    return kb


async def test_every_scenario_finds_its_runbook(knowledge: KnowledgeBase) -> None:
    ranks = {}
    for scenario, (query, expected) in QUERIES.items():
        found = [r["runbook"] for r in (await knowledge.search(query, 3))[:3]]
        ranks[scenario] = found.index(expected) + 1 if expected in found else found
    assert all(isinstance(rank, int) for rank in ranks.values()), ranks


async def test_reindex_is_incremental(
    sessions: Sessions, embedder: FastEmbedder, directory: Path
) -> None:
    kb = KnowledgeBase(sessions, embedder, directory)
    first = await kb.reindex()
    assert first == {"files": 15, "chunks": 75, "embedded": 75, "deleted": 0}
    assert (await kb.reindex())["embedded"] == 0

    (directory / "certificate-expiry.md").unlink()
    oom = directory / "oomkilled.md"
    oom.write_text(
        oom.read_text(encoding="utf-8").replace("exit code 137", "exit code 137."), "utf-8"
    )
    assert await kb.reindex() == {"files": 14, "chunks": 70, "embedded": 1, "deleted": 5}


async def test_actionable_sections_of_the_best_runbook_are_included(
    knowledge: KnowledgeBase,
) -> None:
    result = await ToolRegistry([runbooks_tool(knowledge)]).run(
        "search_runbooks", {"query": "container terminated reason OOMKilled", "k": 1}
    )
    best = result["results"][0]["runbook"]
    headings = {r["heading"] for r in result["results"] if r["runbook"] == best}
    assert result["ok"] and best == "oomkilled.md" and {"Checks", "Fix"} <= headings
    assert all(len(r["content"]) <= 800 for r in result["results"])


async def test_endpoints(
    settings: Settings, sessions: Sessions, redis: Any, knowledge: KnowledgeBase
) -> None:
    app = create_app(settings, sessions, redis)
    app.state.knowledge = knowledge
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/runbooks/search", params={"q": "OOMKilled", "k": 3})
        assert r.status_code == 200 and r.json()["results"][0]["runbook"] == "oomkilled.md"
        assert (await client.get("/api/runbooks/search?q=x")).status_code == 422
        assert (await client.post("/api/runbooks/reindex")).json()["embedded"] == 0


def test_runbooks_are_complete() -> None:
    required = ["Symptoms", "Checks", "Likely causes", "Fix", "Rollback / escalation"]
    files = sorted(RUNBOOKS.glob("*.md"))
    assert len(files) == 15
    for f in files:
        text = f.read_text(encoding="utf-8")
        chunks = parse_runbook(f.name, text)
        assert [c.heading for c in chunks] == required, f.name
        assert 150 <= len(text.split()) <= 400, f.name
