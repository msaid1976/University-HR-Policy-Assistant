"""Stage 7 answer cache in the real graph (Checkpoint 7).

* A repeated question is a cache hit, with lower latency and no model, retrieval or
  context/output-guard calls; the input guard still runs first.
* Publishing a document (the knowledge-base version) invalidates the cache.
* Personal, ungrounded, sensitive, HR-reviewed, blocked or context-dependent answers are
  never cached.
* A cache outage never costs the answer.
* Every turn's cost is recorded, including cache hits.

The real graph, checkpointer (in memory), chat service, answer cache, semantic index and
embedding cache run; only models and retrieval are scripted (``tests/graph_fakes.py``).
"""

from __future__ import annotations

import asyncio
import time

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.cache.backend import MemoryBackend
from hr_assistant.cache.embeddings import memory_cached_embedder
from hr_assistant.cache.response_cache import AnswerCache
from hr_assistant.cache.semantic_cache import MemorySemanticIndex
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.graph import prompts
from hr_assistant.graph.builder import build_graph
from hr_assistant.guardrails import REFUSAL_MESSAGE
from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.observability import costs
from hr_assistant.observability.costs import CostRecorder
from hr_assistant.services.chat_service import ChatService
from tests.conftest import VALID_RUNTIME
from tests.graph_fakes import FakeAdapters, FakeEmbedder

USER = UserProfile(user_id="dev-user", role="employee")
QUESTION = "How many days of paid annual leave do I get each year?"
EXPENSIVE = ("route", "retrieve", "context_check", "grade", "generate", "groundedness", "output_check")


class _Guard:
    def __init__(self) -> None:
        self.result = GuardResult.allow()
        self.calls = 0

    async def check(self, text, **kwargs):
        self.calls += 1
        return self.result


class Env:
    """The container pieces the fake adapters use, with the real answer cache."""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.input = _Guard()
        self.output = _Guard()
        self.backend = MemoryBackend()
        self.embedder = FakeEmbedder()
        self.answer_cache = AnswerCache(
            self.backend,
            settings,
            semantic=MemorySemanticIndex(),
            embedder=memory_cached_embedder(self.embedder, model="fake", dimensions=64),
        )
        self.adapters = FakeAdapters(self)
        self.costs = CostRecorder(self.backend, settings)
        self.service = ChatService(
            build_graph(self.adapters, settings, checkpointer=InMemorySaver()),
            preferences=PreferenceStore(InMemoryStore()),
            budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
            cost_recorder=self.costs,
        )
        self._n = 0

    def input_guardrails(self, **_):
        return self.input

    def output_guard(self, **_):
        return self.output

    async def ask(self, question=QUESTION, thread_id=None, user=USER):
        self._n += 1
        return await self.service.chat(
            question, user=user, request_id=f"req-cache-{self._n:04d}", thread_id=thread_id
        )

    def expensive_calls(self) -> list[str]:
        return [name for name, _ in self.adapters.calls if name in EXPENSIVE]

    def reset_calls(self) -> None:
        self.adapters.calls.clear()


@pytest.fixture
def env(make_settings):
    def _make(**overrides):
        return Env(make_settings(**{**VALID_RUNTIME, **overrides}))

    return _make


# ---- hits ---------------------------------------------------------------------------------------
async def test_a_repeated_question_is_served_from_the_cache(env):
    e = env()
    first = await e.ask()
    assert first.cached is None and "Answer cache: stored" in first.trace
    e.reset_calls()
    inputs_before = e.input.calls

    second = await e.ask()

    assert second.cached == "exact" and "Answer cache: hit (exact)" in second.trace
    assert (second.answer, second.citations, second.source_used) == (
        first.answer,
        first.citations,
        "private_kb",
    )
    assert second.grounded and second.docs == first.docs
    assert e.expensive_calls() == []  # no router, retrieval, model, judge, context or output guard
    assert e.input.calls == inputs_before + 1  # the input guard still checks the question first


async def test_a_hit_is_faster_than_a_miss(env):
    e = env()
    real_generate = e.adapters.generate

    async def slow_generate(*args, **kwargs):
        await asyncio.sleep(0.3)  # stands in for the answer model
        return await real_generate(*args, **kwargs)

    e.adapters.generate = slow_generate
    started = time.perf_counter()
    await e.ask()
    miss = time.perf_counter() - started
    started = time.perf_counter()
    hit = await e.ask()
    assert hit.cached == "exact" and time.perf_counter() - started < miss / 3


async def test_a_hit_in_a_conversation_is_saved_to_the_thread(env):
    e = env()
    await e.ask()
    other = await e.ask("Thanks!")
    hit = await e.ask(QUESTION, thread_id=other.thread_id)
    assert hit.cached == "exact" and hit.message_id
    thread = await e.service.get_thread(other.thread_id, user=USER)
    assert [m["content"] for m in thread["messages"]][-2:] == [QUESTION, hit.answer]


