"""Runbook knowledge base: indexing, vector search and the search_runbooks tool (F10)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.db.models import RunbookChunk, utcnow
from app.db.session import Sessions
from app.embeddings import BATCH_SIZE, Embedder
from app.logging import get_logger
from app.tools.registry import Tool

log = get_logger(__name__)

MAX_CONTENT = 800
ACTIONABLE = ("Checks", "Fix")
_INDEX_LOCK = 0x0B5B00C  # pg advisory lock id: one indexer at a time


@dataclass(frozen=True)
class Chunk:
    """One `## ` section of a runbook."""

    runbook: str
    title: str
    heading: str
    content: str

    @property
    def text(self) -> str:
        """What gets embedded."""
        return f"{self.title} — {self.heading}\n{self.content}"

    @property
    def sha(self) -> str:
        """Changes whenever the chunk must be embedded again."""
        raw = "\0".join((self.title, self.heading, self.content))
        return hashlib.sha256(raw.encode()).hexdigest()


def parse_runbook(name: str, markdown: str) -> list[Chunk]:
    """Split a runbook on its `## ` headings."""
    title, heading, body = name, None, []  # type: str, str | None, list[str]
    chunks: list[Chunk] = []

    def flush() -> None:
        content = "\n".join(body).strip()
        if heading and content:
            chunks.append(Chunk(name, title, heading, content))

    for line in markdown.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
        elif line.startswith("## "):
            flush()
            heading, body = line[3:].strip(), []
        else:
            body.append(line)
    flush()
    return chunks


class KnowledgeBase:
    """Runbooks stored as pgvector chunks."""

    def __init__(self, sessions: Sessions, embedder: Embedder, directory: Path) -> None:
        self._sessions = sessions
        self._embedder = embedder
        self._directory = directory

    async def reindex(self) -> dict[str, int]:
        """Bring the table in line with the files. Unchanged chunks are not embedded again."""
        # Kubernetes mounts ConfigMaps through a hidden `..data` directory; glob skips it.
        files = sorted(self._directory.glob("*.md"))
        if not files:
            raise FileNotFoundError(f"no runbooks in {self._directory}")
        chunks = {
            (c.runbook, c.heading): c
            for f in files
            for c in parse_runbook(f.name, f.read_text(encoding="utf-8"))
        }
        async with self._sessions() as session:
            await session.execute(select(func.pg_advisory_xact_lock(_INDEX_LOCK)))
            rows = await session.execute(
                select(RunbookChunk.runbook, RunbookChunk.heading, RunbookChunk.content_sha)
            )
            stored = {(runbook, heading): sha for runbook, heading, sha in rows}
            changed = [c for key, c in chunks.items() if stored.get(key) != c.sha]
            for start in range(0, len(changed), BATCH_SIZE):
                batch = changed[start : start + BATCH_SIZE]
                vectors = await self._embedder.embed([c.text for c in batch])
                values = [
                    {
                        "runbook": c.runbook,
                        "title": c.title,
                        "heading": c.heading,
                        "content": c.content,
                        "content_sha": c.sha,
                        "embedding": vector,
                        "updated_at": utcnow(),
                    }
                    for c, vector in zip(batch, vectors, strict=True)
                ]
                upsert = insert(RunbookChunk).values(values)
                columns = ("title", "content", "content_sha", "embedding", "updated_at")
                await session.execute(
                    upsert.on_conflict_do_update(
                        index_elements=["runbook", "heading"],
                        set_={name: upsert.excluded[name] for name in columns},
                    )
                )
            gone = list(stored.keys() - chunks.keys())
            if gone:
                await session.execute(
                    delete(RunbookChunk).where(
                        tuple_(RunbookChunk.runbook, RunbookChunk.heading).in_(gone)
                    )
                )
            await session.commit()
        result = {
            "files": len(files),
            "chunks": len(chunks),
            "embedded": len(changed),
            "deleted": len(gone),
        }
        log.info("runbooks_indexed", **result)
        return result

    async def search(self, query: str, k: int = 3) -> list[dict[str, Any]]:
        """The k closest chunks, plus Checks and Fix of the best runbook if they are not in it."""
        [vector] = await self._embedder.embed([query])
        distance = RunbookChunk.embedding.cosine_distance(vector).label("distance")
        async with self._sessions() as session:
            # hnsw.ef_search defaults to 40, which can miss neighbours in a table this small.
            await session.execute(text("SET LOCAL hnsw.ef_search = 200"))
            hits = list(
                (await session.execute(select(RunbookChunk, distance).order_by(distance).limit(k)))
                .tuples()
                .all()
            )
            if hits:
                best = hits[0][0].runbook
                have = {c.heading for c, _ in hits if c.runbook == best}
                missing = [h for h in ACTIONABLE if h not in have]
                extra = await session.execute(
                    select(RunbookChunk, distance).where(
                        RunbookChunk.runbook == best, RunbookChunk.heading.in_(missing)
                    )
                )
                hits += extra.tuples().all()
        return [
            {
                "runbook": chunk.runbook,
                "heading": chunk.heading,
                "score": round(1 - d, 3),
                "content": chunk.content[:MAX_CONTENT],
            }
            for chunk, d in hits
        ]


class SearchRunbooksArgs(BaseModel):
    """Arguments of search_runbooks."""

    query: str = Field(
        min_length=3, max_length=300, description="The symptom or error text, in plain words."
    )
    k: int = Field(default=3, ge=1, le=5)


def runbooks_tool(knowledge: KnowledgeBase) -> Tool:
    """Build search_runbooks."""

    async def search_runbooks(args: SearchRunbooksArgs) -> dict[str, Any]:
        results = await knowledge.search(args.query, args.k)
        if not results:
            return {"ok": True, "results": [], "note": "no runbooks are indexed"}
        return {"ok": True, "results": results}

    return Tool(
        "search_runbooks",
        "Search the team's runbooks by symptom, error message or hypothesis. Returns the best "
        "matching sections, including the checks to run and the fix the team recommends.",
        SearchRunbooksArgs,
        search_runbooks,
    )
