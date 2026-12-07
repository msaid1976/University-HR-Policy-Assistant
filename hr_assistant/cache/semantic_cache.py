"""The semantic answer cache's index: question vectors → exact-cache keys.

A lookup finds earlier questions in the same scope (see ``cache/keys.py``) whose embedding is
at least ``SEMANTIC_CACHE_THRESHOLD`` similar (cosine), and that have the same numbers and
the same negation. The answer itself stays in the exact cache under the returned key.

* ``QdrantSemanticIndex``: a small Qdrant collection next to the knowledge base (redis backend).
  It stores only the vector, the scope id, the answer key, the question's numbers and
  negation flag and an expiry time: never question or answer text.
* ``MemorySemanticIndex``: in-process, for development without Redis and for tests.
"""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from hr_assistant.cache.keys import QuestionFeatures
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

SEARCH_LIMIT = 3


@dataclass(frozen=True)
class SemanticMatch:
    key: str
    score: float


class SemanticIndex(Protocol):
    async def ensure(self) -> None: ...
    async def search(
        self, vector: list[float], *, scope: str, features: QuestionFeatures, threshold: float
    ) -> SemanticMatch | None: ...
    async def add(
        self,
        vector: list[float],
        *,
        scope: str,
        key: str,
        features: QuestionFeatures,
        kb: str,
        ttl: int,
    ) -> None: ...
    async def purge(self, *, keep_kb: str | None = None) -> None: ...
    async def remove(self, key: str) -> None: ...


def _same(payload: dict[str, Any], features: QuestionFeatures) -> bool:
    return list(payload.get("numbers") or []) == list(features.numbers) and bool(
        payload.get("negated")
    ) == bool(features.negated)


def _point_id(scope: str, key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"hr-answer-cache:{scope}:{key}"))


class QdrantSemanticIndex:
    def __init__(self, client: Any, collection: str, dimensions: int, *, clock: Any = time.time) -> None:
        self._client = client
        self._collection = collection
        self._dimensions = dimensions
        self._clock = clock

    async def ensure(self) -> None:
        from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

        if not await self._client.collection_exists(self._collection):
            await self._client.create_collection(
                self._collection,
                vectors_config=VectorParams(size=self._dimensions, distance=Distance.COSINE),
            )
            logger.info("semantic answer cache collection created")
        # Idempotent: a collection created before Stage 9 gets the "key" index too.
        for field, schema in (
            ("scope", PayloadSchemaType.KEYWORD),
            ("kb", PayloadSchemaType.KEYWORD),
            ("expires_at", PayloadSchemaType.FLOAT),
            ("key", PayloadSchemaType.KEYWORD),
        ):
            await self._client.create_payload_index(self._collection, field, field_schema=schema)

    async def search(
        self, vector: list[float], *, scope: str, features: QuestionFeatures, threshold: float
    ) -> SemanticMatch | None:
        from qdrant_client.models import FieldCondition, Filter, MatchValue, Range

        response = await self._client.query_points(
            self._collection,
            query=vector,
            query_filter=Filter(
                must=[
                    FieldCondition(key="scope", match=MatchValue(value=scope)),
                    FieldCondition(key="expires_at", range=Range(gt=self._clock())),
                ]
            ),
            score_threshold=threshold,
            limit=SEARCH_LIMIT,
            with_payload=True,
        )
        for point in response.points:
            payload = point.payload or {}
            if _same(payload, features):
                return SemanticMatch(key=str(payload["key"]), score=float(point.score))
        return None

    async def add(
        self,
        vector: list[float],
        *,
        scope: str,
        key: str,
        features: QuestionFeatures,
        kb: str,
        ttl: int,
    ) -> None:
        from qdrant_client.models import PointStruct

        payload = {
            "scope": scope,
            "key": key,
            "kb": kb,
            "numbers": list(features.numbers),
            "negated": features.negated,
            "expires_at": self._clock() + ttl,
        }
        await self._client.upsert(
            self._collection,
            points=[PointStruct(id=_point_id(scope, key), vector=vector, payload=payload)],
        )

    async def remove(self, key: str) -> None:
        """Delete the question vectors that point to one answer (a delete-my-data request)."""
        from qdrant_client.models import (
            FieldCondition,
            Filter,
            FilterSelector,
            MatchValue,
            PayloadSchemaType,
        )

        if not await self._client.collection_exists(self._collection):
            return  # nothing was ever stored: a deletion must not fail on that
        # A collection from before Stage 9 may lack the index if the cache was never set up.
        await self._client.create_payload_index(
            self._collection, "key", field_schema=PayloadSchemaType.KEYWORD
        )
        condition = FieldCondition(key="key", match=MatchValue(value=key))
        await self._client.delete(
            self._collection, points_selector=FilterSelector(filter=Filter(must=[condition])), wait=True
        )

    async def purge(self, *, keep_kb: str | None = None) -> None:
        """Delete expired entries, and entries of any other knowledge-base version."""
        from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue, Range

        conditions: list[Any] = [FieldCondition(key="expires_at", range=Range(lte=self._clock()))]
        if keep_kb is not None:
            conditions.append(Filter(must_not=[FieldCondition(key="kb", match=MatchValue(value=keep_kb))]))
        await self._client.delete(
            self._collection, points_selector=FilterSelector(filter=Filter(should=conditions))
        )


class MemorySemanticIndex:
    """Brute-force cosine search over at most ``max_entries`` vectors (oldest dropped first)."""

    def __init__(self, *, max_entries: int = 2000, clock: Any = time.time) -> None:
        self._entries: dict[str, tuple[list[float], dict[str, Any]]] = {}
        self._max = max_entries
        self._clock = clock

    async def ensure(self) -> None:
        return None

    async def search(
        self, vector: list[float], *, scope: str, features: QuestionFeatures, threshold: float
    ) -> SemanticMatch | None:
        now = self._clock()
        scored = [
            (_cosine(vector, stored), payload)
            for stored, payload in self._entries.values()
            if payload["scope"] == scope and payload["expires_at"] > now
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        for score, payload in scored[:SEARCH_LIMIT]:
            if score >= threshold and _same(payload, features):
                return SemanticMatch(key=payload["key"], score=score)
        return None

    async def add(
        self,
        vector: list[float],
        *,
        scope: str,
        key: str,
        features: QuestionFeatures,
        kb: str,
        ttl: int,
    ) -> None:
        point = _point_id(scope, key)
        self._entries.pop(point, None)
        self._entries[point] = (
            list(vector),
            {
                "scope": scope,
                "key": key,
                "kb": kb,
                "numbers": list(features.numbers),
                "negated": features.negated,
                "expires_at": self._clock() + ttl,
            },
        )
        while len(self._entries) > self._max:
            self._entries.pop(next(iter(self._entries)))

    async def remove(self, key: str) -> None:
        for point, (_, payload) in list(self._entries.items()):
            if payload["key"] == key:
                del self._entries[point]

    async def purge(self, *, keep_kb: str | None = None) -> None:
        now = self._clock()
        for point, (_, payload) in list(self._entries.items()):
            if payload["expires_at"] <= now or (keep_kb is not None and payload["kb"] != keep_kb):
                del self._entries[point]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0
