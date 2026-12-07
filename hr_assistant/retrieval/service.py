"""Hybrid retrieval: dense + BM25 → RRF (top 20) → Jina rerank (top 5).

Stage 5's ``hybrid_retrieve`` node calls :meth:`HybridRetriever.retrieve`.
``extra_filter`` is the hook where Stage 11 adds the user's audience filter.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

from qdrant_client.models import Filter

from hr_assistant.retrieval.hybrid import RankedHit, rrf_fuse
from hr_assistant.retrieval.vector_store import QdrantRepository

CANDIDATES = 20
TOP_K = 5


class RetrievalMode(StrEnum):
    DENSE = "dense"
    HYBRID = "hybrid"
    HYBRID_RERANK = "hybrid_rerank"


class QueryEmbedder(Protocol):
    async def embed_query(self, text: str) -> list[float]: ...


class SparseQueryEncoder(Protocol):
    async def embed_query(self, text: str) -> tuple[list[int], list[float]]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, hits: Sequence[RankedHit]) -> list[RankedHit]: ...


class HybridRetriever:
    def __init__(
        self,
        repository: QdrantRepository,
        dense_embedder: QueryEmbedder,
        sparse_encoder: SparseQueryEncoder,
        reranker: Reranker | None = None,
    ) -> None:
        self._repository = repository
        self._dense = dense_embedder
        self._sparse = sparse_encoder
        self._reranker = reranker

    async def retrieve(
        self,
        question: str,
        *,
        extra_filter: Filter | None = None,
        mode: RetrievalMode = RetrievalMode.HYBRID_RERANK,
    ) -> list[RankedHit]:
        """Return at most ``TOP_K`` searchable chunks for ``question``."""
        if mode is RetrievalMode.DENSE:
            vector = await self._dense.embed_query(question)
            points = await self._repository.query_dense(vector, limit=TOP_K, extra_filter=extra_filter)
            return rrf_fuse(points, limit=TOP_K)

        vector, (indices, values) = await asyncio.gather(
            self._dense.embed_query(question), self._sparse.embed_query(question)
        )
        dense_hits, sparse_hits = await asyncio.gather(
            self._repository.query_dense(vector, limit=CANDIDATES, extra_filter=extra_filter),
            self._repository.query_sparse(indices, values, limit=CANDIDATES, extra_filter=extra_filter),
        )
        fused = rrf_fuse(dense_hits, sparse_hits, limit=CANDIDATES)
        if mode is RetrievalMode.HYBRID or self._reranker is None:
            return fused[:TOP_K]
        return await self._reranker.rerank(question, fused)
