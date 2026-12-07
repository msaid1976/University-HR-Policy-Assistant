"""Cached Jina embeddings: LangChain ``CacheBackedEmbeddings`` over Redis.

* Passage (document) and query embeddings are cached in **separate** namespaces: with
  ``jina-embeddings-v3`` the same text embeds differently as a query and as a passage.
* The key is ``<model>:<dimensions>:`` + an HMAC-SHA256 of the text (see ``keys.keyed_hash``),
  so a model change never reads an old vector, and a guessed question cannot be confirmed by
  hashing it. Values expire after ``EMBEDDING_CACHE_TTL_SECONDS``.
* Fail open: if Redis is unreachable, the store reports a miss and the vector comes from Jina.

``CachedEmbedder`` has the same async interface as ``JinaEmbedder`` (``embed_query``,
``embed_documents``), so the retriever, ingestion and the semantic answer cache use it as is.
The retriever and the semantic cache embed the same standalone question, so one Jina call
serves both.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from langchain_classic.embeddings import CacheBackedEmbeddings
from langchain_core.embeddings import Embeddings
from langchain_core.stores import ByteStore

from hr_assistant.cache.keys import keyed_hash
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

PASSAGE_PREFIX = "hr:emb:passage:"
QUERY_PREFIX = "hr:emb:query:"


class RedisByteStore(ByteStore):
    """An async-only LangChain byte store over ``redis.asyncio``, with a TTL and fail-open reads."""

    def __init__(self, redis: Any, *, prefix: str, ttl_seconds: int) -> None:
        self._redis = redis
        self._prefix = prefix
        self._ttl = ttl_seconds

    async def amget(self, keys: Sequence[str]) -> list[bytes | None]:
        if not keys:
            return []
        try:
            return list(await self._redis.mget([self._prefix + key for key in keys]))
        except Exception as exc:  # noqa: BLE001 - a cache outage is a miss
            logger.warning("embedding cache read failed: %s", type(exc).__name__)
            return [None] * len(keys)

    async def amset(self, key_value_pairs: Sequence[tuple[str, bytes]]) -> None:
        if not key_value_pairs:
            return
        try:
            pipeline = self._redis.pipeline(transaction=False)
            for key, value in key_value_pairs:
                pipeline.set(self._prefix + key, value, ex=self._ttl)
            await pipeline.execute()
        except Exception as exc:  # noqa: BLE001 - the vector was computed; caching is optional
            logger.warning("embedding cache write failed: %s", type(exc).__name__)

    async def amdelete(self, keys: Sequence[str]) -> None:
        if keys:
            await self._redis.delete(*[self._prefix + key for key in keys])

    async def ayield_keys(self, *, prefix: str | None = None) -> AsyncIterator[str]:
        async for key in self._redis.scan_iter(match=f"{self._prefix}{prefix or ''}*"):
            text = key.decode() if isinstance(key, bytes) else str(key)
            yield text[len(self._prefix) :]

    # The app is async-only; the sync interface is not used.
    def mget(self, keys: Sequence[str]) -> list[bytes | None]:
        raise NotImplementedError("RedisByteStore is async-only")

    def mset(self, key_value_pairs: Sequence[tuple[str, bytes]]) -> None:
        raise NotImplementedError("RedisByteStore is async-only")

    def mdelete(self, keys: Sequence[str]) -> None:
        raise NotImplementedError("RedisByteStore is async-only")

    def yield_keys(self, *, prefix: str | None = None) -> Iterator[str]:
        raise NotImplementedError("RedisByteStore is async-only")


class _AsyncEmbeddings(Embeddings):
    """LangChain ``Embeddings`` view of an async embedder (``JinaEmbedder``)."""

    def __init__(self, embedder: Any) -> None:
        self._embedder = embedder

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._embedder.embed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        return await self._embedder.embed_query(text)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("async only")

    def embed_query(self, text: str) -> list[float]:
        raise NotImplementedError("async only")


class CachedEmbedder:
    def __init__(
        self,
        embedder: Any,
        *,
        passages: ByteStore,
        queries: ByteStore,
        namespace: str,
        secret: bytes = b"",
    ) -> None:
        self._queries = queries
        self._key = lambda text: namespace + keyed_hash(text, secret)
        self._cache = CacheBackedEmbeddings.from_bytes_store(
            _AsyncEmbeddings(embedder),
            passages,
            query_embedding_cache=queries,
            key_encoder=self._key,
        )

    async def forget_queries(self, texts: Sequence[str]) -> None:
        """Stage 9: delete the cached vectors of these questions (a delete-my-data request)."""
        if texts:
            await self._queries.amdelete([self._key(text) for text in texts])

    async def embed_query(self, text: str) -> list[float]:
        return await self._cache.aembed_query(text)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return list(await self._cache.aembed_documents(list(texts)))


def namespace_for(model: str, dimensions: int) -> str:
    return f"{model}:{dimensions}:"


def redis_cached_embedder(
    embedder: Any, redis: Any, *, model: str, dimensions: int, ttl: int, secret: bytes = b""
) -> CachedEmbedder:
    return CachedEmbedder(
        embedder,
        passages=RedisByteStore(redis, prefix=PASSAGE_PREFIX, ttl_seconds=ttl),
        queries=RedisByteStore(redis, prefix=QUERY_PREFIX, ttl_seconds=ttl),
        namespace=namespace_for(model, dimensions),
        secret=secret,
    )


def memory_cached_embedder(embedder: Any, *, model: str, dimensions: int) -> CachedEmbedder:
    from langchain_core.stores import InMemoryByteStore

    return CachedEmbedder(
        embedder,
        passages=InMemoryByteStore(),
        queries=InMemoryByteStore(),
        namespace=namespace_for(model, dimensions),
    )
