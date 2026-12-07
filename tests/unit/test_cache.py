"""Stage 7 caches: keys and scope, the answer cache (exact and semantic), the semantic indexes
(in memory and on a local Qdrant) and the cached Jina embeddings. No network."""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest
from qdrant_client import AsyncQdrantClient

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.cache import response_cache
from hr_assistant.cache.backend import MemoryBackend
from hr_assistant.cache.embeddings import (
    PASSAGE_PREFIX,
    QUERY_PREFIX,
    RedisByteStore,
    memory_cached_embedder,
    redis_cached_embedder,
)
from hr_assistant.cache.keys import (
    CacheScope,
    QuestionFeatures,
    answer_key,
    is_personal,
    language_tag,
    normalize,
)
from hr_assistant.cache.response_cache import ANSWER_PREFIX, AnswerCache, CacheRef
from hr_assistant.cache.semantic_cache import MemorySemanticIndex, QdrantSemanticIndex
from tests.graph_fakes import FakeEmbedder

USER = UserProfile(user_id="dev-user", role="employee")
QUESTION = "How many days of paid annual leave do I get each year"
NEAR = "So how many days of paid annual leave do I get each year"
ANSWER = "You get 20 days of paid annual leave per year."
CITATIONS = [{"title": "Leave Policy (v2)", "url": "", "type": "private_kb"}]
DOCS = [{"doc_id": "leave-policy", "text": "Employees get 20 days of paid annual leave."}]


# ---- keys -------------------------------------------------------------------------------------
def test_normalize_ignores_case_spacing_and_trailing_punctuation():
    assert (
        normalize("  How many  DAYS of leave?? ")
        == normalize("how many days of leave")
        == ("how many days of leave")
    )
    assert normalize("Cuti tahunan？") == "cuti tahunan"  # full-width punctuation (NFKC)


@pytest.mark.parametrize(
    "text",
    [
        "What is my leave balance?",
        "Can you check my claim from last month?",
        "My manager refused my leave, what can I do?",
        "I was dismissed yesterday, am I owed notice pay?",
        "Berapa baki cuti saya?",
        "My email is ali@example.com, how do I apply?",
        "Call me on +60 12-345 6789 about leave",
        "My IC is 900101-14-5678",
        "I earn RM 4,500 a month, how much is my bonus?",
        "My staff id 12345 is not working",
    ],
)
def test_personal_questions_are_detected(text):
    assert is_personal(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "How many days of annual leave do I get?",
        "What is my annual leave entitlement?",
        "Can I carry forward unused leave?",
        "Berapa hari cuti tahunan untuk pekerja?",
        "What is the notice period during probation?",
        "Up to 5 unused days can be carried forward.",
    ],
)
def test_general_policy_questions_are_not_personal(text):
    assert is_personal(text) is False


def test_language_tag_separates_malay_from_english():
    assert language_tag("Berapa hari cuti tahunan?") == "ms"
    assert language_tag("How many days of annual leave?") == "en"


def test_question_features_keep_numbers_and_negation():
    assert QuestionFeatures.of("Can I carry forward 5 days?").numbers == ("5",)
    assert QuestionFeatures.of("Is leave paid without a certificate?").negated is True
    assert QuestionFeatures.of("Is leave paid with a certificate?").negated is False
    assert QuestionFeatures.of("Can't I take leave?").negated is True


def test_every_scope_field_changes_the_key():
    base = CacheScope("1:2026-12-01", "p1", "m1", "aud", "var", "en")
    keys = {answer_key(base, QUESTION)}
    for field in dataclasses.fields(CacheScope):
        keys.add(answer_key(dataclasses.replace(base, **{field.name: "other"}), QUESTION))
    assert len(keys) == 1 + len(dataclasses.fields(CacheScope))
    assert answer_key(base, QUESTION + "?") == answer_key(base, QUESTION.upper())


def test_keys_never_contain_the_question():
    key = answer_key(CacheScope("1", "p", "m", "a", "v", "en"), QUESTION)
    assert len(key) == 64 and "leave" not in key


# ---- answer cache ----------------------------------------------------------------------------------
@pytest.fixture
def cache_parts(make_settings):
    def _make(**overrides):
        settings = make_settings(**overrides)
        backend = MemoryBackend()
        embedder = FakeEmbedder()
        cache = AnswerCache(
            backend,
            settings,
            semantic=MemorySemanticIndex(),
            embedder=memory_cached_embedder(embedder, model="fake", dimensions=64),
        )
        return cache, backend, embedder

    return _make


async def _store(cache, question=QUESTION, user=USER, preferences=None):
    hit, ref = await cache.lookup(question, user=user, preferences=preferences)
    assert hit is None and ref.status == "miss"
    await cache.store(ref, question=question, answer=ANSWER, citations=CITATIONS, docs=DOCS)
    return ref


