"""Stage 3 retrieval: collection schema, filters, RRF, Jina clients and HybridRetriever (offline)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue, Modifier

from hr_assistant.ingestion.service import IngestionService
from hr_assistant.retrieval.embeddings import JinaEmbedder
from hr_assistant.retrieval.hybrid import RankedHit, rrf_fuse
from hr_assistant.retrieval.reranker import JinaReranker
from hr_assistant.retrieval.service import HybridRetriever, RetrievalMode
from hr_assistant.retrieval.vector_store import QdrantRepository
from tests.unit.retrieval_fakes import DIM, FakeDense, FakeSparse, memory_repository

DOCS = {
    "leave.txt": "Annual leave is 20 days per year. Unused leave carries forward up to 5 days.",
    "epf.txt": "Employer EPF contribution is 13 percent of monthly wages.",
    "wfh.txt": "Employees may work from home two days each week with approval.",
}
DOCS_TITLES = [name.removesuffix(".txt") for name in DOCS]


@pytest.fixture
def settings(make_settings):
    return make_settings(jina_embedding_dimensions=DIM, jina_api_key="test-jina-key")


@pytest.fixture
async def indexed(tmp_path, settings):
    client, repository = await memory_repository(settings)
    ingestion = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse()
    )
    for name, text in DOCS.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        await ingestion.ingest(path, status="published")
    yield repository
    await client.close()


class FakeReranker:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def rerank(self, query, hits):
        self.seen = [hit.payload["title"] for hit in hits]
        return [RankedHit(hit.id, hit.payload, 1.0) for hit in hits[:1]]


async def test_collection_has_dense_and_idf_bm25_vectors_and_indexes(settings):
    client = AsyncQdrantClient(":memory:")
    indexed_fields: list[str] = []
    create_index = client.create_payload_index

    async def record(**kwargs):
        indexed_fields.append(kwargs["field_name"])
        return await create_index(**kwargs)

    client.create_payload_index = record  # local Qdrant ignores indexes, so record the calls
    repository = QdrantRepository(client, settings)
    await repository.ensure_collection()
    await repository.ensure_collection()  # idempotent: never drops or recreates
    info = await client.get_collection(repository.collection_name)
    await client.close()

    assert set(info.config.params.vectors) == {"dense"}
    assert info.config.params.sparse_vectors["bm25"].modifier == Modifier.IDF
    assert {"doc_id", "version", "sha256", "status", "audience.country", "effective_to"} <= set(
        indexed_fields
    )


def test_searchable_filter_requires_published_and_current_window():
    query_filter = QdrantRepository.searchable_filter(date(2026, 11, 30))
    assert query_filter.must[0].match.value == "published"
    assert query_filter.must_not[0].key == "effective_to"
    assert query_filter.must_not[0].range.lt == datetime(2026, 11, 30, tzinfo=UTC)


def test_extra_filter_is_nested_so_its_should_clauses_stay_scoped():
    extra = Filter(should=[FieldCondition(key="audience.country", match=MatchValue(value="MY"))])
    combined = QdrantRepository.combined_filter(extra)
    assert combined.must[-1] is extra and combined.should is None


def test_rrf_fusion_preserves_best_combined_rank_and_caps():
    dense = [SimpleNamespace(id="a", payload={"text": "A"}), SimpleNamespace(id="b", payload={"text": "B"})]
    sparse = [SimpleNamespace(id="b", payload={"text": "B"}), SimpleNamespace(id="c", payload={"text": "C"})]
    assert [hit.id for hit in rrf_fuse(dense, sparse, limit=20)] == ["b", "a", "c"]
    assert len(rrf_fuse(dense, sparse, limit=2)) == 2


async def test_sparse_search_finds_an_exact_keyword(indexed):
    indices, values = await FakeSparse().embed_query("EPF")
    hits = await indexed.query_sparse(indices, values)
    assert [hit.payload["title"] for hit in hits] == ["epf"]


async def test_hybrid_retriever_modes(indexed):
    reranker = FakeReranker()
    retriever = HybridRetriever(indexed, FakeDense(), FakeSparse(), reranker)

    dense = await retriever.retrieve("EPF contribution", mode=RetrievalMode.DENSE)
    hybrid = await retriever.retrieve("EPF contribution", mode=RetrievalMode.HYBRID)
    reranked = await retriever.retrieve("EPF contribution")

    assert len(dense) <= 5 and hybrid[0].payload["title"] == "epf"
    assert set(reranker.seen) == set(DOCS_TITLES)  # reranker sees the fused candidates
    assert [hit.payload["title"] for hit in reranked] == [reranker.seen[0]]


async def test_extra_filter_restricts_results(indexed):
    retriever = HybridRetriever(indexed, FakeDense(), FakeSparse())
    only_wfh = Filter(must=[FieldCondition(key="title", match=MatchValue(value="wfh"))])
    hits = await retriever.retrieve("leave", extra_filter=only_wfh, mode=RetrievalMode.HYBRID)
    assert {hit.payload["title"] for hit in hits} == {"wfh"}


async def test_jina_embedder_batches_and_sends_task_only_for_v3(make_settings):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        data = [{"index": i, "embedding": [float(i)]} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        v2 = JinaEmbedder(
            make_settings(
                retrieval_embedding_model_name="jina-embeddings-v2-base-en",
                jina_embed_batch_size=2,
                jina_api_key="k",
            ),
            client,
        )
        assert len(await v2.embed_documents(["a", "b", "c"])) == 3
        v3 = JinaEmbedder(
            make_settings(retrieval_embedding_model_name="jina-embeddings-v3", jina_api_key="k"), client
        )
        await v3.embed_query("q")

    assert [len(body["input"]) for body in bodies[:2]] == [2, 1]
    assert "task" not in bodies[0] and bodies[2]["task"] == "retrieval.query"


async def test_reranker_keeps_top_five_above_threshold(make_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/rerank"
        results = [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]
        return httpx.Response(200, json={"results": results})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = JinaReranker(make_settings(reranker_score_threshold=0.5, jina_api_key="k"), client)
        hits = [RankedHit("a", {"text": "first"}, 0.2), RankedHit("b", {"text": "second"}, 0.2)]
        result = await reranker.rerank("question", hits)

    assert [(hit.id, hit.score) for hit in result] == [("b", 0.9)]


async def test_jina_calls_retry_429_and_5xx_but_not_4xx(monkeypatch):
    from hr_assistant.retrieval import http as jina_http

    monkeypatch.setattr(jina_http, "BACKOFF_SECONDS", 0.0)
    statuses = iter([503, 429, 200, 400])
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(next(statuses), json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await jina_http.post_json(client, "https://api.jina.ai/v1/x", headers={}, json={})
        assert ok.status_code == 200 and len(calls) == 3
        with pytest.raises(httpx.HTTPStatusError):
            await jina_http.post_json(client, "https://api.jina.ai/v1/x", headers={}, json={})
        assert len(calls) == 4  # a 400 is not retried
