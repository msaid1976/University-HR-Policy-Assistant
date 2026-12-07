"""Stage 8 monitoring, prompt versions and online eval, on the real graph and chat service.

Only models and retrieval are scripted (``tests/graph_fakes.py``).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.exceptions import DependencyUnavailableError
from hr_assistant.evaluation.online import OnlineEvaluator
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.gateway.client import LLMGateway
from hr_assistant.graph.builder import build_graph
from hr_assistant.graph.runtime import Assessment, GraphRuntime
from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.model_guard import FAILED_CLOSED_RATIONALE
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.observability import metrics
from hr_assistant.prompts.registry import DEFAULT_VERSION, load_version
from hr_assistant.services.chat_service import ChatService
from tests.conftest import VALID_RUNTIME
from tests.graph_fakes import FakeAdapters
from tests.unit.test_gateway import FakeRedis

USER = UserProfile(user_id="dev-user", role="employee")
QUESTION = "How many days of paid annual leave do I get per year?"


@pytest.fixture(autouse=True)
def _clean_metrics():
    metrics.reset()
    yield
    metrics.reset()


class _Guard:
    def __init__(self) -> None:
        self.result = GuardResult.allow()

    async def check(self, text, **kwargs):
        return self.result


class _Costs:
    def __init__(self) -> None:
        self.turns: list[dict] = []

    async def record_turn(self, **kwargs):
        self.turns.append(kwargs)


class Env:
    def __init__(self, settings, *, prompts=None, online=None) -> None:
        self.input, self.output = _Guard(), _Guard()
        self.adapters = FakeAdapters(self)
        self.costs = _Costs()
        self.service = ChatService(
            build_graph(self.adapters, settings, checkpointer=InMemorySaver(), prompts=prompts),
            preferences=PreferenceStore(InMemoryStore()),
            budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
            cost_recorder=self.costs,
            prompts=prompts,
            online_eval=online,
        )

    def input_guardrails(self, **_):
        return self.input

    def output_guard(self, **_):
        return self.output

    async def ask(self, question=QUESTION):
        return await self.service.chat(question, user=USER, request_id="req-monitor-01")


@pytest.fixture
def env(make_settings):
    def _make(**kwargs):
        overrides = {k: v for k, v in kwargs.items() if k not in ("prompts", "online")}
        settings = make_settings(**{**VALID_RUNTIME, **overrides})
        return Env(settings, prompts=kwargs.get("prompts"), online=kwargs.get("online"))

    return _make


# ---- turn outcomes, latency and guard verdicts -------------------------------------------------------
async def test_an_answered_turn_is_counted_with_its_latency_and_guard_verdicts(env):
    result = await env().ask()
    assert result.outcome == "answered"
    assert metrics.counter_value("hr_chat_turns", kind="chat", outcome="answered", source="private_kb") == 1
    assert len(metrics.observations("hr_chat_latency_seconds", outcome="answered")) == 1
    assert metrics.counter_value("hr_guard_verdicts", stage="output", verdict="allow") == 1


async def test_a_refused_turn_is_counted_as_refused(env):
    e = env()
    e.input.result = GuardResult.block("prompt_injection", Severity.HIGH, "x")
    assert (await e.ask()).outcome == "refused"
    assert metrics.counter_value("hr_chat_turns", outcome="refused") == 1
    assert metrics.counter_value("hr_guard_verdicts", stage="input", verdict="block", unavailable=False) == 1


async def test_a_guard_outage_is_counted_apart_from_a_policy_block(env):
    """The eval and alert A2 must tell B3 (provider limits) from real refusals."""
    e = env()
    e.output.result = GuardResult.block("output_policy", Severity.HIGH, FAILED_CLOSED_RATIONALE)
    result = await e.ask()
    assert result.guard_unavailable and result.outcome == "guard_unavailable"
    assert metrics.counter_value("hr_chat_turns", outcome="guard_unavailable") == 1
    assert metrics.counter_value("hr_guard_verdicts", stage="output", unavailable=True) == 1
    assert e.costs.turns[-1]["guard_unavailable"] is True and e.costs.turns[-1]["guard_blocked"] is True


async def test_a_held_turn_is_counted_as_pending_review(env):
    e = env()
    result = await e.ask("My manager keeps harassing me, what can I do?")
    assert result.outcome == "pending_review"
    assert metrics.counter_value("hr_chat_turns", outcome="pending_review") == 1


async def test_a_failed_turn_is_counted_as_an_error(env):
    e = env()
    e.adapters.generate_error = ConnectionError("model down")
    with pytest.raises(ConnectionError):
        await e.ask()
    assert metrics.counter_value("hr_chat_errors", kind="chat", error="ConnectionError") == 1
    assert metrics.counter_value("hr_chat_turns", outcome="error") == 1
    assert e.costs.turns[-1]["outcome"] == "error"


async def test_the_cost_event_carries_the_turn_outcome_latency_and_prompt_version(env):
    e = env()
    await e.ask()
    turn = e.costs.turns[-1]
    assert turn["outcome"] == "answered" and turn["latency_s"] >= 0
    assert turn["prompt_version"] == load_version(DEFAULT_VERSION).fingerprint
    assert turn["guard_blocked"] is False and turn["guard_unavailable"] is False


async def test_the_request_trace_is_tagged_with_the_prompt_version(env, monkeypatch):
    tagged: list[str] = []
    monkeypatch.setattr("hr_assistant.services.chat.recording._tag_current_span", tagged.append)
    result = await env().ask()
    assert tagged == [load_version(DEFAULT_VERSION).fingerprint] == [result.prompt_version]


# ---- the selected prompt set is the one used ---------------------------------------------------------
def _custom_prompts():
    v1 = load_version("v1")
    return v1.model_copy(
        update={
            "version": "v2",
            "ANSWER_SYSTEM": "V2 ANSWER RULES.",
            "OUT_OF_SCOPE_ANSWER": "V2: that is not an HR question.",
            "PENDING_REVIEW_ANSWER": "V2 held for HR ({reference}).",
        }
    )


async def test_the_graph_and_service_use_the_selected_prompt_set(env):
    prompts = _custom_prompts()
    e = env(prompts=prompts)
    e.adapters.route_result = "out_of_scope"
    assert (await e.ask("What is the weather in Paris tomorrow?")).answer == "V2: that is not an HR question."
    held = await e.ask("My manager keeps harassing me, what can I do?")
    assert held.answer.startswith("V2 held for HR") and held.prompt_version == prompts.fingerprint


async def test_the_runtime_sends_the_selected_answer_prompt(make_settings):
    calls: list = []

    class _Gateway:
        async def chat(self, route, messages, **kwargs):
            calls.append(messages)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    from hr_assistant.graph.state import TurnContext

    runtime = GraphRuntime(
        make_settings(**VALID_RUNTIME),
        gateway=_Gateway(),
        retriever=None,
        input_guardrails=lambda **_: None,
        output_guard=lambda **_: None,
        context_guard=lambda **_: None,
        prompts=_custom_prompts(),
    )
    ctx = TurnContext(
        question="q", request_id="r-1", user=USER, budget=RequestBudget(max_calls=2, max_tokens=9000)
    )
    await runtime.generate("q", [{"text": "policy"}], "", ctx, strict=False)
    assert calls[0][0]["content"] == "V2 ANSWER RULES."


# ---- gateway failures by kind ------------------------------------------------------------------------
def _response(status: int) -> httpx.Response:
    return httpx.Response(
        status, request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    )


@pytest.mark.parametrize(
    "error, kind",
    [
        (RateLimitError("limit", response=_response(429), body=None), "rate_limited"),
        (InternalServerError("down", response=_response(503), body=None), "server_error"),
        (APITimeoutError(request=httpx.Request("POST", "https://x")), "timeout"),
        (APIConnectionError(request=httpx.Request("POST", "https://x")), "connection"),
    ],
)
async def test_gateway_failures_are_counted_by_kind(runtime_settings, error, kind):
    class _Client:
        chat = SimpleNamespace(completions=None)

        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **kwargs):
            raise error

        async def close(self):
            return None

    gateway = LLMGateway(runtime_settings, redis=FakeRedis(), client_factory=lambda **_: _Client())
    with pytest.raises(type(error)):
        await gateway.chat(
            "guard",
            [{"role": "user", "content": "hi"}],
            request_id="r",
            user_id="u",
            budget=RequestBudget(max_calls=2, max_tokens=5000),
            max_tokens=10,
        )
    assert metrics.counter_value("hr_gateway_failures", route="guard", kind=kind) == 1
    assert metrics.events("gateway call failed")[-1][1] == {"route": "guard", "kind": kind}


async def test_an_open_breaker_is_counted(runtime_settings):
    gateway = LLMGateway(runtime_settings, redis=FakeRedis())

    async def refuse():
        raise DependencyUnavailableError("open")

    gateway.breaker.allow = refuse
    with pytest.raises(DependencyUnavailableError):
        await gateway.chat(
            "assistant",
            [],
            request_id="r",
            user_id="u",
            budget=RequestBudget(max_calls=1, max_tokens=99),
            max_tokens=1,
        )
    assert metrics.counter_value("hr_gateway_failures", route="assistant", kind="breaker_open") == 1


# ---- online eval -----------------------------------------------------------------------------------
class _Assess:
    def __init__(self, grounded=True, delay=0.0, error=None):
        self.grounded, self.delay, self.error = grounded, delay, error
        self.calls: list = []

    async def __call__(self, answer, docs, ctx):
        self.calls.append((answer, len(docs), ctx.user.user_id))
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return Assessment(grounded=self.grounded)


def _online(make_settings, assess, rate=1.0, rng=lambda: 0.0, costs=None):
    settings = make_settings(**VALID_RUNTIME, online_eval_sample_rate=rate)
    return OnlineEvaluator(settings, assess, rng=rng, cost_recorder=costs)


async def test_sampled_answers_are_judged_in_the_background(env, make_settings):
    assess = _Assess(grounded=False, delay=0.2)
    costs = _Costs()
    online = _online(make_settings, assess, costs=costs)
    e = env(online=online)
    started = asyncio.get_running_loop().time()
    result = await e.ask()
    assert asyncio.get_running_loop().time() - started < 0.2  # the employee does not wait for the judge
    assert assess.calls == []  # not yet: it runs after the response
    await online.drain()
    assert assess.calls == [(result.answer, 1, "system-online-eval")]
    assert metrics.observations("hr_online_groundedness") == [0.0]
    message, attributes = metrics.events("online eval")[-1]
    assert attributes == {
        "request_id": "req-monitor-01",
        "grounded": False,
        "prompt_version": result.prompt_version,
    }
    assert costs.turns[-1]["kind"] == "online_eval"


async def test_only_answered_kb_turns_are_sampled(env, make_settings):
    assess = _Assess()
    online = _online(make_settings, assess)
    e = env(online=online)
    e.input.result = GuardResult.block("prompt_injection", Severity.HIGH, "x")
    await e.ask()  # refused
    e.input.result = GuardResult.allow()
    await e.ask("My manager keeps harassing me, what can I do?")  # held for HR
    e.adapters.route_result = "out_of_scope"
    await e.ask("What is the weather in Paris tomorrow?")
    await online.drain()
    assert assess.calls == []


async def test_the_sample_rate_is_respected(make_settings):
    assess = _Assess()
    draws = iter([0.01, 0.5, 0.04, 0.9])
    online = _online(make_settings, assess, rate=0.05, rng=lambda: next(draws))
    result = SimpleNamespace(
        outcome="answered",
        source_used="private_kb",
        cached=None,
        docs=[{"text": "x"}],
        answer="a",
        prompt_version="",
    )
    chosen = [online.maybe_schedule(result, request_id=f"r{i}") for i in range(4)]
    await online.drain()
    assert chosen == [True, False, True, False] and len(assess.calls) == 2


async def test_a_rate_of_zero_turns_online_eval_off(make_settings):
    online = _online(make_settings, _Assess(), rate=0.0)
    result = SimpleNamespace(outcome="answered", source_used="private_kb", cached=None, docs=[{}], answer="a")
    assert online.maybe_schedule(result, request_id="r") is False


async def test_cache_hits_are_not_judged_again(make_settings):
    online = _online(make_settings, _Assess())
    result = SimpleNamespace(
        outcome="answered", source_used="private_kb", cached="exact", docs=[{}], answer="a"
    )
    assert online.maybe_schedule(result, request_id="r") is False


async def test_a_judge_failure_is_only_counted(env, make_settings):
    online = _online(make_settings, _Assess(error=TimeoutError("judge down")))
    e = env(online=online)
    result = await e.ask()
    await online.drain()
    assert result.outcome == "answered"
    assert metrics.counter_value("hr_online_eval_errors", error="TimeoutError") == 1
    assert metrics.events("online eval") == []


# ---- HR audit rows name the prompt version --------------------------------------------------------------
async def test_audit_rows_record_the_prompt_version():
    from hr_assistant.hitl.repository import Review, ReviewRepository
    from hr_assistant.memory.sql import SqliteDatabase

    db = await SqliteDatabase.open(":memory:")
    try:
        repo = ReviewRepository(db, prompt_version="v1:8b9328470df5")
        await repo.setup()
        review = Review(
            id="a" * 32,
            kind="chat",
            reason="sensitive",
            status="pending",
            thread_id="t1",
            subject="thread:t1",
            owner_id="u1",
            interrupt_id="i1",
            question="q",
            draft="d",
            request_id="r1",
            created_at="2026-12-01T00:00:00+00:00",
            due_at="2026-12-01T04:00:00+00:00",
        )
        await repo.create(review, actor="system")
        await repo.audit(review.id, actor="system", action="notified", detail="email")
        trail = await repo.audit_trail(review.id)
        assert [e.action for e in trail] == ["created", "notified"]
        assert all(e.detail.endswith("prompt=v1:8b9328470df5") for e in trail)
    finally:
        await db.aclose()


# ---- adversarial review fixes ------------------------------------------------------------------
async def test_a_release_after_hr_review_is_not_recorded_as_an_error(make_settings, fake_graph):
    """Review M2: every approved release counted as an error and fired the error-rate alert."""
    from tests.conftest import FakeContainer

    container = FakeContainer(make_settings(**VALID_RUNTIME, online_eval_sample_rate=0))
    try:
        service = await container.chat_service()
        reviews = await container.review_service()
        held = await service.chat(
            "My manager keeps harassing me, what can I do?", user=USER, request_id="req-release-1"
        )
        await reviews.decide(held.review_id, action="approve", actor="hr-1")
    finally:
        await container.shutdown()
    assert metrics.counter_value("hr_chat_turns", kind="review_release", outcome="answered") == 1
    assert metrics.counter_value("hr_chat_errors") == 0


def _make_slow(e):
    real_generate = e.adapters.generate

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)
        return await real_generate(*args, **kwargs)

    e.adapters.generate = slow


async def test_a_turn_stopped_by_its_deadline_counts_as_a_timeout_error(env):
    """Review M3: a slow provider's timeouts were invisible to the error-rate SLO."""
    import anyio

    e = env()
    _make_slow(e)
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.2):
            await e.ask()
    assert metrics.counter_value("hr_chat_turns", outcome="timeout") == 1
    assert metrics.counter_value("hr_chat_errors", error="timeout") == 1
    assert e.costs.turns[-1]["outcome"] == "timeout"


