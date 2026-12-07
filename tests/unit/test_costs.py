"""Stage 7 cost tracking: prices, the gateway's per-call cost, per-turn totals, and the daily
per-user counters behind the cost dashboard. Also the new settings' validation."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hr_assistant.cache.backend import MemoryBackend
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.gateway.client import LLMGateway
from hr_assistant.gateway.pricing import DEFAULT_PRICES, PriceTable
from hr_assistant.observability import costs
from hr_assistant.observability.costs import CostRecorder, TurnUsage
from tests.conftest import VALID_RUNTIME
from tests.unit.test_gateway import FakeRedis


# ---- prices -----------------------------------------------------------------------------------
def test_prices_cover_every_configured_model(runtime_settings):
    table = PriceTable.build()
    for model in (
        runtime_settings.llm_model_name,
        runtime_settings.guard_model_name,
        runtime_settings.judge_model_name,
    ):
        assert table.price(model) is not None, model


def test_cost_is_computed_per_million_tokens_with_separate_input_and_output_rates():
    table = PriceTable.build()
    assert table.cost("openai/gpt-oss-20b", 1_000_000, 0) == pytest.approx(0.075)
    assert table.cost("openai/gpt-oss-20b", 0, 1_000_000) == pytest.approx(0.30)
    assert table.cost("openai/gpt-oss-120b", 2000, 500) == pytest.approx((2000 * 0.15 + 500 * 0.60) / 1e6)


def test_price_lookup_accepts_a_name_without_the_provider_prefix_and_overrides_win():
    table = PriceTable.build({"openai/gpt-oss-20b": (1.0, 2.0), "custom-model": (0.5, 0.5)})
    assert table.price("gpt-oss-20b") == (1.0, 2.0)
    assert table.price("custom-model") == (0.5, 0.5)
    assert table.price("unknown-model") is None and table.cost("unknown-model", 10, 10) is None
    assert DEFAULT_PRICES["openai/gpt-oss-20b"] == (0.075, 0.30)  # the built-in table is unchanged


# ---- settings ---------------------------------------------------------------------------------
def test_llm_prices_setting_is_parsed_from_json(make_settings):
    settings = make_settings(llm_prices='{"openai/gpt-oss-20b": [0.1, 0.2]}')
    assert settings.llm_prices == {"openai/gpt-oss-20b": (0.1, 0.2)}
    assert make_settings(llm_prices="").llm_prices == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm_prices": "not json"},
        {"llm_prices": '{"m": [1]}'},
        {"llm_prices": '{"m": [-1, 1]}'},
        {"semantic_cache_threshold": 0.92},  # would merge "paid" and "unpaid" leave (0.9155)
        {"semantic_cache_threshold": 1.5},
        {"semantic_cache_collection": "bad name!"},
        {"answer_cache_ttl_seconds": 0},
        {"cost_retention_days": 0},
    ],
)
def test_invalid_cache_and_cost_settings_are_rejected(make_settings, overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_a_per_process_cache_is_refused_in_production(make_settings):
    with pytest.raises(ValidationError, match="CACHE_BACKEND=memory"):
        make_settings(app_env="production", cache_backend="memory")


def test_cache_backend_auto_follows_redis_url(make_settings):
    assert make_settings().resolved_cache_backend == "memory"
    assert make_settings(redis_url="redis://:pw@127.0.0.1:6379/0").resolved_cache_backend == "redis"
    assert (
        make_settings(cache_backend="memory", redis_url="redis://x:6379/0").resolved_cache_backend == "memory"
    )


# ---- the gateway records each call's cost into the open turn ------------------------------------------
class _Client:
    def __init__(self, response):
        self.response = response
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        return self.response

    async def close(self):
        return None


async def _call(settings, response, request_id="req-cost-1", route="assistant"):
    gateway = LLMGateway(settings, redis=FakeRedis(), client_factory=lambda **_: _Client(response))
    return await gateway.chat(
        route,
        [{"role": "user", "content": "hi"}],
        request_id=request_id,
        user_id="u1",
        budget=RequestBudget(max_calls=5, max_tokens=10_000),
        max_tokens=100,
    )


async def test_gateway_adds_the_served_models_cost_to_the_turn(runtime_settings):
    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=200, total_tokens=1200)
    response = SimpleNamespace(usage=usage, model="openai/gpt-oss-120b")  # a fallback model served it
    with costs.metering() as turn:
        await _call(runtime_settings, response)
        await _call(runtime_settings, response, route="guard")
    expected = (1000 * 0.15 + 200 * 0.60) / 1e6
    assert turn.llm_calls == 2 and turn.prompt_tokens == 2000 and turn.completion_tokens == 400
    assert turn.cost_usd == pytest.approx(2 * expected)
    assert turn.by_route == {"assistant": pytest.approx(expected), "guard": pytest.approx(expected)}
    assert costs.current_turn() is None


async def test_unpriced_models_are_counted_and_unsplit_usage_is_priced_as_output(
    make_settings, runtime_settings
):
    settings = make_settings(**VALID_RUNTIME, llm_model_name="mystery-model")
    with costs.metering() as turn:
        await _call(settings, SimpleNamespace(usage=SimpleNamespace(total_tokens=50)))
    assert (turn.llm_calls, turn.completion_tokens, turn.unpriced_calls, turn.cost_usd) == (1, 50, 1, 0.0)
    with costs.metering() as priced:  # review nit: never undercount (output costs more than input)
        await _call(runtime_settings, SimpleNamespace(usage=SimpleNamespace(total_tokens=1_000_000)))
    assert priced.cost_usd == pytest.approx(0.30)


async def test_calls_outside_a_metered_turn_are_ignored(runtime_settings):
    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2))
    await _call(runtime_settings, response, request_id="nobody-listening")
    assert costs.current_turn() is None


async def test_concurrent_turns_with_the_same_request_id_are_metered_apart(runtime_settings):
    """Review finding 3: a client-supplied X-Request-ID must not merge two users' costs."""
    import asyncio

    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=0, total_tokens=10))
    first_started = asyncio.Event()
    second_done = asyncio.Event()

    async def first():
        with costs.metering() as turn:
            first_started.set()
            await second_done.wait()  # the second turn starts and ends while this one is open
            await _call(runtime_settings, response, request_id="same-id")
        return turn

    async def second():
        await first_started.wait()
        with costs.metering() as turn:
            await _call(runtime_settings, response, request_id="same-id")
            await _call(runtime_settings, response, request_id="same-id")
        second_done.set()
        return turn

    a, b = await asyncio.gather(first(), second())
    assert (a.llm_calls, b.llm_calls) == (1, 2)