async def test_exact_hit_returns_the_stored_answer(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache)
    hit, ref = await cache.lookup(QUESTION.upper() + "?", user=USER, preferences={})
    assert (hit.answer, hit.citations, hit.docs, hit.match) == (ANSWER, CITATIONS, DOCS, "exact")
    assert ref.status == "hit"


async def test_semantic_hit_for_a_near_identical_question(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache)
    hit, _ = await cache.lookup(NEAR, user=USER, preferences={})
    assert hit is not None and hit.match == "semantic" and hit.similarity >= 0.95


@pytest.mark.parametrize(
    "first, second",
    [
        (
            "Can I carry forward 5 days of annual leave this year",
            "Can I carry forward 10 days of annual leave this year",
        ),
        (
            "Is sick leave paid with a medical certificate here",
            "Is sick leave paid without a medical certificate here",
        ),
    ],
)
async def test_similar_questions_with_different_numbers_or_negation_miss(cache_parts, first, second):
    cache, _, _ = cache_parts()
    await _store(cache, first)
    hit, _ = await cache.lookup(second, user=USER, preferences={})
    assert hit is None


async def test_semantic_cache_respects_its_threshold(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache)
    hit, _ = await cache.lookup(
        "How many days of paid sick leave do I get each year", user=USER, preferences={}
    )
    assert hit is None  # one word different in eleven: below 0.95


async def test_semantic_cache_can_be_turned_off(cache_parts):
    cache, _, _ = cache_parts(semantic_cache_enabled=False)
    await _store(cache)
    assert (await cache.lookup(NEAR, user=USER, preferences={}))[0] is None
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is not None


async def test_invalidate_makes_every_answer_unreachable(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache)
    assert await cache.invalidate() == 1
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None
    assert (await cache.lookup(NEAR, user=USER, preferences={}))[0] is None


async def test_a_new_day_is_a_new_scope(cache_parts, monkeypatch):
    """Documents start and stop being in force by date: yesterday's answers are not reused."""
    cache, _, _ = cache_parts()
    monkeypatch.setattr(response_cache, "utc_today", lambda: date(2026, 12, 1))
    await _store(cache)
    monkeypatch.setattr(response_cache, "utc_today", lambda: date(2026, 12, 2))
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None


async def test_audience_language_preference_prompt_and_model_partition_the_cache(cache_parts, monkeypatch):
    cache, _, _ = cache_parts()
    await _store(cache)
    other = USER.model_copy(update={"country": "SG"})
    assert (await cache.lookup(QUESTION, user=other, preferences={}))[0] is None
    assert (await cache.lookup(QUESTION, user=USER, preferences={"language": "ms"}))[0] is None
    # Another user with the same attributes shares the (non-personal) answer.
    same = USER.model_copy(update={"user_id": "someone-else"})
    assert (await cache.lookup(QUESTION, user=same, preferences={}))[0] is not None
    # Another prompt set (Stage 8: PROMPT_VERSION, or a rollback) never reads these answers.
    other_prompts = AnswerCache(cache._backend, cache._settings, prompt_version="v1:0123456789ab")
    assert (await other_prompts.lookup(QUESTION, user=USER, preferences={}))[0] is None
    assert cache.prompt_version.startswith("v2:")
    other_model, _, _ = cache_parts(llm_model_name="another-model")
    other_model._backend = cache._backend
    other_model.kb = cache.kb
    assert (await other_model.lookup(QUESTION, user=USER, preferences={}))[0] is None


async def test_entries_expire(cache_parts):
    cache, backend, _ = cache_parts(answer_cache_ttl_seconds=60)
    now = [1000.0]
    backend._clock = lambda: now[0]
    await _store(cache)
    now[0] += 61
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None


async def test_unreadable_entries_are_misses(cache_parts):
    cache, backend, _ = cache_parts()
    ref = await _store(cache)
    await backend.set(ANSWER_PREFIX + ref.key, b"not json", 60)
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None


async def test_a_semantic_outage_is_a_miss_not_an_error(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache)

    async def broken(*args, **kwargs):
        raise ConnectionError("qdrant down")

    cache._semantic.search = broken
    cache._semantic.add = broken
    hit, _ = await cache.lookup(NEAR, user=USER, preferences={})
    assert hit is None
    ref = CacheRef(scope="s", key="k", kb="1", status="miss")
    await cache.store(ref, question="another question", answer=ANSWER, citations=[], docs=[])  # no raise