async def test_a_cancelled_caller_is_abandoned_not_an_error(env):
    e = env()
    _make_slow(e)
    task = asyncio.create_task(e.ask())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert metrics.counter_value("hr_chat_turns", outcome="abandoned") == 1
    assert metrics.counter_value("hr_chat_errors") == 0


async def test_a_client_that_leaves_a_stream_is_abandoned_not_an_error(env):
    e = env()
    events = e.service.stream(QUESTION, user=USER, request_id="req-stream-gone")
    await anext(events)
    await events.aclose()  # the route's finally, after a disconnect
    assert metrics.counter_value("hr_chat_turns", kind="stream", outcome="abandoned") == 1
    assert metrics.counter_value("hr_chat_errors") == 0


async def test_the_online_judge_is_independent_of_the_graphs_check(make_settings):
    """Review M4: re-running the in-graph check only repeated a verdict the answer already passed."""
    from hr_assistant.core.container import AppContainer
    from hr_assistant.graph.state import TurnContext

    sent: list[str] = []

    class _Gateway:
        async def chat(self, route, messages, **kwargs):
            sent.append(messages[0]["content"])
            assert route == "judge"
            reply = '{"reasoning": "x", "score": false}'
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    container = AppContainer(make_settings(**VALID_RUNTIME))
    container._gateway = _Gateway()
    ctx = TurnContext(
        question="", request_id="r", user=USER, budget=RequestBudget(max_calls=1, max_tokens=99)
    )
    judge = container.online_judge()
    assessment = await judge("You get 20 days.", [{"text": "20 days of leave."}], ctx)
    assert assessment.grounded is False
    assert load_version(DEFAULT_VERSION).GROUNDEDNESS_SYSTEM not in sent[0]
    assert "20 days of leave." in sent[0] and "You get 20 days." in sent[0]


