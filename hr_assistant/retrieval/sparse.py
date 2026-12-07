"""BM25 sparse vectors (FastEmbed ``Qdrant/bm25``), kept off the event loop.

The model is downloaded from HuggingFace on first use and cached by
FastEmbed. Qdrant applies IDF (``Modifier.IDF`` on the sparse vector), so
these vectors carry term frequencies only.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

import anyio

SparsePair = tuple[list[int], list[float]]


class Bm25Encoder:
    """Lazily builds the FastEmbed BM25 model once, under a thread lock."""

    def __init__(self, model_name: str = "Qdrant/bm25") -> None:
        self._model_name = model_name
        self._model: Any | None = None
        self._lock = threading.Lock()

    def _get_model(self) -> Any:
        with self._lock:
            if self._model is None:
                from fastembed import SparseTextEmbedding

                self._model = SparseTextEmbedding(model_name=self._model_name)
            return self._model

    async def embed_documents(self, texts: Sequence[str]) -> list[SparsePair]:
        return await anyio.to_thread.run_sync(self._embed_documents, list(texts))

    async def embed_query(self, text: str) -> SparsePair:
        return await anyio.to_thread.run_sync(self._embed_query, text)

    def _embed_documents(self, texts: list[str]) -> list[SparsePair]:
        return [self._to_pair(item) for item in self._get_model().embed(texts)]

    def _embed_query(self, text: str) -> SparsePair:
        return self._to_pair(next(iter(self._get_model().query_embed(text))))

    @staticmethod
    def _to_pair(vector: Any) -> SparsePair:
        return [int(i) for i in vector.indices], [float(v) for v in vector.values]
