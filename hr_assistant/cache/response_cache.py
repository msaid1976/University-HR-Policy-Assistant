"""The answer cache (exact and semantic) and the knowledge-base version that invalidates it.

**Exact cache:** key = SHA-256 of (scope, normalised standalone question); see ``keys.py``.
**Semantic cache:** an index of question vectors (``semantic_cache.py``) pointing to exact keys.

**Invalidation.** The scope includes the knowledge-base version: a counter in Redis that every
ingest, publish or archive increases (:meth:`AnswerCache.invalidate`), plus today's UTC date,
because documents also start and stop being in force by date. After a change, every key is
new, so no old answer can be read. Entries also expire after ``ANSWER_CACHE_TTL_SECONDS``.

**Failure policy.** Reading and writing answers fail open: a cache outage costs latency, never
an answer. Invalidation fails closed: if the version cannot be increased, the publish reports
an error (and can be retried), rather than leaving old answers to be served.

What is cached is decided by the graph (``graph/nodes.py::cache_store``): only grounded,
non-personal answers from the knowledge base that passed every guard, with no HR review.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from hr_assistant.cache.backend import CacheBackend
from hr_assistant.cache.keys import (
    CacheScope,
    QuestionFeatures,
    answer_key,
    audience_of,
    cache_secret,
    language_tag,
    variant_of,
)
from hr_assistant.cache.semantic_cache import SemanticIndex
from hr_assistant.core.settings import Settings
from hr_assistant.graph.review_rules import RULES_VERSION
from hr_assistant.observability.logger import get_logger
from hr_assistant.retrieval.vector_store import utc_today

logger = get_logger(__name__)

KB_VERSION_KEY = "hr:kb:version"
ANSWER_PREFIX = "hr:cache:answer:"
ENTRY_FORMAT = 1


class KnowledgeBaseVersion:
    def __init__(self, backend: CacheBackend) -> None:
        self._backend = backend

    async def counter(self) -> int:
        raw = await self._backend.get(KB_VERSION_KEY)
        return int(raw) if raw else 0

    async def current(self) -> str:
        return f"{await self.counter()}:{utc_today().isoformat()}"

    async def bump(self) -> int:
        return await self._backend.incr(KB_VERSION_KEY)


@dataclass(frozen=True)
class CachedAnswer:
    answer: str
    citations: list[dict[str, str]]
    docs: list[dict[str, Any]]
    match: str  # "exact" or "semantic"
    similarity: float = 1.0
    key: str = ""  # the entry's key (for a semantic hit, the earlier question's)


@dataclass
class CacheRef:
    """Where a missed answer would be stored. Hashes only: it is kept in the graph state."""

    scope: str = ""
    key: str = ""
    kb: str = ""
    status: str = "skip"  # skip | miss | hit | stored | not_stored | error
    match: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_state(self) -> dict[str, Any]:
        state = {"status": self.status, "scope": self.scope, "key": self.key, "kb": self.kb}
        if self.match:
            state["match"] = self.match
        state.update(self.extra)
        return state


class AnswerCache:
    def __init__(
        self,
        backend: CacheBackend,
        settings: Settings,
        *,
        semantic: SemanticIndex | None = None,
        embedder: Any = None,
        prompt_version: str | None = None,
    ) -> None:
        from hr_assistant.prompts.registry import active_prompts

        # The selected prompt set's fingerprint: answers are never served under other prompts.
        self.prompt_version = prompt_version or active_prompts(settings).fingerprint
        self._backend = backend
        self._settings = settings
        self._secret = cache_secret(settings)
        self.kb = KnowledgeBaseVersion(backend)
        use_semantic = settings.semantic_cache_enabled and semantic is not None and embedder is not None
        self._semantic = semantic if use_semantic else None
        self._index = semantic  # for deletion, which must work when the semantic cache is off
        self._embedder = embedder

    async def setup(self) -> None:
        """Create the semantic index's collection (best effort: the exact cache still works)."""
        if self._semantic is None:
            return
        try:
            await self._semantic.ensure()
        except Exception as exc:  # noqa: BLE001 - semantic lookups then fail open per call
            logger.warning("semantic answer cache unavailable: %s", type(exc).__name__)

    async def scope(self, question: str, *, user: Any, preferences: dict[str, str] | None) -> CacheScope:
        return CacheScope(
            kb_version=await self.kb.current(),
            prompt_version=self.prompt_version,
            model=self._settings.llm_model_name,
            audience=audience_of(user),
            variant=variant_of(preferences),
            language=language_tag(question),
            # An answer cached while HR review was off (or under other review rules) must not
            # be served once review is on: the cached answer never went through it.
            review_policy=f"hitl={self._settings.hitl_enabled}:rules={RULES_VERSION}",
        )

    async def lookup(
        self, question: str, *, user: Any, preferences: dict[str, str] | None
    ) -> tuple[CachedAnswer | None, CacheRef]:
        scope = await self.scope(question, user=user, preferences=preferences)
        key = answer_key(scope, question, self._secret)
        ref = CacheRef(scope=scope.id, key=key, kb=scope.kb_version, status="miss")
        hit = await self._read(key, "exact")
        if hit is None and self._semantic is not None:
            hit = await self._semantic_lookup(question, scope.id)
        if hit is not None:
            ref.status, ref.match = "hit", hit.match
        return hit, ref

    async def store(
        self,
        ref: CacheRef,
        *,
        question: str,
        answer: str,
        citations: list[dict[str, str]],
        docs: list[dict[str, Any]],
    ) -> None:
        entry = {
            "v": ENTRY_FORMAT,
            "answer": answer,
            "citations": citations,
            "docs": docs,
            "stored_at": int(time.time()),
        }
        ttl = self._settings.answer_cache_ttl_seconds
        await self._backend.set(ANSWER_PREFIX + ref.key, json.dumps(entry).encode(), ttl)
        if self._semantic is not None:
            try:
                vector = await self._embedder.embed_query(question)
                await self._semantic.add(
                    vector,
                    scope=ref.scope,
                    key=ref.key,
                    features=QuestionFeatures.of(question),
                    kb=ref.kb,
                    ttl=ttl,
                )
            except Exception as exc:  # noqa: BLE001 - the exact entry is stored; that is enough
                logger.warning("semantic answer cache write failed: %s", type(exc).__name__)

    async def evict(self, key: str) -> None:
        """Remove one answer (reported wrong). Its semantic index entry then resolves to nothing."""
        await self._backend.delete(ANSWER_PREFIX + key)
        logger.info("cached answer evicted after negative feedback")

    async def forget(self, key: str) -> None:
        """Stage 9: remove one answer and the question vectors that point to it. Raises on
        failure, so a delete-my-data request never reports data as gone when it is not."""
        await self._backend.delete(ANSWER_PREFIX + key)
        if self._index is not None:
            await self._index.remove(key)

    async def invalidate(self) -> int:
        """The knowledge base changed: every cached answer becomes unreachable. Raises on failure."""
        counter = await self.kb.bump()
        logger.info("knowledge base version is now %d; cached answers invalidated", counter)
        if self._semantic is not None:
            try:
                await self._semantic.purge(keep_kb=await self.kb.current())
            except Exception as exc:  # noqa: BLE001 - old entries are already unreachable
                logger.warning("semantic answer cache purge failed: %s", type(exc).__name__)
        return counter

    async def _semantic_lookup(self, question: str, scope: str) -> CachedAnswer | None:
        assert self._semantic is not None
        try:
            vector = await self._embedder.embed_query(question)
            match = await self._semantic.search(
                vector,
                scope=scope,
                features=QuestionFeatures.of(question),
                threshold=self._settings.semantic_cache_threshold,
            )
        except Exception as exc:  # noqa: BLE001 - a semantic outage is a miss
            logger.warning("semantic answer cache lookup failed: %s", type(exc).__name__)
            return None
        if match is None:
            return None
        return await self._read(match.key, "semantic", match.score)

    async def _read(self, key: str, match: str, similarity: float = 1.0) -> CachedAnswer | None:
        raw = await self._backend.get(ANSWER_PREFIX + key)
        if raw is None:
            return None
        try:
            entry = json.loads(raw)
            if entry.get("v") != ENTRY_FORMAT or not entry.get("answer"):
                return None
            return CachedAnswer(
                answer=str(entry["answer"]),
                citations=list(entry.get("citations") or []),
                docs=list(entry.get("docs") or []),
                match=match,
                similarity=similarity,
                key=key,
            )
        except (ValueError, TypeError, AttributeError):
            logger.warning("unreadable answer cache entry ignored")
            return None