async def test_invalidation_fails_loudly(cache_parts):
    cache, backend, _ = cache_parts()

    async def broken(key):
        raise ConnectionError("redis down")

    backend.incr = broken
    with pytest.raises(ConnectionError):
        await cache.invalidate()


async def test_semantic_lookup_reuses_the_cached_query_embedding(cache_parts):
    cache, _, embedder = cache_parts()
    await _store(cache)
    await cache.lookup(NEAR, user=USER, preferences={})
    await cache.lookup(NEAR, user=USER, preferences={})
    assert embedder.queries.count("So how many days of paid annual leave do I get each year") == 1


# ---- semantic indexes: memory and Qdrant behave the same ---------------------------------------------
@pytest.fixture(params=["memory", "qdrant"])
async def index(request):
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731
    if request.param == "memory":
        yield MemorySemanticIndex(clock=clock), now
        return
    client = AsyncQdrantClient(location=":memory:")
    index = QdrantSemanticIndex(client, "hr_answer_cache_test", FakeEmbedder.DIMENSIONS, clock=clock)
    await index.ensure()
    await index.ensure()  # idempotent
    yield index, now
    await client.close()


async def test_index_finds_only_close_vectors_in_the_same_scope(index):
    idx, _ = index
    features = QuestionFeatures.of(QUESTION)
    vector = FakeEmbedder.vector(QUESTION)
    await idx.add(vector, scope="s1", key="k1", features=features, kb="1:d", ttl=60)
    near = FakeEmbedder.vector("So " + QUESTION)
    assert (await idx.search(near, scope="s1", features=features, threshold=0.95)).key == "k1"
    assert await idx.search(near, scope="s2", features=features, threshold=0.95) is None
    far = FakeEmbedder.vector("What is the dress code at the office")
    assert await idx.search(far, scope="s1", features=features, threshold=0.95) is None
    other = QuestionFeatures(numbers=("5",), negated=False)
    assert await idx.search(vector, scope="s1", features=other, threshold=0.95) is None


async def test_index_entries_expire_and_purge_drops_other_kb_versions(index):
    idx, now = index
    features = QuestionFeatures.of(QUESTION)
    vector = FakeEmbedder.vector(QUESTION)
    await idx.add(vector, scope="s1", key="k1", features=features, kb="1:d", ttl=60)
    now[0] += 61
    assert await idx.search(vector, scope="s1", features=features, threshold=0.95) is None
    await idx.add(vector, scope="s1", key="k2", features=features, kb="1:d", ttl=60)
    await idx.purge(keep_kb="2:d")
    now[0] -= 61
    assert await idx.search(vector, scope="s1", features=features, threshold=0.95) is None


# ---- cached embeddings (LangChain CacheBackedEmbeddings) ---------------------------------------------
async def test_query_and_passage_embeddings_are_cached_separately():
    embedder = FakeEmbedder()
    cached = memory_cached_embedder(embedder, model="m", dimensions=64)
    first = await cached.embed_query("annual leave")
    assert await cached.embed_query("annual leave") == first
    assert embedder.queries == ["annual leave"]
    await cached.embed_documents(["annual leave", "sick leave"])
    await cached.embed_documents(["annual leave", "maternity leave"])
    # The query cache never answers a passage request (task-aware v3 embeddings differ).
    assert embedder.documents == ["annual leave", "sick leave", "maternity leave"]


class _Redis:
    """Just the commands the byte store uses."""

    def __init__(self, fail: bool = False) -> None:
        self.values: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail

    async def mget(self, keys):
        if self.fail:
            raise ConnectionError("redis down")
        return [self.values.get(key) for key in keys]

    def pipeline(self, transaction=True):
        redis = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def set(self, key, value, ex=None):
                self.ops.append((key, value, ex))

            async def execute(self):
                if redis.fail:
                    raise ConnectionError("redis down")
                for key, value, ex in self.ops:
                    redis.values[key], redis.ttls[key] = value, ex

        return _Pipe()


async def test_redis_embedding_cache_namespaces_keys_by_model_and_sets_a_ttl():
    redis, embedder = _Redis(), FakeEmbedder()
    cached = redis_cached_embedder(embedder, redis, model="jina-embeddings-v3", dimensions=1024, ttl=3600)
    await cached.embed_query("annual leave")
    await cached.embed_query("annual leave")
    await cached.embed_documents(["annual leave"])
    assert embedder.queries == ["annual leave"] and embedder.documents == ["annual leave"]
    keys = sorted(redis.values)
    assert len(keys) == 2 and keys[0].startswith(PASSAGE_PREFIX + "jina-embeddings-v3:1024:")
    assert keys[1].startswith(QUERY_PREFIX + "jina-embeddings-v3:1024:")
    assert all("annual" not in key for key in keys) and set(redis.ttls.values()) == {3600}
    other_model = redis_cached_embedder(
        embedder, redis, model="jina-embeddings-v4", dimensions=1024, ttl=3600
    )
    await other_model.embed_query("annual leave")
    assert embedder.queries == ["annual leave", "annual leave"]  # a new model never reads old vectors


