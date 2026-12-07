"""AppContainer: creates and owns the app's long-lived clients.

* Clients are created **lazily**, once (guarded by locks), and cached on the
  container. Importing the app never opens a network connection.
* :meth:`startup` / :meth:`shutdown` are awaited by the FastAPI lifespan.
  Startup also **builds the chat graph in the background** (checkpointer, store,
  BM25 model), with a timeout. Readiness reports ``assistant`` as not ready until
  that build finishes, so no user request pays for (or blocks on) the build.
* After a failed build, further requests fail fast for
  ``assistant_retry_backoff_seconds`` before the next rebuild attempt.
* Readiness checks (:meth:`check_readiness`) run concurrently with a timeout
  and report per-dependency status.
* The container only builds and owns objects; the graph's logic lives in
  ``hr_assistant/graph``. Tests substitute fakes by overriding
  :meth:`readiness_checks` and :meth:`graph_adapters`.
* Stage 6: the HR review queue, feedback and document approvals are built together with the
  chat service (they share its database and checkpointer). The overdue-review check runs as
  a background task until shutdown.
* Stage 9: the audit log, thread index, data-subject and retention services are built with
  the chat service (they share its database and checkpointer).
* Stage 7: one cache backend (Redis, or memory in development without Redis) holds the
  answer cache, the knowledge-base version and the cost counters. Jina embeddings for
  search, ingestion and the semantic cache go through one cached embedder. Every
  ingestion write invalidates the answer cache.

The parts are in the modules beside this one; this file holds the lifecycle.
"""

from __future__ import annotations

import asyncio
from typing import Any

import anyio

from hr_assistant.core.container.chat import ChatMixin
from hr_assistant.core.container.clients import ClientsMixin
from hr_assistant.core.container.common import DependencyStatus, ReadinessCheck, ReadinessReport, logger
from hr_assistant.core.container.health import HealthMixin
from hr_assistant.core.container.identity import IdentityMixin
from hr_assistant.core.container.knowledge import KnowledgeMixin
from hr_assistant.core.settings import Settings, get_settings


class AppContainer(ClientsMixin, KnowledgeMixin, ChatMixin, IdentityMixin, HealthMixin):
    """Owns the settings and the shared clients used by the app."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._redis: Any | None = None
        self._pg_pool: Any | None = None
        self._pg_lock = asyncio.Lock()
        self._qdrant: Any | None = None
        self._gateway: Any | None = None
        self._jina_http: Any | None = None
        self._retriever: Any | None = None
        self._sparse_encoder: Any | None = None
        self._memory: Any | None = None
        self._chat_service: Any | None = None
        self._chat_lock = asyncio.Lock()
        self._chat_error: BaseException | None = None
        self._chat_failed_at: float = 0.0
        self._warmup_task: asyncio.Task[None] | None = None
        self._ingestion: Any | None = None
        self._hitl_http: Any | None = None
        self._reviews: Any | None = None
        self._feedback: Any | None = None
        self._documents: Any | None = None
        self._sla_task: asyncio.Task[None] | None = None
        self._cache_backend: Any | None = None
        self._dense_embedder: Any | None = None
        self._answer_cache: Any | None = None
        self._cost_recorder: Any | None = None
        # Stage 8: the prompt set (PROMPT_VERSION); the eval may evaluate another set from a file.
        self.prompt_override: Any | None = None
        self._online_eval: Any | None = None
        self._audit: Any | None = None  # Stage 9: built with the chat service (same database)
        self._blocked: Any | None = None  # blocked questions for admin review
        self._data_subject: Any | None = None
        self._retention: Any | None = None
        self._identity: Any | None = None  # Stage 11: users, tokens, company sign-in
        self._identity_lock = asyncio.Lock()
        self._memory_lock = asyncio.Lock()
        # Caps concurrent graph runs per worker, so a burst of slow chats cannot
        # exhaust the gateway budget or the database pool.
        self.chat_limiter = anyio.CapacityLimiter(self.settings.chat_max_concurrency)
        self.started = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def startup(self) -> None:
        """Validate configuration and start the background assistant warm-up."""
        missing = self.settings.missing_runtime_settings()
        if missing:
            if self.settings.is_production:
                self.settings.require_runtime()  # raises: fail fast in prod
            logger.warning("Settings not configured (app will report not-ready): %s", ", ".join(missing))
        else:
            from hr_assistant.gateway.routes import routes_from_settings

            # A provider setup that cannot work stops the app here, with the reason, instead of
            # leaving it alive and unable to answer.
            routes_from_settings(self.settings)
            if self.settings.assistant_warmup:
                self._warmup_task = asyncio.create_task(self._warmup(), name="chat-graph-warmup")
        self.started = True
        logger.info("App container started (env=%s)", self.settings.app_env.value)

    async def _warmup(self) -> None:
        """Build the chat graph, retrying: a load balancer only checks liveness, so an
        instance that gave up would stay in service without ever becoming ready."""
        while True:
            try:
                await self.chat_service()
                logger.info("Chat graph warm-up complete")
                return
            except Exception as exc:  # noqa: BLE001 - recorded; readiness reports it
                logger.warning("Chat graph warm-up failed: %s", type(exc).__name__)
            await asyncio.sleep(max(1.0, self.settings.assistant_retry_backoff_seconds))

    async def shutdown(self) -> None:
        """Cancel background work and close every client that was opened."""
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            try:
                await self._warmup_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._warmup_task = None
        if self._sla_task is not None:
            self._sla_task.cancel()
            try:
                await self._sla_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._sla_task = None
        self._chat_service = None
        if self._online_eval is not None:
            await self._online_eval.drain()  # judge calls still running
            self._online_eval = None
        if self._reviews is not None:
            await self._reviews.drain()  # notifications still being sent
        self._reviews = self._feedback = self._documents = None
        self._audit = self._data_subject = self._retention = self._blocked = None
        self._identity = None
        self._answer_cache = self._cost_recorder = self._cache_backend = self._dense_embedder = None
        if self._hitl_http is not None:
            await self._hitl_http.aclose()
            self._hitl_http = None
        if self._memory is not None:
            await self._memory.aclose()
            self._memory = None
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None
        if self._pg_pool is not None:
            await self._pg_pool.close()
            self._pg_pool = None
        if self._qdrant is not None:
            await self._qdrant.close()
            self._qdrant = None
        if self._gateway is not None:
            await self._gateway.aclose()
            self._gateway = None
        if self._jina_http is not None:
            await self._jina_http.aclose()
            self._jina_http = None
        self.started = False
        logger.info("App container stopped")


__all__ = ["AppContainer", "DependencyStatus", "ReadinessCheck", "ReadinessReport"]
