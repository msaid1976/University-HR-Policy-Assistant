"""Direct, cached provider clients with routing, fallback, accounting and circuit breaking."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from typing import Any

import anyio
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from hr_assistant.core.exceptions import DependencyUnavailableError
from hr_assistant.core.settings import Settings
from hr_assistant.gateway.budget import CircuitBreaker, DailyUserQuota, RequestBudget
from hr_assistant.gateway.pricing import PriceTable
from hr_assistant.gateway.providers import Provider, get_provider
from hr_assistant.gateway.routes import GatewayRoute, RouteName, Target, routes_from_settings
from hr_assistant.observability import metrics
from hr_assistant.observability.costs import record_llm_call
from hr_assistant.observability.logger import get_logger
from hr_assistant.observability.rius_setup import RiusTracing

ClientFactory = Callable[..., AsyncOpenAI]
logger = get_logger(__name__)
REFUND_TIMEOUT_SECONDS = 5.0


def _warn_if_stuck_on_primary(settings: Settings, routes: dict[RouteName, GatewayRoute]) -> None:
    """A backup-only profile still sends guard and judge calls to their own providers."""
    if any(t.provider == settings.llm_primary_provider for t in routes[RouteName.ASSISTANT].targets):
        return
    stuck = [
        name.value
        for name in (RouteName.GUARD, RouteName.JUDGE)
        if routes[name].targets[0].provider == settings.llm_primary_provider
    ]
    if stuck:
        logger.warning(
            "GATEWAY_PROFILE=%s: %s still use the main provider and fail if it is down",
            settings.gateway_profile,
            " and ".join(stuck),
        )


class LLMGateway:
    """One lazy OpenAI client per provider; ``chat`` owns routing and call accounting."""

    def __init__(
        self,
        settings: Settings,
        *,
        redis: Any,
        client_factory: ClientFactory = AsyncOpenAI,
        choose: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not settings.secret("gateway_user_hash_key"):
            raise ValueError("GATEWAY_USER_HASH_KEY is required for the daily user quota.")
        self.settings = settings
        self._routes = routes_from_settings(settings)
        self._redis = redis
        self._client_factory = client_factory
        self._choose = choose
        self._providers: dict[str, Provider] = {
            target.provider: get_provider(settings, target.provider)
            for route in self._routes.values()
            for target in route.targets
        }
        self._clock = clock
        self._cooling: dict[str, float] = {}  # provider -> when it may be tried first again
        self._clients: dict[tuple[str, int, float], AsyncOpenAI] = {}
        self._client_lock = asyncio.Lock()
        backup = settings.llm_backup_provider
        if backup and backup != settings.llm_primary_provider and backup not in self._providers:
            logger.info("backup provider %s is not in use (not set up, or left out by the profile)", backup)
        _warn_if_stuck_on_primary(settings, self._routes)
        self.breaker = CircuitBreaker(
            settings.gateway_circuit_failure_threshold,
            settings.gateway_circuit_reset_seconds,
        )
        self.prices = PriceTable.build(settings.llm_prices)

    def request_budget(self) -> RequestBudget:
        return RequestBudget(
            max_calls=self.settings.gateway_max_llm_calls_per_request,
            max_tokens=self.settings.gateway_max_tokens_per_request,
        )

    async def client(self, provider: str, max_retries: int, wait_seconds: float | None = None) -> AsyncOpenAI:
        """The cached client for a provider, created once under a lock."""
        wait_seconds = wait_seconds or self.settings.llm_timeout_seconds
        key = (provider, max_retries, wait_seconds)
        if key in self._clients:
            return self._clients[key]
        async with self._client_lock:
            if key not in self._clients:
                selected = self._providers[provider]
                self._clients[key] = self._client_factory(
                    api_key=selected.api_key,
                    base_url=selected.base_url,
                    timeout=wait_seconds,
                    max_retries=max_retries,
                )
            return self._clients[key]

    def _order(self, route: GatewayRoute) -> list[Target]:
        """The targets to try: one picked by weight, then the others if the route falls back."""
        total = sum(target.weight for target in route.targets)
        point = self._choose() * total
        first = route.targets[0]
        for target in route.targets:
            point -= target.weight
            if point < 0:
                first = target
                break
        if not route.fallback:
            return [first]
        ordered = [first, *(t for t in route.targets if t is not first)]
        # A provider that has just failed goes last, so an outage is not paid for on every call.
        now = self._clock()
        return sorted(ordered, key=lambda t: self._cooling.get(t.provider, 0) > now)

    async def _complete(
        self,
        route: GatewayRoute,
        targets: list[Target],
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        model_override: str | None,
        kwargs: dict[str, Any],
        failures: list[BaseException],
    ) -> Any:
        for index, target in enumerate(targets):
            last = index == len(targets) - 1
            provider = self._providers[target.provider]
            model = (provider.model(model_override) or target.model) if model_override else target.model
            sent = {k: v for k, v in kwargs.items() if k not in provider.unsupported}
            # With another provider to go to, don't wait on this one: no retries, short timeout.
            if last:
                client = await self.client(target.provider, self.settings.llm_max_retries)
            else:
                timeout = min(self.settings.llm_fallback_timeout_seconds, self.settings.llm_timeout_seconds)
                client = await self.client(target.provider, 0, timeout)
            try:
                # Rius gets route, model and token counts only (no messages, no user id).
                with RiusTracing.llm_call(
                    route=route.name.value, model=model, provider=target.provider
                ) as span:
                    response = await client.chat.completions.create(
                        model=model, messages=messages, max_tokens=max_tokens, **sent
                    )
                    span.record_usage(response)
                self._cooling.pop(target.provider, None)
                return response
            except Exception as exc:
                failures.append(exc)
                if self._can_fall_back(exc):
                    self._cooling[target.provider] = (
                        self._clock() + self.settings.gateway_circuit_reset_seconds
                    )
                if last or not self._can_fall_back(exc):
                    raise
                self._record_failure(route.name.value, self._failure_kind(exc))
                logger.warning(
                    "%s failed on %s (%s): trying %s",
                    route.name.value,
                    target.provider,
                    self._failure_kind(exc),
                    targets[index + 1].provider,
                )
        raise RuntimeError(f"route {route.name.value} has no provider")  # pragma: no cover

    async def chat(
        self,
        route: RouteName | str,
        messages: list[dict[str, Any]],
        *,
        request_id: str,
        user_id: str,
        budget: RequestBudget,
        max_tokens: int,
        model_override: str | None = None,
        provider: str | None = None,  # one provider only (live checks)
        **kwargs: Any,
    ) -> Any:
        """Make one accounted call and reconcile usage from the provider response."""
        if max_tokens < 0:
            raise ValueError("max_tokens cannot be negative")
        route_name = RouteName(route).value  # an unknown route fails here, before anything else
        selected = self.route(route)
        only = [t for t in selected.targets if t.provider == provider] if provider else []
        if provider and not only:
            raise ValueError(f"route {route_name!r} does not use provider {provider!r}")
        try:
            await self.breaker.allow()
        except DependencyUnavailableError:
            self._record_failure(route_name, "breaker_open")
            raise
        estimated_tokens = len(json.dumps(messages, separators=(",", ":"))) // 4 + max_tokens
        quota = DailyUserQuota(
            self._redis,
            self.settings.gateway_daily_user_token_quota,
            self.settings.secret("gateway_user_hash_key"),
        )
        reservation = await quota.reserve(user_id, estimated_tokens)
        try:
            budget.reserve(calls=1, tokens=estimated_tokens)
        except BaseException:
            await quota.reconcile(reservation, 0)
            raise
        model = model_override or selected.model
        failures: list[BaseException] = []
        try:
            response = await self._complete(
                selected,
                only or self._order(selected),
                messages,
                max_tokens=max_tokens,
                model_override=model_override,
                kwargs=kwargs,
                failures=failures,
            )
        except BaseException as exc:
            # Shielded: the chat deadline cancels the call, and the tokens must still be refunded.
            with anyio.CancelScope(shield=True), anyio.move_on_after(REFUND_TIMEOUT_SECONDS):
                await quota.reconcile(reservation, 0)
            if any(self._is_transient_failure(e) for e in (*failures, exc)):
                await self.breaker.record_failure()
            kind = self._failure_kind(exc)
            if kind:
                self._record_failure(selected.name.value, kind)
            raise
        usage = getattr(response, "usage", None)
        actual_tokens = int(getattr(usage, "total_tokens", max_tokens))
        budget.reconcile_tokens(estimated_tokens, actual_tokens)
        await quota.reconcile(reservation, actual_tokens)
        await self.breaker.record_success()
        self._record_cost(response, usage, actual_tokens, selected.name.value, model)
        return response

    def _record_cost(self, response: Any, usage: Any, total: int, route: str, model: str) -> None:
        """Stage 7: the call's cost from the provider's token usage (and the model that served it)."""
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        if not prompt and not completion:
            completion = total  # usage without a split: priced at the (higher) output rate
        served = getattr(response, "model", None)
        served = served if isinstance(served, str) and served else model
        record_llm_call(
            route=route,
            model=served,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cost=self.prices.cost(served, prompt, completion),
        )

    async def aclose(self) -> None:
        """Close every cached HTTP pool during application shutdown."""
        await asyncio.gather(*(client.close() for client in self._clients.values()))
        self._clients.clear()

    def route(self, route: RouteName | str) -> GatewayRoute:
        return self._routes[RouteName(route)]

    @staticmethod
    def _failure_kind(exc: BaseException) -> str:
        """The failure's class for monitoring ("" for a cancellation, which is not a failure)."""
        if isinstance(exc, APIStatusError):
            if exc.status_code == 429:
                return "rate_limited"
            return "server_error" if exc.status_code >= 500 else "client_error"
        if isinstance(exc, (APITimeoutError, TimeoutError)):
            return "timeout"
        if isinstance(exc, APIConnectionError):
            return "connection"
        return "" if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception) else "other"

    @staticmethod
    def _record_failure(route: str, kind: str) -> None:
        """Stage 8: counted and sent as an event for the gateway-failure alert (no payload)."""
        metrics.count("hr_gateway_failures", route=route, kind=kind)
        metrics.event("gateway call failed", level="warn", route=route, kind=kind)

    @staticmethod
    def _can_fall_back(exc: BaseException) -> bool:
        """Another provider may succeed, except for a request that is itself wrong."""
        if isinstance(exc, APIStatusError):
            return exc.status_code not in (400, 422)
        return isinstance(exc, (APIConnectionError, APITimeoutError, TimeoutError))

    @staticmethod
    def _is_transient_failure(exc: BaseException) -> bool:
        if isinstance(exc, (APIConnectionError, APITimeoutError, TimeoutError)):
            return True
        return isinstance(exc, APIStatusError) and (exc.status_code == 429 or exc.status_code >= 500)