async def test_the_online_eval_backlog_is_bounded_and_drain_finishes_cancellations(make_settings):
    online = _online(make_settings, _Assess(delay=5))
    result = SimpleNamespace(
        outcome="answered",
        source_used="private_kb",
        cached=None,
        docs=[{"text": "x"}],
        answer="a",
        prompt_version="",
    )
    scheduled = sum(online.maybe_schedule(result, request_id=f"r{i}") for i in range(30))
    assert scheduled == 8  # 2 running at once x 4 allowed per worker
    assert metrics.counter_value("hr_online_eval_dropped") == 22
    tasks = set(online._tasks)
    await online.drain(grace_seconds=0.05)
    assert all(task.done() for task in tasks)


def test_in_process_samples_do_not_grow_without_bound():
    for i in range(metrics.MAX_SAMPLES_KEPT + 50):
        metrics.observe("hr_chat_latency_seconds", i, kind="chat")
    assert len(metrics.observations("hr_chat_latency_seconds")) == metrics.MAX_SAMPLES_KEPT


async def test_a_long_audit_detail_never_cuts_the_prompt_version():
    from hr_assistant.hitl.repository import ReviewRepository
    from hr_assistant.memory.sql import SqliteDatabase

    version = "a" * 40 + ":0123456789ab"
    db = await SqliteDatabase.open(":memory:")
    try:
        repo = ReviewRepository(db, prompt_version=version)
        await repo.setup()
        await repo.audit("r1", actor="system", action="note", detail="d" * 400)
        (entry,) = await repo.audit_trail("r1")
        assert len(entry.detail) == 200 and entry.detail.endswith(f"prompt={version}")
    finally:
        await db.aclose()