# ---- per-user, per-day counters ------------------------------------------------------------------
def _usage(cost: float, calls: int = 3) -> TurnUsage:
    usage = TurnUsage()
    for _ in range(calls):
        usage.add("assistant", 100, 20, cost / calls)
    return usage


async def test_recorder_aggregates_per_day_and_per_user(runtime_settings, monkeypatch):
    backend = MemoryBackend()
    recorder = CostRecorder(backend, runtime_settings)
    monkeypatch.setattr(costs, "utc_today", lambda: date(2026, 12, 1))
    await recorder.record_turn(user_id="alice", request_id="r1", usage=_usage(0.003), kind="chat", cache=None)
    await recorder.record_turn(
        user_id="alice", request_id="r2", usage=TurnUsage(), kind="chat", cache="exact"
    )
    await recorder.record_turn(user_id="bob", request_id="r3", usage=_usage(0.001), kind="chat", cache=None)
    monkeypatch.setattr(costs, "utc_today", lambda: date(2026, 12, 2))
    await recorder.record_turn(user_id="bob", request_id="r4", usage=_usage(0.002), kind="chat", cache=None)

    report = await recorder.summary(3)
    assert [d["day"] for d in report] == ["2026-12-02", "2026-12-01", "2026-11-30"]
    today, yesterday, empty = report
    assert (today["requests"], today["cost_usd"], today["users"]) == (1, pytest.approx(0.002), 1)
    assert yesterday["requests"] == 3 and yesterday["cache_hits"] == 1 and yesterday["llm_calls"] == 6
    assert yesterday["cost_usd"] == pytest.approx(0.004) and yesterday["prompt_tokens"] == 600
    top = yesterday["top_users"]
    assert [u["requests"] for u in top] == [2, 1] and top[0]["cost_usd"] == pytest.approx(0.003)
    assert top[0]["user"] == recorder.user_hash("alice") and "alice" not in str(report)
    assert empty["requests"] == 0 and empty["top_users"] == []


async def test_counters_are_kept_for_the_retention_period(make_settings):
    settings = make_settings(**VALID_RUNTIME, cost_retention_days=2)
    now = [0.0]
    backend = MemoryBackend(clock=lambda: now[0])
    recorder = CostRecorder(backend, settings)
    await recorder.record_turn(user_id="a", request_id="r", usage=_usage(0.01), kind="chat", cache=None)
    now[0] = 2 * 86_400 + 1
    assert (await recorder.summary(1))[0]["requests"] == 0


async def test_recording_failures_never_raise(runtime_settings):
    class Broken(MemoryBackend):
        async def hincrbyfloat(self, *args, **kwargs):
            raise ConnectionError("redis down")

    recorder = CostRecorder(Broken(), runtime_settings)
    await recorder.record_turn(user_id="a", request_id="r", usage=_usage(0.01), kind="chat", cache=None)


async def test_cost_tracking_can_be_turned_off(make_settings):
    backend = MemoryBackend()
    recorder = CostRecorder(backend, make_settings(**VALID_RUNTIME, cost_tracking_enabled=False))
    await recorder.record_turn(user_id="a", request_id="r", usage=_usage(0.01), kind="chat", cache=None)
    assert (await recorder.summary(1))[0]["requests"] == 0


def test_users_without_a_hash_key_are_not_attributed(make_settings):
    recorder = CostRecorder(MemoryBackend(), make_settings())
    assert recorder.user_hash("alice") == "unattributed"


async def test_the_online_eval_is_counted_in_the_totals_but_not_as_a_user(make_settings):
    """The app's own judge calls inflated the dashboard's user count (found in Stage 9)."""
    from hr_assistant.cache.backend import MemoryBackend
    from hr_assistant.observability.costs import CostRecorder, TurnUsage

    recorder = CostRecorder(MemoryBackend(), make_settings(gateway_user_hash_key="k"))
    usage = TurnUsage(llm_calls=1, cost_usd=0.5)
    await recorder.record_turn(
        user_id="system-online-eval", request_id="r", usage=usage, kind="online_eval", cache=None
    )
    today = (await recorder.summary(1))[0]
    assert (today["users"], today["requests"], today["online_evals"]) == (0, 0, 1)
    assert today["cost_usd"] == 0.5 and today["top_users"] == []
