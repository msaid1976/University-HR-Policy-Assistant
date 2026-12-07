"""Stage 7: every knowledge-base write invalidates cached answers, and the container wires the
caches and cost tracking into search, ingestion and the chat service. No network."""

from __future__ import annotations

import pytest

from hr_assistant.cache.backend import MemoryBackend, RedisBackend
from hr_assistant.cache.embeddings import CachedEmbedder
from hr_assistant.cache.semantic_cache import MemorySemanticIndex, QdrantSemanticIndex
from hr_assistant.core.container import AppContainer
from hr_assistant.ingestion.metadata import document_id
from hr_assistant.ingestion.service import IngestionService
from tests.conftest import VALID_RUNTIME
from tests.unit.retrieval_fakes import DIM, FakeDense, FakeSparse, memory_repository


@pytest.fixture
def settings(make_settings):
    return make_settings(jina_embedding_dimensions=DIM)


@pytest.fixture
async def ingest(settings, tmp_path):
    client, repository = await memory_repository(settings)
    changes: list[str] = []

    async def on_change():
        changes.append("bump")

    service = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse(), on_change=on_change
    )

    def write(name: str, text: str):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    yield service, changes, write
    await client.close()


async def test_ingest_publish_and_archive_each_invalidate(ingest):
    service, changes, write = ingest
    result = await service.ingest(write("leave.md", "# Leave\nAnnual leave is 20 days."))
    assert result.metadata.status == "pending" and changes == ["bump"]  # ingest
    await service.publish(result.metadata.doc_id, result.metadata.version)
    assert changes == ["bump"] * 2  # publish
    await service.archive(result.metadata.doc_id, result.metadata.version)
    assert changes == ["bump"] * 3  # archive (removed from search)


async def test_a_new_published_version_invalidates(ingest):
    service, changes, write = ingest
    await service.ingest(write("leave.md", "# Leave\nAnnual leave is 20 days."), status="published")
    await service.ingest(write("leave.md", "# Leave\nAnnual leave is 22 days."), status="published")
    assert changes == ["bump", "bump"]


async def test_an_unchanged_pending_reupload_changes_nothing(ingest):
    service, changes, write = ingest
    path = write("leave.md", "# Leave\nAnnual leave is 20 days.")
    await service.ingest(path)
    await service.ingest(path)
    assert changes == ["bump"]


async def test_a_republish_still_invalidates_so_a_retry_after_a_failed_bump_converges(ingest):
    service, changes, write = ingest
    path = write("leave.md", "# Leave\nAnnual leave is 20 days.")
    await service.ingest(path, status="published")
    await service.ingest(path, status="published")  # idempotent: the reindex script's re-run
    assert changes == ["bump", "bump"]


async def test_a_failed_invalidation_is_reported(settings, tmp_path):
    client, repository = await memory_repository(settings)

    async def broken():
        raise ConnectionError("redis down")

    service = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse(), on_change=broken
    )
    path = tmp_path / "leave.md"
    path.write_text("# Leave\nAnnual leave is 20 days.", encoding="utf-8")
    try:
        with pytest.raises(ConnectionError):
            await service.ingest(path, status="published")
    finally:
        await client.close()


# ---- container wiring -------------------------------------------------------------------------------
def test_memory_backend_wiring(make_settings):
    container = AppContainer(make_settings(**VALID_RUNTIME))
    assert isinstance(container.cache_backend, MemoryBackend)
    assert isinstance(container.dense_embedder, CachedEmbedder)
    assert container.retriever._dense is container.dense_embedder  # search uses the cached embedder
    ingestion = container.ingestion
    assert ingestion._dense is container.dense_embedder
    assert ingestion._on_change == container.answer_cache.invalidate  # every write invalidates
    assert isinstance(container.answer_cache._semantic, MemorySemanticIndex)
    assert container.cost_recorder._backend is container.cache_backend
    container._redis = object()  # the gateway (quota) needs a client; nothing is called
    assert container.graph_adapters()._answer_cache is container.answer_cache


def test_redis_backend_wiring(make_settings):
    container = AppContainer(make_settings(**VALID_RUNTIME, redis_url="redis://:pw@127.0.0.1:6379/0"))
    assert isinstance(container.cache_backend, RedisBackend)
    assert isinstance(container.answer_cache._semantic, QdrantSemanticIndex)


def test_caches_can_be_turned_off(make_settings):
    container = AppContainer(
        make_settings(
            **VALID_RUNTIME,
            embedding_cache_enabled=False,
            semantic_cache_enabled=False,
            answer_cache_enabled=False,
        )
    )
    assert not isinstance(container.dense_embedder, CachedEmbedder)
    assert container.answer_cache._semantic is None
    container._redis = object()
    assert container.graph_adapters()._answer_cache is None


@pytest.mark.parametrize("failing", ["remove_document_version", "set_status"])
async def test_a_publish_that_fails_after_writing_still_invalidates(settings, tmp_path, failing):
    """Review finding 4: the knowledge base may have changed; old answers must not survive."""
    client, repository = await memory_repository(settings)
    changes: list[str] = []

    async def on_change():
        changes.append("bump")

    service = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse(), on_change=on_change
    )
    path = tmp_path / "leave.md"
    path.write_text("# Leave\nAnnual leave is 20 days.", encoding="utf-8")
    try:
        await service.ingest(path, status="published")
        path.write_text("# Leave\nAnnual leave is 22 days.", encoding="utf-8")
        changes.clear()

        async def broken(*args, **kwargs):
            raise ConnectionError("qdrant down")

        setattr(repository, failing, broken)
        with pytest.raises(ConnectionError):
            if failing == "remove_document_version":
                await service.ingest(path, status="published")  # new points written, retirement fails
            else:
                await service.publish(document_id("leave.md"), 1)
        assert changes == ["bump"]
    finally:
        await client.close()
