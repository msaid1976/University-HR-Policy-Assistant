"""Cost per request, per user and per day (Stage 7).

How a request's cost is collected:
1. ``ChatService`` opens a :class:`TurnUsage` for the turn (:func:`metering`, a ContextVar).
2. Every gateway call made within the turn adds its route, model, tokens and cost
   (:func:`record_llm_call`): graph model calls and guard calls alike. The cost comes from the
   provider's token usage in the provider's response and the price table (``gateway/pricing.py``).
3. At the end of the turn, :class:`CostRecorder` writes one ``chat turn cost`` event to Logfire
   (attributes only: no question or answer text) and adds the turn to the daily counters in
   Redis, which the admin cost dashboard reads (``GET /api/admin/costs``).

Users appear only as a keyed hash (``GATEWAY_USER_HASH_KEY``), the same pseudonym the gateway
keeps the daily quota under. Recording never fails a request: errors are logged and dropped.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from hr_assistant.cache.backend import CacheBackend
from hr_assistant.core.settings import Settings
from hr_assistant.gateway.budget import user_id_hash
from hr_assistant.observability.logger import get_logger
from hr_assistant.retrieval.vector_store import utc_today

logger = get_logger(__name__)

DAY_KEY = "hr:cost:day:"
USER_COST_KEY = "hr:cost:user_usd:"
USER_REQUESTS_KEY = "hr:cost:user_requests:"
USER_HASH_CHARS = 16
TOP_USERS = 10


@dataclass
class TurnUsage:
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = 0
    by_route: dict[str, float] = field(default_factory=dict)

    def add(self, route: str, prompt_tokens: int, completion_tokens: int, cost: float | None) -> None:
        self.llm_calls += 1
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        if cost is None:
            self.unpriced_calls += 1
            return
        self.cost_usd += cost
        self.by_route[route] = self.by_route.get(route, 0.0) + cost


# The turn being metered in this task. A ContextVar, not a dict keyed by request id: the
# request id can come from the client (``X-Request-ID``), so two turns could share one.
# LangGraph and asyncio copy the context into the tasks they start, so every gateway call made
# for this turn (graph nodes and guards alike) adds to the same TurnUsage.
_current: ContextVar[TurnUsage | None] = ContextVar("hr_turn_usage", default=None)
_warned_models: set[str] = set()


@contextmanager
def metering() -> Iterator[TurnUsage]:
    usage = TurnUsage()
    token = _current.set(usage)
    try:
        yield usage
    finally:
        try:
            _current.reset(token)
        except ValueError:  # closed from another context (an abandoned stream): just detach
            _current.set(None)


def current_turn() -> TurnUsage | None:
    return _current.get()


def _exporting() -> bool:
    from hr_assistant.observability.logfire_setup import ObservabilityManager

    return ObservabilityManager._configured


def record_llm_call(
    *, route: str, model: str, prompt_tokens: int, completion_tokens: int, cost: float | None
) -> None:
    """Called by the gateway after every successful model call."""
    usage = _current.get()
    if usage is not None:
        usage.add(route, prompt_tokens, completion_tokens, cost)
    if cost is None and model not in _warned_models:
        _warned_models.add(model)
        logger.warning("no price configured for model %s; its cost is counted as 0", model)
    if _exporting():
        try:
            import logfire

            attributes = {"route": route, "model": model}
            logfire.metric_counter("hr_llm_cost_usd", unit="USD").add(cost or 0.0, attributes)
            logfire.metric_counter("hr_llm_tokens", unit="1").add(
                prompt_tokens + completion_tokens, attributes
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must not fail a call
            logger.warning("cost metric failed: %s", type(exc).__name__)


class CostRecorder:
    def __init__(self, backend: CacheBackend, settings: Settings) -> None:
        self._backend = backend
        self._settings = settings

    def user_hash(self, user_id: str) -> str:
        key = self._settings.secret("gateway_user_hash_key")
        return user_id_hash(user_id, key)[:USER_HASH_CHARS] if key else "unattributed"

    async def record_turn(
        self,
        *,
        user_id: str,
        request_id: str,
        usage: TurnUsage,
        kind: str,
        cache: str | None,
        outcome: str = "",
        latency_s: float = 0.0,
        prompt_version: str = "",
        guard_blocked: bool = False,
        guard_unavailable: bool = False,
    ) -> None:
        """One event per turn (Logfire) and the per-day/per-user counters (dashboard).

        Stage 8 adds the turn's outcome, latency, prompt version and guard results to the
        event: the SLO and alert queries (``docs/observability/alerts.md``) read them.
        """
        if not self._settings.cost_tracking_enabled:
            return
        day = utc_today().isoformat()
        user = self.user_hash(user_id)
        if _exporting():
            try:
                import logfire

                logfire.info(
                    "chat turn cost",
                    request_id=request_id,
                    kind=kind,
                    cache=cache or "none",
                    user_hash=user,
                    day=day,
                    cost_usd=round(usage.cost_usd, 8),
                    llm_calls=usage.llm_calls,
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    unpriced_calls=usage.unpriced_calls,
                    cost_by_route=usage.by_route,
                    outcome=outcome,
                    latency_s=round(latency_s, 3),
                    prompt_version=prompt_version,
                    guard_blocked=guard_blocked,
                    guard_unavailable=guard_unavailable,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("cost event failed: %s", type(exc).__name__)
        ttl = self._settings.cost_retention_days * 86_400
        # An answer released after an HR review is not a new employee request: its cost counts,
        # but it is reported apart so that requests and the cache hit rate stay meaningful.
        # The online eval's judge calls (Stage 8) are not requests either.
        release = kind == "review_release"
        online_eval = kind == "online_eval"
        not_a_request = release or online_eval
        try:
            await self._backend.hincrbyfloat(
                DAY_KEY + day,
                {
                    "requests": 0 if not_a_request else 1,
                    "review_releases": 1 if release else 0,
                    "online_evals": 1 if online_eval else 0,
                    "cache_hits": 1 if cache else 0,
                    "llm_calls": usage.llm_calls,
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "cost_usd": usage.cost_usd,
                    "unpriced_calls": usage.unpriced_calls,
                },
                ttl,
            )
            if online_eval:
                return  # the app's own judge calls: counted in the day totals, not as a user
            await self._backend.hincrbyfloat(USER_COST_KEY + day, {user: usage.cost_usd}, ttl)
            await self._backend.hincrbyfloat(USER_REQUESTS_KEY + day, {user: 0 if not_a_request else 1}, ttl)
        except Exception as exc:  # noqa: BLE001 - the dashboard misses one turn; the answer is unaffected
            logger.warning("cost counters not updated: %s", type(exc).__name__)

    # ---- privacy (Stage 9) ---------------------------------------------------------
    def _retained_days(self) -> list[str]:
        today = utc_today()
        return [
            (today - timedelta(days=offset)).isoformat()
            for offset in range(self._settings.cost_retention_days + 1)
        ]

    async def user_usage(self, user_id: str) -> list[dict[str, Any]]:
        """The user's requests and cost per day, for a data export."""
        user = self.user_hash(user_id)
        if user == "unattributed":
            return []
        usage = []
        for day in self._retained_days():
            cost = (await self._backend.hgetall(USER_COST_KEY + day)).get(user)
            requests = (await self._backend.hgetall(USER_REQUESTS_KEY + day)).get(user)
            if cost is not None or requests is not None:
                usage.append({"day": day, "requests": int(requests or 0), "cost_usd": round(cost or 0.0, 6)})
        return usage

    async def forget_user(self, user_id: str) -> int:
        """Remove the user from the per-user counters; the day totals (not personal) stay."""
        user = self.user_hash(user_id)
        if user == "unattributed":
            return 0
        days = 0
        for day in self._retained_days():
            removed_cost = await self._backend.hdel(USER_COST_KEY + day, user)
            removed_requests = await self._backend.hdel(USER_REQUESTS_KEY + day, user)
            days += int(removed_cost or removed_requests)
        return days

    async def summary(self, days: int) -> list[dict[str, Any]]:
        """Newest day first: totals, cache hits and the users with the highest cost."""
        today = utc_today()
        out = []
        for offset in range(days):
            day = (today - timedelta(days=offset)).isoformat()
            totals = await self._backend.hgetall(DAY_KEY + day)
            costs = await self._backend.hgetall(USER_COST_KEY + day)
            requests = await self._backend.hgetall(USER_REQUESTS_KEY + day)
            users = sorted(costs, key=lambda user: (costs[user], requests.get(user, 0)), reverse=True)  # nosec B113
            out.append(
                {
                    "day": day,
                    "requests": int(totals.get("requests", 0)),
                    "cache_hits": int(totals.get("cache_hits", 0)),
                    "review_releases": int(totals.get("review_releases", 0)),
                    "online_evals": int(totals.get("online_evals", 0)),
                    "llm_calls": int(totals.get("llm_calls", 0)),
                    "prompt_tokens": int(totals.get("prompt_tokens", 0)),
                    "completion_tokens": int(totals.get("completion_tokens", 0)),
                    "cost_usd": round(totals.get("cost_usd", 0.0), 6),
                    "unpriced_calls": int(totals.get("unpriced_calls", 0)),
                    "users": len(requests),
                    "top_users": [
                        {
                            "user": user,
                            "requests": int(requests.get(user, 0)),  # nosec B113
                            "cost_usd": round(costs[user], 6),
                        }
                        for user in users[:TOP_USERS]
                    ],
                }
            )
        return out