async def test_a_near_identical_question_is_a_semantic_hit(env):
    e = env()
    await e.ask()
    e.reset_calls()
    result = await e.ask("So how many days of paid annual leave do I get each year?")
    # The router confirms a reworded question is an ordinary KB question (review finding 1);
    # nothing else runs.
    assert result.cached == "semantic" and e.expensive_calls() == ["route"]


async def test_a_reworded_question_the_router_calls_sensitive_goes_to_hr_not_the_cache(env):
    """Review finding 1: the router never ran on a semantic hit, so it could skip HR review."""
    e = env()
    await e.ask()
    e.reset_calls()
    e.adapters.route_result = "sensitive"
    result = await e.ask("So how many days of paid annual leave do I get each year?")
    assert result.cached is None and result.status == "pending_review"
    assert e.expensive_calls().count("route") == 1  # the label is reused, not asked twice
    assert "Answer cache: similar answer not used" in result.trace


async def test_answers_cached_while_hr_review_was_off_are_not_served_once_it_is_on(env):
    """Review finding 1: the HR-review policy is part of the cache scope."""
    off = env(hitl_enabled=False)
    off.adapters.route_result = "sensitive"  # without HR review, a sensitive label is just KB
    assert (await off.ask()).source_used == "private_kb"
    assert (await off.ask()).cached == "exact"
    on = env()
    on.answer_cache = AnswerCache(
        off.backend, on.settings, semantic=off.answer_cache._semantic, embedder=off.answer_cache._embedder
    )
    on.adapters.route_result = "sensitive"
    result = await on.ask()
    assert result.cached is None and result.status == "pending_review"


async def test_a_question_with_another_number_is_answered_afresh(env):
    e = env()
    await e.ask("Can I carry forward 5 days of my unused annual leave to next year?".replace("my ", ""))
    e.reset_calls()
    result = await e.ask("Can I carry forward 10 days of unused annual leave to next year?")
    assert result.cached is None and "generate" in e.expensive_calls()


async def test_another_users_identical_question_shares_the_answer_only_with_the_same_audience(env):
    e = env()
    await e.ask()
    colleague = USER.model_copy(update={"user_id": "colleague"})
    assert (await e.ask(user=colleague)).cached == "exact"
    other_country = USER.model_copy(update={"user_id": "sg-user", "country": "SG"})
    assert (await e.ask(user=other_country)).cached is None


# ---- invalidation -------------------------------------------------------------------------------
async def test_publishing_a_document_invalidates_the_cache(env):
    e = env()
    await e.ask()
    assert (await e.ask()).cached == "exact"
    await e.answer_cache.invalidate()  # what every ingest, publish or archive calls
    e.reset_calls()
    after = await e.ask()
    assert after.cached is None and "generate" in e.expensive_calls()
    assert (await e.ask()).cached == "exact"  # the new answer is cached under the new version


# ---- never cached ---------------------------------------------------------------------------------
async def _not_cached(e, question=QUESTION):
    await e.ask(question)
    e.reset_calls()
    second = await e.ask(question)
    assert second.cached is None
    return second


async def test_personal_questions_bypass_the_cache_entirely(env):
    e = env()
    second = await _not_cached(e, "What is my leave balance for this year?")
    assert "generate" in e.expensive_calls()
    assert e.embedder.queries == []  # not even looked up (no semantic probe)
    assert not any(step.startswith("Answer cache") for step in second.trace)


async def test_answers_with_personal_data_are_not_stored(env):
    e = env()
    e.adapters.answer = "Email hr-team@example.com: you get 20 days of paid annual leave."
    await _not_cached(e)
    assert "generate" in e.expensive_calls()


async def test_ungrounded_answers_are_not_cached(env):
    e = env(hitl_enabled=False)
    e.adapters.grounded = [False, False, False, False]
    first = await e.ask()
    assert first.source_used == "insufficient_evidence"
    e.adapters.grounded = [False, False]
    assert (await e.ask()).cached is None


async def test_ungrounded_drafts_held_for_hr_are_not_cached(env):
    e = env()
    e.adapters.grounded = [False, False]
    assert (await e.ask()).status == "pending_review"
    assert (await e.ask()).cached is None


async def test_weak_evidence_is_not_cached(env):
    e = env()
    e.adapters.grades = ["weak", "weak", "weak", "weak"]
    await e.ask()
    assert (await e.ask()).cached is None


async def test_sensitive_questions_go_to_hr_not_the_cache(env):
    e = env()
    first = await e.ask("What is the process to report harassment by a colleague?")
    assert first.status == "pending_review" or first.source_used != "private_kb"
    e2 = env()
    e2.adapters.route_result = "sensitive"  # the router's label (no keyword)
    await e2.ask()
    e2.adapters.route_result = "kb"
    assert (await e2.ask()).cached is None


async def test_answers_that_decide_a_case_are_not_cached(env):
    e = env(hitl_enabled=False)
    e.adapters.decisions = [True]
    await e.ask()
    assert (await e.ask()).cached is None


