"""Gateway routing, fallback, accounting, budgets and the circuit breaker."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from hr_assistant.core.exceptions import BudgetExceededError, DependencyUnavailableError
from hr_assistant.gateway.budget import CircuitBreaker, DailyUserQuota, RequestBudget
from hr_assistant.gateway.client import LLMGateway
from hr_assistant.gateway.routes import RouteName, routes_from_settings
from tests.conftest import VALID_RUNTIME


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.expiries: list[tuple[str, int]] = []

    async def incrby(self, name: str, amount: int) -> int:
        self.values[name] = self.values.get(name, 0) + amount
        return self.values[name]

    def pipeline(self, transaction=True):
        return FakePipeline(self)


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.key = None
        self.amount = None

    def incrby(self, key, amount):
        self.key, self.amount = key, amount
        return self

    def expire(self, key, seconds, nx=False):
        self.redis.expiries.append((key, seconds, nx))
        return self

    async def execute(self):
        return [await self.redis.incrby(self.key, self.amount), True]


class FakeCompletionClient:
    def __init__(self, *, fail=False, tokens=3):
        self.fail = fail
        self.tokens = tokens
        self.calls = 0
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise TimeoutError("provider timeout")
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=self.tokens))

    async def close(self):
        return None


def test_every_route_is_available_and_judge_is_independent(runtime_settings):
    routes = routes_from_settings(runtime_settings)
    assert set(routes) == set(RouteName)
    assert routes[RouteName.JUDGE].model != routes[RouteName.ASSISTANT].model


@pytest.mark.asyncio
async def test_a_provider_client_is_created_once(runtime_settings):
    gateway = LLMGateway(runtime_settings, redis=FakeRedis())
    budget = RequestBudget(max_calls=1, max_tokens=10)
    budget.reserve(tokens=10)
    with pytest.raises(BudgetExceededError):
        budget.reserve(tokens=1)
    assert await gateway.client("groq", 0) is await gateway.client("groq", 0)


@pytest.mark.asyncio
async def test_chat_accounts_actual_usage_and_opens_breaker(make_settings):
    settings = make_settings(
        groq_api_key="key",
        gateway_user_hash_key="hash-key",
        gateway_circuit_failure_threshold=2,
        gateway_daily_user_token_quota=20,
    )
    redis = FakeRedis()
    failing = FakeCompletionClient(fail=True)
    gateway = LLMGateway(settings, redis=redis, client_factory=lambda **_: failing)
    budget = RequestBudget(5, 20)
    for _ in range(2):
        with pytest.raises(TimeoutError):
            await gateway.chat("assistant", [], request_id="r", user_id="u", budget=budget, max_tokens=8)
    with pytest.raises(DependencyUnavailableError):
        await gateway.chat("assistant", [], request_id="r", user_id="u", budget=budget, max_tokens=1)
    healthy = FakeCompletionClient(tokens=3)
    gateway = LLMGateway(settings, redis=redis, client_factory=lambda **_: healthy)
    budget = RequestBudget(2, 20)
    await gateway.chat("assistant", [], request_id="r", user_id="u", budget=budget, max_tokens=8)
    assert next(iter(redis.values.values())) == 3


@pytest.mark.asyncio
async def test_actual_usage_over_estimate_is_returned_charged_and_blocks_next_call(make_settings):
    settings = make_settings(
        groq_api_key="key",
        gateway_user_hash_key="hash-key",
        gateway_daily_user_token_quota=5_000,
    )
    redis = FakeRedis()
    gateway = LLMGateway(settings, redis=redis, client_factory=lambda **_: FakeCompletionClient(tokens=3_500))
    budget = RequestBudget(2, 2_000)
    response = await gateway.chat("assistant", [], request_id="r", user_id="u", budget=budget, max_tokens=500)
    assert response.usage.total_tokens == 3_500
    assert next(iter(redis.values.values())) == 3_500
    with pytest.raises(BudgetExceededError):
        await gateway.chat("assistant", [], request_id="r", user_id="u", budget=budget, max_tokens=1)


def test_request_budget_stops_call_and_token_overruns():
    budget = RequestBudget(max_calls=1, max_tokens=10)
    budget.reserve(tokens=9)
    with pytest.raises(BudgetExceededError):
        budget.reserve(tokens=1)
    other = RequestBudget(max_calls=2, max_tokens=10)
    other.reserve(calls=2)
    with pytest.raises(BudgetExceededError):
        other.reserve()


@pytest.mark.asyncio
async def test_daily_quota_hashes_user_and_refuses_overage():
    redis = FakeRedis()
    quota = DailyUserQuota(redis, 10, "hmac-key", now=lambda: 86_400.0)
    await quota.reserve("employee-123", 8)
    with pytest.raises(BudgetExceededError):
        await quota.reserve("employee-123", 3)
    assert len(redis.expiries) == 2
    assert "employee-123" not in next(iter(redis.values))


@pytest.mark.asyncio
async def test_daily_quota_uses_a_new_key_on_day_rollover():
    redis = FakeRedis()
    clock = [0.0]
    quota = DailyUserQuota(redis, 10, "hmac-key", now=lambda: clock[0])
    await quota.reserve("employee-123", 5)
    clock[0] = 86_400.0
    await quota.reserve("employee-123", 5)
    assert len(redis.values) == 2


@pytest.mark.asyncio
async def test_circuit_breaker_returns_friendly_503_and_recovers():
    clock = [100.0]
    breaker = CircuitBreaker(2, 30, clock=lambda: clock[0])
    await breaker.record_failure()
    await breaker.allow()
    await breaker.record_failure()
    with pytest.raises(DependencyUnavailableError) as error:
        await breaker.allow()
    assert error.value.status_code == 503
    clock[0] += 30
    await breaker.allow()


class Provider:
    """A fake provider client: records what it was sent and fails on request."""

    def __init__(self, error=None):
        self.error = error
        self.sent: list[dict] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.sent.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=3), model=kwargs["model"])

    async def close(self):
        return None


def status_error(code: int) -> APIStatusError:
    response = httpx.Response(code, request=httpx.Request("POST", "https://provider.test"))
    return APIStatusError("status", response=response, body=None)


def gateway_with(settings, groq, cloudflare, **options):
    def factory(**kwargs):
        client = cloudflare if "cloudflare" in kwargs["base_url"] else groq
        client.options = kwargs
        return client

    return LLMGateway(settings, redis=FakeRedis(), client_factory=factory, **options)


async def ask(gateway, route="assistant", **kwargs):
    return await gateway.chat(
        route, [], request_id="r", user_id="u", budget=RequestBudget(5, 10_000), max_tokens=8, **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 429, 503])
async def test_a_failed_call_falls_back_to_the_backup(runtime_settings, code):
    groq, cloudflare = Provider(status_error(code)), Provider()
    gateway = gateway_with(runtime_settings, groq, cloudflare)
    response = await ask(gateway, reasoning_effort="low")
    assert response.model == "@cf/openai/gpt-oss-20b"
    assert groq.sent[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in cloudflare.sent[0]  # not sent where undocumented
    assert groq.options["max_retries"] == 0  # no waiting while there is somewhere else to go
    assert cloudflare.options["max_retries"] == runtime_settings.llm_max_retries


@pytest.mark.asyncio
async def test_a_bad_request_is_not_sent_to_the_backup(runtime_settings):
    groq, cloudflare = Provider(status_error(400)), Provider()
    with pytest.raises(APIStatusError):
        await ask(gateway_with(runtime_settings, groq, cloudflare))
    assert cloudflare.sent == []


@pytest.mark.asyncio
async def test_the_guard_never_uses_the_backup(runtime_settings):
    groq, cloudflare = Provider(status_error(503)), Provider()
    with pytest.raises(APIStatusError):
        await ask(gateway_with(runtime_settings, groq, cloudflare), route="guard")
    assert cloudflare.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("point", "first"), [(0.0, "groq"), (0.89, "groq"), (0.91, "cloudflare")])
async def test_balanced_profile_splits_first_attempts(make_settings, point, first):
    settings = make_settings(**VALID_RUNTIME, gateway_profile="balanced")
    groq, cloudflare = Provider(), Provider()
    await ask(gateway_with(settings, groq, cloudflare, choose=lambda: point))
    assert (len(groq.sent), len(cloudflare.sent)) == ((1, 0) if first == "groq" else (0, 1))


@pytest.mark.asyncio
async def test_without_backup_credentials_only_the_main_provider_is_used(make_settings):
    settings = make_settings(**{**VALID_RUNTIME, "cloudflare_api_token": None})
    route = routes_from_settings(settings)[RouteName.ASSISTANT]
    assert [t.provider for t in route.targets] == ["groq"] and not route.fallback


@pytest.mark.asyncio
async def test_calls_carry_no_user_identifier(runtime_settings):
    groq = Provider()
    await ask(gateway_with(runtime_settings, groq, Provider()))
    assert set(groq.sent[0]) == {"model", "messages", "max_tokens"}
    assert groq.options["api_key"] == "groq-test-key"
    assert groq.options["base_url"] == "https://api.groq.com/openai/v1"


def test_a_route_needs_its_provider(make_settings):
    settings = make_settings(**{**VALID_RUNTIME, "groq_api_key": None})
    assert "GROQ_API_KEY" in settings.missing_runtime_settings()
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        routes_from_settings(settings)
    guard_on_cloudflare = make_settings(**VALID_RUNTIME, llm_guard_provider="cloudflare")
    with pytest.raises(ValueError, match="does not host"):
        routes_from_settings(guard_on_cloudflare)


@pytest.mark.asyncio
async def test_the_backup_can_be_switched_to_mesh(make_settings):
    settings = make_settings(**VALID_RUNTIME, llm_backup_provider="mesh", mesh_api_key="mesh-test-key")
    route = routes_from_settings(settings)[RouteName.ASSISTANT]
    assert [(t.provider, t.model) for t in route.targets] == [
        ("groq", "openai/gpt-oss-20b"),
        ("mesh", "openai/gpt-oss-20b"),
    ]
    built = []

    def factory(**kwargs):
        built.append(kwargs)
        return Provider(status_error(429) if "groq" in kwargs["base_url"] else None)

    await ask(LLMGateway(settings, redis=FakeRedis(), client_factory=factory))
    assert built[-1]["base_url"] == "https://api.meshapi.ai/v1"
    assert built[-1]["api_key"] == "mesh-test-key"


def test_mesh_can_serve_the_guard(make_settings):
    settings = make_settings(**VALID_RUNTIME, llm_guard_provider="mesh", mesh_api_key="mesh-test-key")
    [target] = routes_from_settings(settings)[RouteName.GUARD].targets
    assert (target.provider, target.model) == ("mesh", "openai/gpt-oss-safeguard-20b")


def test_a_mesh_backup_without_a_key_is_not_used(make_settings):
    settings = make_settings(**VALID_RUNTIME, llm_backup_provider="mesh")
    route = routes_from_settings(settings)[RouteName.ASSISTANT]
    assert [t.provider for t in route.targets] == ["groq"]


def test_only_transient_status_errors_count_toward_circuit(runtime_settings):
    gateway = LLMGateway(runtime_settings, redis=FakeRedis())

    def status_error(code: int) -> APIStatusError:
        response = httpx.Response(code, request=httpx.Request("POST", "https://gateway.test"))
        return APIStatusError("status", response=response, body=None)

    assert not gateway._is_transient_failure(status_error(400))
    assert gateway._is_transient_failure(status_error(429))
    assert gateway._is_transient_failure(status_error(503))