async def test_rolling_back_the_setting_restores_the_old_prompts_everywhere(
    make_settings, tmp_path, monkeypatch
):
    """Review minor 7: switch PROMPT_VERSION to a new set and back, through the real app objects."""
    import yaml

    from hr_assistant.core.container import AppContainer
    from hr_assistant.prompts import registry as registry_module

    v1_file = (registry_module.TEMPLATES_DIR / "v1.yaml").read_text(encoding="utf-8")
    (tmp_path / "v1.yaml").write_text(v1_file, encoding="utf-8")
    data = yaml.safe_load(v1_file)
    data["version"] = "v2"
    data["prompts"]["ANSWER_SYSTEM"] = "V2 ANSWER RULES."
    (tmp_path / "v2.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(registry_module, "DEFAULT_REGISTRY", registry_module.PromptRegistry(tmp_path))
    registry_module.load_version.cache_clear()

    def build(version):
        container = AppContainer(make_settings(**VALID_RUNTIME, prompt_version=version))
        container._redis = object()
        return container

    try:
        new, back = build("v2"), build("v1")
        assert new.graph_adapters().p.ANSWER_SYSTEM == "V2 ANSWER RULES."
        assert back.graph_adapters().p.ANSWER_SYSTEM != "V2 ANSWER RULES."
        assert new.answer_cache.prompt_version != back.answer_cache.prompt_version
        assert back.answer_cache.prompt_version == back.prompts.fingerprint
    finally:
        registry_module.load_version.cache_clear()
