"""Readiness checks of every dependency."""

from __future__ import annotations

import asyncio
import time

from hr_assistant.core.container.common import DependencyStatus, ReadinessCheck, ReadinessReport, logger


class HealthMixin:
    """Readiness checks of every dependency."""

    # ------------------------------------------------------------------
    # Readiness
    # ------------------------------------------------------------------
    async def _check_config(self) -> None:
        missing = self.settings.missing_runtime_settings()
        if missing:
            raise RuntimeError("missing: " + ", ".join(missing))

    async def _check_qdrant(self) -> None:
        await self.qdrant.get_collections()

    async def _check_redis(self) -> None:
        if not await self.redis.ping():
            raise RuntimeError("PING failed")

    async def _check_postgres(self) -> None:
        pool = await self.pg_pool()
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

    async def _check_gateway(self) -> None:
        """Every route has a provider that is reachable and accepts its key (no model call).

        A route that falls back needs only one of its providers; guard and judge need theirs."""
        import httpx

        from hr_assistant.gateway.providers import get_provider
        from hr_assistant.gateway.routes import routes_from_settings

        routes = routes_from_settings(self.settings)
        names = sorted({target.provider for route in routes.values() for target in route.targets})
        # Shorter than the readiness deadline, so one hanging provider does not hide the others.
        timeout = self.settings.readiness_timeout_seconds * 0.7

        async def problem(name: str) -> str:
            provider = get_provider(self.settings, name)
            try:
                response = await client.get(
                    provider.check_url, headers={"Authorization": f"Bearer {provider.api_key}"}
                )
            except httpx.HTTPError as exc:
                return f"{name} unreachable ({type(exc).__name__})"
            if response.status_code in (401, 403):
                return f"{name} rejected the API key (HTTP {response.status_code})"
            return f"{name} HTTP {response.status_code}" if response.status_code >= 500 else ""

        async with httpx.AsyncClient(timeout=timeout) as client:
            problems = dict(zip(names, await asyncio.gather(*map(problem, names)), strict=True))
        for route in routes.values():
            failed = [problems[target.provider] for target in route.targets]
            if all(failed):
                raise RuntimeError(f"{route.name.value}: {'; '.join(failed)}")
        for note in filter(None, problems.values()):
            logger.warning("model provider check: %s (another provider covers it)", note)

    async def _check_assistant(self) -> None:
        """The chat graph (checkpointer, store and retriever) is built."""
        if self._chat_service is not None:
            return
        if self._chat_error is not None:
            raise RuntimeError("build failed")
        raise RuntimeError("building")

    def readiness_checks(self) -> dict[str, tuple[ReadinessCheck, bool]]:
        """name -> (check, required). Postgres is required when it holds conversations."""
        from hr_assistant.memory.checkpointer import resolve_backend

        postgres_required = self.settings.is_production or resolve_backend(self.settings) == "postgres"
        return {
            "config": (self._check_config, True),
            "qdrant": (self._check_qdrant, True),
            "gateway": (self._check_gateway, True),
            "assistant": (self._check_assistant, True),
            "postgres": (self._check_postgres, postgres_required),
            "redis": (self._check_redis, self.settings.is_production),
        }

    async def check_readiness(self) -> ReadinessReport:
        timeout = self.settings.readiness_timeout_seconds

        async def run(name: str, check: ReadinessCheck, required: bool) -> DependencyStatus:
            start = time.perf_counter()
            try:
                await asyncio.wait_for(check(), timeout=timeout)
                return DependencyStatus(name, True, (time.perf_counter() - start) * 1000, "ok", required)
            except Exception as exc:  # noqa: BLE001 - reported, never raised
                if isinstance(exc, asyncio.TimeoutError | TimeoutError):
                    detail = "timeout"
                elif name == "assistant":
                    detail = str(exc)  # our own fixed text: "building" / "build failed"
                else:
                    detail = type(exc).__name__
                logger.warning("Readiness check '%s' failed: %s", name, detail)
                return DependencyStatus(name, False, (time.perf_counter() - start) * 1000, detail, required)

        results = await asyncio.gather(
            *(run(name, check, required) for name, (check, required) in self.readiness_checks().items())
        )
        return ReadinessReport(list(results))
