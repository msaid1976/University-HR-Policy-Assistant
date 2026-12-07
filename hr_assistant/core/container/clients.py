"""Connections: Redis, Postgres, Qdrant, the model gateway, Jina and the guards."""

from __future__ import annotations

from typing import Any


class ClientsMixin:
    """Connections: Redis, Postgres, Qdrant, the model gateway, Jina and the guards."""

    # ------------------------------------------------------------------
    # Lazy clients
    # ------------------------------------------------------------------
    @property
    def redis(self) -> Any:
        if self._redis is None:
            from redis.asyncio import Redis

            url = self.settings.secret("redis_url")
            if not url:
                raise RuntimeError("REDIS_URL is not set")
            self._redis = Redis.from_url(url, socket_timeout=self.settings.readiness_timeout_seconds)
        return self._redis

    async def pg_pool(self) -> Any:
        if self._pg_pool is not None:
            return self._pg_pool
        async with self._pg_lock:  # one pool, even under concurrent first use
            if self._pg_pool is None:
                from psycopg_pool import AsyncConnectionPool

                url = self.settings.secret("database_url")
                if not url:
                    raise RuntimeError("DATABASE_URL is not set")
                # psycopg async needs a Selector event loop on Windows (see
                # hr_assistant/core/runtime.py). Linux/containers are unaffected.
                pool = AsyncConnectionPool(url, min_size=1, max_size=10, open=False)
                try:
                    await pool.open(wait=True, timeout=self.settings.readiness_timeout_seconds)
                except BaseException:
                    await pool.close()  # do not leak background workers on failure
                    raise
                self._pg_pool = pool
        return self._pg_pool

    @property
    def qdrant(self) -> Any:
        if self._qdrant is None:
            from qdrant_client import AsyncQdrantClient

            if not self.settings.qdrant_url:
                raise RuntimeError("QDRANT_URL is not set")
            self._qdrant = AsyncQdrantClient(
                url=self.settings.qdrant_url,
                api_key=self.settings.secret("qdrant_api_key") or None,
                timeout=int(self.settings.readiness_timeout_seconds) or 3,
            )
        return self._qdrant

    @property
    def gateway(self) -> Any:
        """Lazy Stage 2 gateway sharing the container-owned Redis client."""
        if self._gateway is None:
            from hr_assistant.gateway.client import LLMGateway

            self._gateway = LLMGateway(self.settings, redis=self.redis)
        return self._gateway

    @property
    def jina_http(self) -> Any:
        """One shared async Jina transport, closed with the application."""
        if self._jina_http is None:
            import httpx

            self._jina_http = httpx.AsyncClient(timeout=30.0, transport=httpx.AsyncHTTPTransport(retries=3))
        return self._jina_http

    def input_guardrails(self, *, request_id: str, user_id: str) -> Any:
        """The input guard pipeline over the shared gateway (reused by the Stage 5 graph).

        One combined model guard keeps each chat to a single guard-model call: the free
        Groq tier allows only a few guard requests per minute. On a higher tier the
        focused guards (PromptInjection, Jailbreak, ContentFilter, PII) can run in parallel.
        """
        from hr_assistant.guardrails.input_policy import InputPolicyGuard
        from hr_assistant.guardrails.pipeline import GuardrailPipeline

        return GuardrailPipeline([InputPolicyGuard(self.gateway, request_id=request_id, user_id=user_id)])

    def output_guard(self, *, request_id: str, user_id: str) -> Any:
        from hr_assistant.guardrails.output_policy import OutputPolicyGuard

        return OutputPolicyGuard(
            self.gateway,
            request_id=request_id,
            user_id=user_id,
            trusted_domains=tuple(self.settings.trusted_link_domains),
        )

    def context_guard(self, *, request_id: str, user_id: str) -> Any:
        from hr_assistant.guardrails.context import ContextGuard

        return ContextGuard(self.gateway, request_id=request_id, user_id=user_id)