async def test_redis_embedding_cache_fails_open():
    embedder = FakeEmbedder()
    cached = redis_cached_embedder(embedder, _Redis(fail=True), model="m", dimensions=64, ttl=60)
    assert await cached.embed_query("annual leave") == FakeEmbedder.vector("annual leave")
    assert await cached.embed_documents(["a", "b"]) == [FakeEmbedder.vector("a"), FakeEmbedder.vector("b")]


def test_redis_byte_store_is_async_only():
    store = RedisByteStore(_Redis(), prefix="p:", ttl_seconds=1)
    with pytest.raises(NotImplementedError):
        store.mget(["k"])


# ---- memory backend ---------------------------------------------------------------------------------
async def test_memory_backend_counters_and_hashes_expire():
    now = [0.0]
    backend = MemoryBackend(clock=lambda: now[0])
    assert [await backend.incr("c"), await backend.incr("c")] == [1, 2]
    await backend.hincrbyfloat("h", {"a": 1.5, "b": 1}, ttl=10)
    await backend.hincrbyfloat("h", {"a": 1}, ttl=10)
    assert await backend.hgetall("h") == {"a": 2.5, "b": 1.0}
    now[0] = 11
    assert await backend.hgetall("h") == {} and await backend.incr("c") == 3  # the counter has no TTL


# ---- adversarial review fixes (findings 5 and 7) -------------------------------------------------
def test_number_words_count_as_numbers():
    """Finding 5: "five days" and "ten days" must not share an answer."""
    assert QuestionFeatures.of("Can I carry forward five days?").numbers == ("5",)
    assert QuestionFeatures.of("Can I carry forward ten days?").numbers == ("10",)
    assert QuestionFeatures.of("Boleh saya bawa ke hadapan lima hari cuti?").numbers == ("5",)
    assert QuestionFeatures.of("Can I carry forward 5 days?") == QuestionFeatures.of(
        "Can I carry forward five days?"
    )


async def test_similar_questions_with_different_number_words_miss(cache_parts):
    cache, _, _ = cache_parts()
    await _store(cache, "Can I carry forward five days of annual leave this year")
    assert (
        await cache.lookup(
            "Can I carry forward ten days of annual leave this year", user=USER, preferences={}
        )
    )[0] is None


def test_keys_are_keyed_hashes_when_a_secret_is_configured(make_settings):
    """Finding 7: with a server key, a guessed question cannot be confirmed by hashing it."""
    from hr_assistant.cache.keys import cache_secret, keyed_hash

    scope = CacheScope("1", "p", "m", "a", "v", "en")
    secret = cache_secret(make_settings(gateway_user_hash_key="server-key"))
    assert secret and cache_secret(make_settings()) == b""
    assert answer_key(scope, QUESTION, secret) != answer_key(scope, QUESTION)
    assert answer_key(scope, QUESTION, secret) == answer_key(scope, QUESTION.upper(), secret)
    other = cache_secret(make_settings(gateway_user_hash_key="other-key"))
    assert keyed_hash("annual leave", secret) != keyed_hash("annual leave", other)


async def test_embedding_cache_keys_use_the_secret():
    import hashlib

    redis, embedder = _Redis(), FakeEmbedder()
    cached = redis_cached_embedder(embedder, redis, model="m", dimensions=64, ttl=60, secret=b"k" * 32)
    await cached.embed_query("annual leave")
    (key,) = redis.values
    assert hashlib.sha256(b"annual leave").hexdigest() not in key


def test_the_review_policy_is_part_of_the_scope():
    """Finding 1: HR review on/off (and its rules) partition the cache."""
    base = CacheScope("1", "p", "m", "a", "v", "en", review_policy="hitl=True:rules=x")
    off = dataclasses.replace(base, review_policy="hitl=False:rules=x")
    assert answer_key(base, QUESTION) != answer_key(off, QUESTION)


async def test_evict_removes_one_answer(cache_parts):
    cache, _, _ = cache_parts()
    ref = await _store(cache)
    await _store(cache, "What is the notice period during probation for new staff")
    await cache.evict(ref.key)
    assert (await cache.lookup(QUESTION, user=USER, preferences={}))[0] is None
    assert (await cache.lookup(NEAR, user=USER, preferences={}))[0] is None  # semantic too
    other = "What is the notice period during probation for new staff"
    assert (await cache.lookup(other, user=USER, preferences={}))[0] is not None
