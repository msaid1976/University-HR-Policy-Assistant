"""Stage 7 on the real services: Redis (answer cache, KB version, embedding cache, cost counters)
and Qdrant (the semantic index).

Needs ``docker compose up -d redis`` and the Qdrant cluster from ``.env``. The tests use Redis
database 15 (never the app's database 0) and delete only the keys they wrote, and a temporary
Qdrant collection that is deleted afterwards. Run with ``pytest -m integration``.
"""

from __future__ import annotations

import uuid
from urllib.parse import urlparse, urlunparse

import pytest

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.cache.backend import RedisBackend
from hr_assistant.cache.embeddings import PASSAGE_PREFIX, QUERY_PREFIX, redis_cached_embedder
from hr_assistant.cache.keys import QuestionFeatures
from hr_assistant.cache.response_cache import AnswerCache
from hr_assistant.cache.semantic_cache import QdrantSemanticIndex
from hr_assistant.core.settings import Settings
from hr_assistant.observability.costs import CostRecorder, TurnUsage
from tests.graph_fakes import FakeEmbedder

pytestmark = pytest.mark.integration

USER = UserProfile(user_id="itest-user", role="employee")
QUESTION = "How many days of paid annual leave do I get each year?"


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    settings = Settings()
    url = urlparse(settings.secret("redis_url"))
    client = Redis.from_url(urlunparse(url._replace(path="/15")), socket_timeout=5)
    await client.ping()
    yield client
    keys = [key async for key in client.scan_iter(match="hr:*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


async def test_answer_cache_and_invalidation_on_redis(redis):
    settings = Settings()
    cache = AnswerCache(RedisBackend(redis), settings)
    hit, ref = await cache.lookup(QUESTION, user=USER, preferences={})
    assert hit is None
    await cache.store(ref, question=QUESTION, answer="20 days.", citations=[], docs=[])
    hit, _ = await cache.lookup(QUESTION.lower(), user=USER, preferences={})
    assert hit is not None and hit.answer == "20 days."
    ttl = await redis.ttl(f"hr:cache:answer:{ref.key}")
    assert 0 < ttl <= settings.answer_cache_ttl_seconds
    await cache.invalidate()
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None
    assert await redis.ttl("hr:kb:version") == -1  # the version never expires


async def test_embedding_cache_on_redis(redis):
    embedder = FakeEmbedder()
    cached = redis_cached_embedder(embedder, redis, model="itest-model", dimensions=64, ttl=120)
    vector = await cached.embed_query("annual leave")
    assert await cached.embed_query("annual leave") == vector and embedder.queries == ["annual leave"]
    await cached.embed_documents(["annual leave"])
    assert embedder.documents == ["annual leave"]
    query_keys = [key async for key in redis.scan_iter(match=QUERY_PREFIX + "itest-model:*")]
    passage_keys = [key async for key in redis.scan_iter(match=PASSAGE_PREFIX + "itest-model:*")]
    assert len(query_keys) == len(passage_keys) == 1
    assert 0 < await redis.ttl(query_keys[0]) <= 120


async def test_cost_counters_on_redis(redis):
    settings = Settings()
    recorder = CostRecorder(RedisBackend(redis), settings)
    usage = TurnUsage()
    usage.add("assistant", 1000, 200, 0.000135)
    await recorder.record_turn(user_id="itest-a", request_id="r1", usage=usage, kind="chat", cache=None)
    await recorder.record_turn(
        user_id="itest-a", request_id="r2", usage=TurnUsage(), kind="chat", cache="exact"
    )
    today = (await recorder.summary(1))[0]
    assert (today["requests"], today["cache_hits"], today["llm_calls"]) == (2, 1, 1)
    assert today["cost_usd"] == pytest.approx(0.000135)
    keys = [key async for key in redis.scan_iter(match="hr:cost:*")]
    ttls = {await redis.ttl(key) for key in keys}
    assert keys and all(0 < ttl <= settings.cost_retention_days * 86_400 for ttl in ttls)


async def test_semantic_index_on_qdrant():
    from qdrant_client import AsyncQdrantClient

    settings = Settings()
    client = AsyncQdrantClient(
        url=settings.qdrant_url, api_key=settings.secret("qdrant_api_key") or None, timeout=30
    )
    name = f"hr_answer_cache_itest_{uuid.uuid4().hex[:8]}"
    index = QdrantSemanticIndex(client, name, FakeEmbedder.DIMENSIONS)
    try:
        await index.ensure()
        features = QuestionFeatures.of(QUESTION)
        await index.add(
            FakeEmbedder.vector(QUESTION), scope="s1", key="k1", features=features, kb="1:d", ttl=120
        )
        near = FakeEmbedder.vector("So " + QUESTION)
        match = await index.search(near, scope="s1", features=features, threshold=0.95)
        assert match is not None and match.key == "k1" and match.score >= 0.95
        assert await index.search(near, scope="s2", features=features, threshold=0.95) is None
        await index.purge(keep_kb="2:d")
        assert await index.search(near, scope="s1", features=features, threshold=0.95) is None
    finally:
        await client.delete_collection(name)
        await client.close()
