"""A hanging or failing provider must not stall chats, cost users tokens or go unreported."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import anyio
import httpx
import pytest
from openai import APIStatusError

from hr_assistant.core.container import AppContainer
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.gateway.client import LLMGateway
from tests.conftest import VALID_RUNTIME
from tests.unit.test_gateway import FakeRedis


def _status(code: int) -> APIStatusError:
    response = httpx.Response(code, request=httpx.Request("POST", "https://provider.test"))
    return APIStatusError("status", response=response, body=None)


class _Client:
    def __init__(self, name, calls, behaviour, options):
        self.name, self.calls, self.behaviour, self.options = name, calls, behaviour, options
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.calls.append((self.name, self.options))
        outcome = self.behaviour.get(self.name)
        if outcome == "hang":
            await asyncio.sleep(60)
        if outcome:
            raise outcome
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=3), model=kwargs["model"])

    async def close(self):
        return None


def _gateway(settings, behaviour, calls, redis=None, **options):
    def factory(**kwargs):
        name = "cloudflare" if "cloudflare" in kwargs["base_url"] else "groq"
        return _Client(name, calls, behaviour, kwargs)

    return LLMGateway(settings, redis=redis or FakeRedis(), client_factory=factory, **options)


async def _ask(gateway, **kwargs):
    return await gateway.chat(
        "assistant",
        [],
        request_id="r",
        user_id="u",
        budget=RequestBudget(20, 100_000),
        max_tokens=8,
        **kwargs,
    )


async def test_the_first_attempt_waits_less_than_the_last(runtime_settings):
    calls: list = []
    await _ask(_gateway(runtime_settings, {"groq": _status(503)}, calls))
    (_, first), (_, last) = calls
    assert (first["timeout"], first["max_retries"]) == (15.0, 0)
    assert (last["timeout"], last["max_retries"]) == (30.0, 1)
    # Worst case of one call stays well inside the turn deadline.
    assert first["timeout"] + last["timeout"] * 2 < runtime_settings.chat_timeout_seconds


async def test_a_failed_provider_is_tried_last_until_it_has_cooled(runtime_settings):
    calls: list = []
    now = [0.0]
    behaviour = {"groq": _status(503)}
    gateway = _gateway(runtime_settings, behaviour, calls, clock=lambda: now[0])
    await _ask(gateway)
    await _ask(gateway)
    assert [name for name, _ in calls] == ["groq", "cloudflare", "cloudflare"]

    now[0] = runtime_settings.gateway_circuit_reset_seconds + 1
    behaviour.clear()
    await _ask(gateway)
    assert calls[-1][0] == "groq"


async def test_a_cancelled_call_is_still_refunded(runtime_settings):
    class SlowRedis(FakeRedis):
        async def incrby(self, name, amount):
            await asyncio.sleep(0)  # a real client yields, so an unshielded refund is lost
            return await super().incrby(name, amount)

    redis = SlowRedis()
    gateway = _gateway(runtime_settings, {"groq": "hang"}, [], redis=redis)
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.05):
            await _ask(gateway)
    assert set(redis.values.values()) == {0}


async def test_naming_an_unused_provider_reserves_nothing(runtime_settings):
    redis = FakeRedis()
    gateway = _gateway(runtime_settings, {}, [], redis=redis)
    with pytest.raises(ValueError, match="does not use"):
        await _ask(gateway, provider="mesh")
    assert redis.values == {}


async def test_the_breaker_counts_an_outage_hidden_by_a_bad_backup_key(make_settings):
    settings = make_settings(**VALID_RUNTIME, gateway_circuit_failure_threshold=1)
    gateway = _gateway(settings, {"groq": _status(503), "cloudflare": _status(401)}, [])
    with pytest.raises(APIStatusError):
        await _ask(gateway)
    with pytest.raises(Exception, match="circuit|unavailable|open"):
        await gateway.breaker.allow()


def _fake_get(monkeypatch, statuses):
    async def get(self, url, headers=None):
        name = next(n for n in ("cloudflare", "meshapi", "groq") if n in url)
        return httpx.Response(statuses.get(name, 200), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)


@pytest.mark.parametrize(
    ("statuses", "overrides", "ready"),
    [
        ({}, {}, True),
        ({"cloudflare": 401}, {}, True),  # a broken backup does not take the app down
        ({"groq": 401}, {}, False),  # the guard has no other provider
        ({"groq": 503}, {"llm_guard_provider": "mesh", "llm_judge_provider": "mesh"}, True),
        ({"groq": 503}, {"gateway_profile": "backup"}, False),  # guard still on groq
    ],
)
async def test_readiness_follows_the_routes(make_settings, monkeypatch, statuses, overrides, ready):
    settings = make_settings(**VALID_RUNTIME, mesh_api_key="mesh-test-key", **overrides)
    _fake_get(monkeypatch, statuses)
    check = AppContainer(settings)._check_gateway()
    if ready:
        await check
    else:
        with pytest.raises(RuntimeError) as error:
            await check
        assert "groq" in str(error.value) and "test-key" not in str(error.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"gateway_profile": "balanced", "cloudflare_api_token": None},
        {"llm_guard_provider": "cloudflare"},
    ],
)
async def test_an_unworkable_provider_setup_stops_startup(make_settings, overrides):
    settings = make_settings(**{**VALID_RUNTIME, **overrides}, assistant_warmup=False)
    with pytest.raises(ValueError, match="provider"):
        await AppContainer(settings).startup()
