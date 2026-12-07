"""Building the chat service and everything that hangs off it."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import anyio

from hr_assistant.core.container.common import _DocumentStore, _IngestionRef
from hr_assistant.core.exceptions import DependencyUnavailableError


class ChatMixin:
    """Building the chat service and everything that hangs off it."""

    # ------------------------------------------------------------------
    # Chat graph (Stage 5)
    # ------------------------------------------------------------------
    @property
    def chat_ready(self) -> bool:
        return self._chat_service is not None

    def request_budget(self) -> Any:
        """One LLM-call and token budget per chat turn (shared by the graph's model calls)."""
        from hr_assistant.gateway.budget import RequestBudget

        return RequestBudget(
            max_calls=self.settings.graph_turn_max_llm_calls,
            max_tokens=self.settings.graph_turn_max_tokens,
        )

    def graph_adapters(self) -> Any:
        """The graph's I/O adapters. Tests override this with fakes."""
        from hr_assistant.graph.runtime import GraphRuntime

        return GraphRuntime(
            self.settings,
            gateway=self.gateway,
            retriever=self.retriever,
            input_guardrails=self.input_guardrails,
            output_guard=self.output_guard,
            context_guard=self.context_guard,
            answer_cache=self.answer_cache if self.settings.answer_cache_enabled else None,
            prompts=self.prompts,
        )

    async def warm_retrieval(self) -> None:
        """Load the BM25 model at startup rather than on the first question."""
        _ = self.retriever
        await self._sparse_encoder.embed_query("warm up")

    async def _build_chat_service(self) -> Any:
        from hr_assistant.feedback.service import FeedbackService
        from hr_assistant.graph.builder import build_graph
        from hr_assistant.hitl.documents import DocumentApprovals, build_document_graph
        from hr_assistant.hitl.repository import ReviewRepository
        from hr_assistant.hitl.service import ReviewService
        from hr_assistant.hitl.ticketing import build_ticketing
        from hr_assistant.memory.store import PreferenceStore
        from hr_assistant.memory.threads import ThreadRegistry
        from hr_assistant.observability.tracing import apply_tracing_policy
        from hr_assistant.privacy.data_subject import DataSubjectService
        from hr_assistant.privacy.redaction import redact_identifiers
        from hr_assistant.privacy.retention import RetentionService
        from hr_assistant.services.chat_service import ChatService

        apply_tracing_policy(self.settings)  # before any graph run (Stage 9)
        adapters = self.graph_adapters()
        memory = await self.memory()  # shared with sign-in; closed only at shutdown
        await self.warm_retrieval()
        if self.settings.answer_cache_enabled:
            await self.answer_cache.setup()
        repository = ReviewRepository(memory.database, prompt_version=self.prompts.fingerprint)
        await repository.setup()
        audit = await self._audit_log(memory)
        blocked = await self._blocked_log(memory)
        threads = ThreadRegistry(memory.database)
        await threads.setup()
        redact = redact_identifiers if self.settings.pii_redaction_enabled else None
        reviews = ReviewService(
            repository,
            self.settings,
            notifier=self.notifier(),
            ticketing=build_ticketing(self.settings),
            notify_in_background=True,
            audit=audit,
        )
        graph = build_graph(adapters, self.settings, checkpointer=memory.checkpointer, prompts=self.prompts)
        online_eval = None
        if self.settings.online_eval_sample_rate > 0:
            from hr_assistant.evaluation.online import OnlineEvaluator

            online_eval = OnlineEvaluator(
                self.settings,
                self.online_judge(),
                cost_recorder=self.cost_recorder if self.settings.cost_tracking_enabled else None,
            )
        service = ChatService(
            graph,
            preferences=PreferenceStore(memory.store),
            budget_factory=self.request_budget,
            reviews=reviews if self.settings.hitl_enabled else None,
            cost_recorder=self.cost_recorder if self.settings.cost_tracking_enabled else None,
            prompts=self.prompts,
            online_eval=online_eval,
            threads=threads,
            audit=audit,
            redact=redact,
            blocked_log=blocked,
            erase_wait_seconds=self.settings.chat_timeout_seconds + 30,
            current_profile=self.current_profile,
            coordinator=self.coordinator,
        )
        reviews.register_resumer("chat", service.resume)
        documents = DocumentApprovals(
            build_document_graph(_IngestionRef(self), checkpointer=memory.checkpointer),
            reviews,
            audit=audit,
        )
        reviews.register_resumer("document", documents.resume)
        feedback = FeedbackService(
            memory.database,
            service,
            answer_cache=self.answer_cache if self.settings.answer_cache_enabled else None,
            redact=redact,
        )
        await feedback.setup()
        data_subject = DataSubjectService(
            chat=service,
            threads=threads,
            checkpointer=memory.checkpointer,
            store=memory.store,
            reviews=repository,
            feedback=feedback,
            audit=audit,
            # The caches are cleaned even if they are switched off now: entries may remain.
            answer_cache=self.answer_cache,
            embedder=self.query_vector_store(),
            costs=self.cost_recorder,
            quota=self.user_quota(),
            blocked=blocked,
        )
        retention = RetentionService(
            self.settings,
            chat=service,
            threads=threads,
            checkpointer=memory.checkpointer,
            reviews=repository,
            feedback=feedback,
            audit=audit,
            documents=_DocumentStore(self),
            blocked=blocked,
        )
        self._reviews, self._feedback, self._documents = reviews, feedback, documents
        self._online_eval = online_eval
        self._audit, self._data_subject, self._retention = audit, data_subject, retention
        return service

    @property
    def coordinator(self) -> Any:
        """Cross-instance locks through Redis, or None when one instance runs."""
        if self.settings.resolved_coordination_backend != "redis":
            return None
        from hr_assistant.core.coordination import RedisCoordinator

        return RedisCoordinator(self.redis, ttl_seconds=int(self.settings.chat_timeout_seconds) + 90)

    async def memory(self) -> Any:
        """The checkpointer, store and app database, opened once."""
        if self._memory is None:
            async with self._memory_lock:
                if self._memory is None:
                    from hr_assistant.memory.checkpointer import open_memory

                    self._memory = await open_memory(self.settings)
        return self._memory

    async def data_subject_service(self) -> Any:
        await self.chat_service()
        return self._data_subject

    async def retention_service(self) -> Any:
        await self.chat_service()
        return self._retention

    def user_quota(self) -> Any:
        """The gateway's daily token-quota counters, or None without Redis."""
        if not self.settings.secret("redis_url") or not self.settings.secret("gateway_user_hash_key"):
            return None
        from hr_assistant.gateway.budget import DailyUserQuota

        return DailyUserQuota(
            self.redis,
            self.settings.gateway_daily_user_token_quota,
            self.settings.secret("gateway_user_hash_key"),
        )

    async def review_service(self) -> Any:
        await self.chat_service()
        return self._reviews

    async def feedback_service(self) -> Any:
        await self.chat_service()
        return self._feedback

    async def document_approvals(self) -> Any:
        await self.chat_service()
        return self._documents

    async def document_catalogue(self) -> list[dict[str, Any]]:
        """Every stored policy document version (the admin document page, Stage 10)."""
        from hr_assistant.retrieval.vector_store import QdrantRepository

        return await QdrantRepository(self.qdrant, self.settings).catalogue()

    async def chat_service(self) -> Any:
        """Return the chat service, building it once (timeout + failure backoff)."""
        if self._chat_service is not None:
            return self._chat_service
        async with self._chat_lock:
            if self._chat_service is not None:
                return self._chat_service
            backoff = self.settings.assistant_retry_backoff_seconds
            if self._chat_error is not None and time.monotonic() - self._chat_failed_at < backoff:
                raise DependencyUnavailableError("chat graph build failed recently") from self._chat_error
            try:
                with anyio.fail_after(self.settings.assistant_build_timeout_seconds):
                    self._chat_service = await self._build_chat_service()
            except BaseException as exc:
                self._chat_error = exc
                self._chat_failed_at = time.monotonic()
                raise
            self._chat_error = None
            if self.settings.hitl_enabled and self._reviews is not None and self._sla_task is None:
                self._sla_task = asyncio.create_task(self._reviews.run_sla_loop(), name="hitl-sla")
            return self._chat_service
