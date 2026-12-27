"""Local sentence embeddings with fastembed (F10). No API calls, no quota.

`python -m app.embeddings <dir>` downloads the model, for the image build and for CI.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Sequence
from typing import Any, Protocol

from app.config import Settings

MODEL = "BAAI/bge-small-en-v1.5"  # 384 dimensions, normalized vectors
BATCH_SIZE = 16


class Embedder(Protocol):
    """Turns texts into vectors."""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FastEmbedder:
    """Loads the ONNX model once, on first use, and runs it in a thread."""

    def __init__(self, cache_dir: str = "", offline: bool = False) -> None:
        self._cache_dir = cache_dir or None
        self._offline = offline
        self._model: Any = None
        self._lock = threading.Lock()

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in order."""
        return await asyncio.to_thread(self._embed, list(texts))

    def _embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:  # one inference at a time keeps memory and CPU within the pod limits
            if self._model is None:
                from fastembed import TextEmbedding  # slow import; only needed here

                self._model = TextEmbedding(
                    MODEL,
                    cache_dir=self._cache_dir,
                    threads=2,
                    local_files_only=self._offline,
                )
            return [v.tolist() for v in self._model.embed(texts, batch_size=BATCH_SIZE)]


def make_embedder(settings: Settings) -> FastEmbedder:
    """With a configured cache directory the model ships with the image: never download."""
    return FastEmbedder(settings.embedding_cache, offline=bool(settings.embedding_cache))


if __name__ == "__main__":
    FastEmbedder(sys.argv[1])._embed(["warm up"])
