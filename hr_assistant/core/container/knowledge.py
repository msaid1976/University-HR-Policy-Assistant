"""Search, ingestion, caches, prompts, the online judge and notifications."""

from __future__ import annotations

from typing import Any


class KnowledgeMixin:
    """Search, ingestion, caches, prompts, the online judge and notifications."""

    @property
    def retriever(self) -> Any:
        """One hybrid retriever (and one FastEmbed BM25 model) for the app's lifetime."""
        if self._retriever is None:
            from hr_assistant.retrieval.reranker import JinaReranker
            from hr_assistant.retrieval.service import HybridRetriever
            from hr_assistant.retrieval.sparse import Bm25Encoder
            from hr_assistant.retrieval.vector_store import QdrantRepository

            self._sparse_encoder = Bm25Encoder()
            self._retriever = HybridRetriever(
                QdrantRepository(self.qdrant, self.settings),
                self.dense_embedder,
                self._sparse_encoder,
                JinaReranker(self.settings, self.jina_http),
            )
        return self._retriever

    @property
    def ingestion(self) -> Any:
        """The single ingestion service (its per-document locks must be shared)."""
        if self._ingestion is None:
            from hr_assistant.ingestion.service import IngestionService
            from hr_assistant.retrieval.vector_store import QdrantRepository

            _ = self.retriever  # one BM25 model for search and ingestion
            self._ingestion = IngestionService(
                QdrantRepository(self.qdrant, self.settings),
                self.settings,
                dense_embedder=self.dense_embedder,
                sparse_encoder=self._sparse_encoder,
                on_change=self.answer_cache.invalidate,
                coordinator=self.coordinator,
            )
        return self._ingestion

    # ------------------------------------------------------------------
    # Caching and cost tracking (Stage 7)
    # ------------------------------------------------------------------
    @property
    def cache_backend(self) -> Any:
        if self._cache_backend is None:
            from hr_assistant.cache.backend import MemoryBackend, RedisBackend

            if self.settings.resolved_cache_backend == "redis":
                self._cache_backend = RedisBackend(self.redis)
            else:
                self._cache_backend = MemoryBackend()
        return self._cache_backend

    @property
    def dense_embedder(self) -> Any:
        """Jina embeddings, cached (LangChain CacheBackedEmbeddings) unless disabled."""
        if self._dense_embedder is None:
            from hr_assistant.cache.embeddings import memory_cached_embedder
            from hr_assistant.retrieval.embeddings import JinaEmbedder

            embedder: Any = JinaEmbedder(self.settings, self.jina_http)
            if self.settings.embedding_cache_enabled:
                if self.settings.resolved_cache_backend == "redis":
                    embedder = self._redis_cached(embedder)
                else:
                    embedder = memory_cached_embedder(
                        embedder,
                        model=self.settings.retrieval_embedding_model_name,
                        dimensions=self.settings.jina_embedding_dimensions,
                    )
            self._dense_embedder = embedder
        return self._dense_embedder

    def _redis_cached(self, embedder: Any) -> Any:
        from hr_assistant.cache.embeddings import redis_cached_embedder
        from hr_assistant.cache.keys import cache_secret

        return redis_cached_embedder(
            embedder,
            self.redis,
            model=self.settings.retrieval_embedding_model_name,
            dimensions=self.settings.jina_embedding_dimensions,
            ttl=self.settings.embedding_cache_ttl_seconds,
            secret=cache_secret(self.settings),
        )

    def query_vector_store(self) -> Any:
        """What a data deletion uses to remove cached question vectors. With Redis it works
        even when the embedding cache is switched off now: earlier vectors may remain."""
        embedder = self.dense_embedder
        if hasattr(embedder, "forget_queries") or self.settings.resolved_cache_backend != "redis":
            return embedder
        return self._redis_cached(embedder)

    def semantic_index(self) -> Any:
        """Qdrant beside the knowledge base (redis backend); in-process otherwise."""
        from hr_assistant.cache.semantic_cache import MemorySemanticIndex, QdrantSemanticIndex

        if self.settings.resolved_cache_backend == "redis":
            return QdrantSemanticIndex(
                self.qdrant, self.settings.semantic_cache_collection, self.settings.jina_embedding_dimensions
            )
        return MemorySemanticIndex()

    @property
    def answer_cache(self) -> Any:
        if self._answer_cache is None:
            from hr_assistant.cache.response_cache import AnswerCache

            # Passed even when the semantic cache is off (if Qdrant is configured): a data
            # deletion still removes the question vectors stored while it was on.
            wanted = self.settings.semantic_cache_enabled or self.settings.qdrant_url
            semantic = self.semantic_index() if wanted else None
            self._answer_cache = AnswerCache(
                self.cache_backend,
                self.settings,
                semantic=semantic,
                embedder=self.dense_embedder,
                prompt_version=self.prompts.fingerprint,
            )
        return self._answer_cache

    @property
    def cost_recorder(self) -> Any:
        if self._cost_recorder is None:
            from hr_assistant.observability.costs import CostRecorder

            self._cost_recorder = CostRecorder(self.cache_backend, self.settings)
        return self._cost_recorder

    @property
    def prompts(self) -> Any:
        """The prompt set in use (Stage 8): ``PROMPT_VERSION``, unless the eval set another."""
        if self.prompt_override is not None:
            return self.prompt_override
        from hr_assistant.prompts.registry import active_prompts

        return active_prompts(self.settings)

    def online_judge(self) -> Any:
        """The online eval's judge: ``(answer, docs, ctx) -> Assessment``. Tests override this."""

        async def judge(answer: str, docs: list[dict[str, Any]], ctx: Any) -> Any:
            from hr_assistant.evaluation.evaluators import GatewayJudge
            from hr_assistant.graph.runtime import Assessment

            context = "\n\n".join(str(doc.get("text", "")) for doc in docs)
            checker = GatewayJudge(self.gateway, user_id=ctx.user_id)
            grounded, _ = await checker.groundedness(context, answer)
            return Assessment(grounded=grounded)

        return judge

    def notifier(self) -> Any:
        """HR review notifications (email and/or webhook). Tests override this."""
        from hr_assistant.hitl.notifier import build_notifier

        if self._hitl_http is None:
            import httpx

            self._hitl_http = httpx.AsyncClient(timeout=10.0)
        return build_notifier(self.settings, self._hitl_http)