async def test_blocked_answers_are_not_cached(env):
    e = env()
    e.output.result = GuardResult.block("secret_leak", Severity.HIGH, "x")
    first = await e.ask()
    assert first.answer == REFUSAL_MESSAGE
    e.output.result = GuardResult.allow()
    assert (await e.ask()).cached is None


async def test_a_question_the_input_guard_blocks_is_refused_even_if_cached(env):
    e = env()
    await e.ask()
    e.input.result = GuardResult.block("prompt_injection", Severity.HIGH, "x")
    result = await e.ask()
    assert result.answer == REFUSAL_MESSAGE and result.cached is None


async def test_answers_written_with_conversation_context_are_not_stored(env):
    e = env(memory_max_history_tokens=20)  # older turns are folded into a summary
    first = await e.ask("How do I apply for leave?")
    await e.ask("Who approves my leave application?", thread_id=first.thread_id)
    assert (await e.service.get_thread(first.thread_id, user=USER))["summary"]
    follow_up = await e.ask(
        "And how many days of paid annual leave do I get each year?", thread_id=first.thread_id
    )
    assert follow_up.cached is None
    e.reset_calls()
    fresh = await e.ask("And how many days of paid annual leave do I get each year?")
    assert fresh.cached is None and "generate" in e.expensive_calls()


async def test_small_talk_and_out_of_scope_are_not_cached(env):
    e = env()
    await e.ask("Hello!")
    assert (await e.ask("Hello!")).cached is None
    e.adapters.route_result = "out_of_scope"
    await e.ask("What is the weather in Paris tomorrow?")
    e.reset_calls()
    again = await e.ask("What is the weather in Paris tomorrow?")
    assert again.cached is None and again.answer == prompts.OUT_OF_SCOPE_ANSWER


async def test_the_cache_can_be_turned_off(env):
    e = env(answer_cache_enabled=False)
    await e.ask()
    second = await e.ask()
    assert second.cached is None and not any(step.startswith("Answer cache") for step in second.trace)


# ---- failures -------------------------------------------------------------------------------------
async def test_a_cache_outage_costs_latency_not_the_answer(env):
    e = env()

    async def down(*args, **kwargs):
        raise ConnectionError("redis down")

    e.backend.get = down
    e.backend.set = down
    result = await e.ask()
    assert result.source_used == "private_kb" and result.answer == e.adapters.answer
    assert "Answer cache: unavailable" in result.trace


async def test_a_failed_cache_write_still_delivers_the_answer(env):
    e = env()

    async def down(*args, **kwargs):
        raise ConnectionError("redis down")

    e.backend.set = down
    result = await e.ask()
    assert result.answer == e.adapters.answer and "Answer cache: stored" not in result.trace


# ---- cost per turn ---------------------------------------------------------------------------------
async def test_every_turn_is_metered_and_cache_hits_cost_less(env):
    e = env()
    real_generate = e.adapters.generate

    async def priced_generate(question, docs, summary, ctx, *, strict):
        costs.record_llm_call(
            route="assistant",
            model="openai/gpt-oss-20b",
            prompt_tokens=1000,
            completion_tokens=200,
            cost=0.000135,
        )
        return await real_generate(question, docs, summary, ctx, strict=strict)

    e.adapters.generate = priced_generate
    await e.ask()
    await e.ask()
    day = (await e.costs.summary(1))[0]
    assert day["requests"] == 2 and day["cache_hits"] == 1
    assert day["cost_usd"] == pytest.approx(0.000135) and day["llm_calls"] == 1
    assert day["top_users"][0]["requests"] == 2
    assert costs.current_turn() is None  # every metered turn was closed


async def test_a_failed_turn_is_still_metered(env):
    e = env()
    e.adapters.generate_error = ConnectionError("model down")
    with pytest.raises(ConnectionError):
        await e.ask()
    assert (await e.costs.summary(1))[0]["requests"] == 1 and costs.current_turn() is None


async def test_a_turn_cancelled_by_its_deadline_is_still_metered(env):
    """Review finding 2: the record must survive the route's cancel scope (and a backend that
    really awaits, unlike the in-memory one)."""
    import anyio

    e = env()
    plain_write = e.backend.hincrbyfloat

    async def slow_write(*args, **kwargs):
        await asyncio.sleep(0.01)  # a network round trip, as with Redis
        await plain_write(*args, **kwargs)

    e.backend.hincrbyfloat = slow_write
    real_generate = e.adapters.generate

    async def slow_generate(*args, **kwargs):
        await asyncio.sleep(5)
        return await real_generate(*args, **kwargs)

    e.adapters.generate = slow_generate
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.2):
            await e.ask()
    assert (await e.costs.summary(1))[0]["requests"] == 1


async def test_a_release_after_hr_review_is_not_counted_as_a_request(env):
    e = env()
    e.adapters.route_result = "sensitive"
    held = await e.ask()
    assert held.status == "pending_review"
    usage = costs.TurnUsage()
    await e.costs.record_turn(
        user_id="dev-user", request_id="r", usage=usage, kind="review_release", cache=None
    )
    day = (await e.costs.summary(1))[0]
    assert (day["requests"], day["review_releases"]) == (1, 1)
