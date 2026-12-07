"""Shared fixtures.

Unit and API tests never read the real ``.env`` and never call live services:

* ``make_settings`` builds :class:`Settings` from explicit values only. Any
  matching variables already in ``os.environ`` (e.g. loaded by
  ``load_dotenv``) are removed first.
* ``FakeContainer`` replaces readiness checks and the graph's I/O adapters with
  fakes (``tests/graph_fakes.py``). The real graph, checkpointer (in memory),
  chat service and routes run, so API tests exercise the code under test.
* ``api`` builds an isolated app, runs its lifespan (startup/shutdown) and
  returns an ``httpx.AsyncClient`` over ASGI (no network).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any

import httpx
import pytest

from hr_assistant.core.container import AppContainer
from hr_assistant.core.settings import Settings
from tests.graph_fakes import FakeAdapters, FakeEmbedder, FakeIngestion

VALID_RUNTIME = {
    "jina_api_key": "jina_test_key_123456",
    "qdrant_url": "https://cluster-1.eu-west-1.cloud.qdrant.io",
    "qdrant_api_key": "qdrant-test-key",
    "groq_api_key": "groq-test-key",
    "cloudflare_account_id": "0123456789abcdef0123456789abcdef",
    "cloudflare_api_token": "cloudflare-test-token",
    "gateway_user_hash_key": "gateway-test-hmac-key",
    "jwt_secret": "test-only-session-signing-key-0123456789abcdef",
}


def pytest_asyncio_loop_factories(config, item):
    """Selector loop on Windows (psycopg async); default loop elsewhere."""
    import asyncio

    from hr_assistant.core.runtime import loop_factory

    return {"asyncio": loop_factory() or asyncio.new_event_loop}


@pytest.fixture
def make_settings(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Callable[..., Settings]:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)

    def _make(**overrides: Any) -> Settings:
        # In-memory conversations: tests never write a SQLite file or need Postgres.
        values: dict[str, Any] = {"logs_dir": tmp_path / "logs", "memory_backend": "memory"}
        values.update(overrides)
        return Settings(_env_file=None, **values)

    return _make


@pytest.fixture
def runtime_settings(make_settings) -> Settings:
    return make_settings(**VALID_RUNTIME)


async def ok_check() -> None:
    return None


async def failing_check() -> None:
    raise ConnectionError("boom: secret-internal-detail")


class FakeContainer(AppContainer):
    """AppContainer with injectable readiness checks and scripted graph adapters."""

    shared_adapters: FakeAdapters | None = None  # set by the ``fake_graph`` fixture

    def __init__(self, settings: Settings, *, checks: dict[str, tuple[Any, bool]] | None = None):
        super().__init__(settings)
        self._checks = checks
        self.fake_adapters = FakeContainer.shared_adapters or FakeAdapters()
        self.fake_adapters.container = self
        self.shutdown_called = False
        from hr_assistant.hitl.notifier import MemoryNotifier

        self.memory_notifier = MemoryNotifier()  # HR review notifications sent by this app
        self.fake_ingestion = FakeIngestion()

    def readiness_checks(self):  # type: ignore[override]
        if self._checks is not None:
            return self._checks
        return super().readiness_checks()

    def graph_adapters(self):  # type: ignore[override]
        return self.fake_adapters

    @property
    def coordinator(self):  # type: ignore[override]
        return None  # one in-process instance: no Redis

    async def document_catalogue(self):  # type: ignore[override]
        return []  # no Qdrant; tests that need rows replace this

    async def warm_retrieval(self) -> None:  # no BM25 model download in tests
        return None

    # Caches and cost counters in memory: no Redis or Qdrant, whatever REDIS_URL says.
    @property
    def cache_backend(self):  # type: ignore[override]
        if self._cache_backend is None:
            from hr_assistant.cache.backend import MemoryBackend

            self._cache_backend = MemoryBackend()
        return self._cache_backend

    def semantic_index(self):  # type: ignore[override]
        from hr_assistant.cache.semantic_cache import MemorySemanticIndex

        return MemorySemanticIndex()

    @property
    def dense_embedder(self):  # type: ignore[override]
        """A deterministic offline embedder (no Jina) behind the real embedding cache."""
        if self._dense_embedder is None:
            from hr_assistant.cache.embeddings import memory_cached_embedder

            self.fake_embedder = FakeEmbedder()
            self._dense_embedder = memory_cached_embedder(self.fake_embedder, model="fake", dimensions=64)
        return self._dense_embedder

    def online_judge(self):  # type: ignore[override]
        return self.fake_adapters.assess  # scripted: no gateway, no network

    def notifier(self):  # type: ignore[override]
        from hr_assistant.hitl.notifier import CompositeNotifier

        return CompositeNotifier([self.memory_notifier])

    @property
    def ingestion(self):  # type: ignore[override]
        return self.fake_ingestion

    async def shutdown(self) -> None:
        self.shutdown_called = True
        await super().shutdown()

    def input_guardrails(self, *, request_id: str, user_id: str):  # type: ignore[override]
        from hr_assistant.guardrails.base import GuardResult

        class _Pipeline:
            async def check(self, *args, **kwargs):
                return GuardResult.allow()

        return _Pipeline()

    def output_guard(self, *, request_id: str, user_id: str):  # type: ignore[override]
        from hr_assistant.guardrails.base import GuardResult

        class _Guard:
            async def check(self, *args, **kwargs):
                return GuardResult.allow()

        return _Guard()


@pytest.fixture
def fake_graph(monkeypatch: pytest.MonkeyPatch) -> FakeAdapters:
    """Scripted adapters shared by every FakeContainer the test creates."""
    adapters = FakeAdapters()
    monkeypatch.setattr(FakeContainer, "shared_adapters", adapters)
    return adapters


def sign_in_as_test_user(app: Any, settings: Settings) -> None:
    """Replace authentication with a fixed signed-in user (the ``DEV_USER_*`` profile, with
    administrator access), so tests of other features need no accounts. Sign-in itself is
    tested with ``signed_in=False`` (``tests/api/test_auth.py``)."""
    from hr_assistant.api.routes.ui import page_principal
    from hr_assistant.auth.dependencies import current_principal
    from hr_assistant.auth.rbac import Principal, Role, UserProfile

    def principal() -> Principal:
        profile = UserProfile(
            user_id=settings.dev_user_id,
            role=settings.dev_user_role,
            country=settings.dev_user_country,
            department=settings.dev_user_department,
            grade=settings.dev_user_grade,
            employment_type=settings.dev_user_employment_type,
        )
        return Principal(
            profile=profile,
            role=Role.HR_ADMIN,
            via="bearer",
            email="dev@example.com",
            display_name="Dev User",
        )

    async def signed_in_user(request: Any) -> str:  # the pre-screen middleware asks this
        return settings.dev_user_id

    app.dependency_overrides[current_principal] = principal
    app.dependency_overrides[page_principal] = principal
    app.state.container.signed_in_user = signed_in_user


@pytest.fixture
async def api():
    """Factory -> (client, app, container). Lifespans are closed after the test."""
    from hr_assistant.api.main import create_app

    async with AsyncExitStack() as stack:

        async def _factory(
            settings: Settings,
            checks: dict[str, tuple[Any, bool]] | None = None,
            container: AppContainer | None = None,
            signed_in: bool = True,
        ):
            container = container or FakeContainer(settings, checks=checks)
            app = create_app(settings, container, configure_observability=False)
            if signed_in:
                sign_in_as_test_user(app, settings)
            await stack.enter_async_context(app.router.lifespan_context(app))
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            )
            await stack.enter_async_context(client)
            return client, app, container

        yield _factory
