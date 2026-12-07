"""Request budgets, Redis-backed daily quota, and gateway circuit breaker."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from hmac import digest
from typing import Protocol

from hr_assistant.core.exceptions import BudgetExceededError, DependencyUnavailableError


class RedisCounter(Protocol):
    def pipeline(self, transaction: bool = True) -> object: ...
    async def incrby(self, name: str, amount: int) -> int: ...


def user_id_hash(user_id: str, key: str) -> str:
    """Return a keyed identifier safe for metadata and Redis keys."""
    return digest(key.encode(), user_id.encode(), "sha256").hex()


@dataclass
class RequestBudget:
    max_calls: int
    max_tokens: int
    calls: int = 0
    tokens: int = 0

    def reserve(self, *, calls: int = 1, tokens: int = 0) -> None:
        if calls < 0 or tokens < 0:
            raise ValueError("Budget reservations cannot be negative.")
        if self.calls + calls > self.max_calls or self.tokens + tokens > self.max_tokens:
            raise BudgetExceededError("request budget exceeded")
        self.calls += calls
        self.tokens += tokens

    def reconcile_tokens(self, reserved_tokens: int, actual_tokens: int) -> None:
        """Replace a conservative reservation with provider-reported usage."""
        if actual_tokens < 0:
            raise ValueError("Token usage cannot be negative.")
        updated = self.tokens - reserved_tokens + actual_tokens
        self.tokens = updated


@dataclass(frozen=True)
class QuotaReservation:
    key: str
    tokens: int


class DailyUserQuota:
    """Atomic per-user daily token accounting; hashes user IDs in Redis keys."""

    def __init__(
        self,
        redis: RedisCounter,
        daily_limit: int,
        user_hash_key: str,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._daily_limit = daily_limit
        self._user_hash_key = user_hash_key
        self._now = now

    def _key(self, user_id: str, day: int) -> str:
        return f"hr:gateway:quota:{day}:{user_id_hash(user_id, self._user_hash_key)}"

    async def reserve(self, user_id: str, tokens: int) -> QuotaReservation:
        if tokens < 0:
            raise ValueError("Token usage cannot be negative.")
        day = int(self._now() // 86_400)
        key = self._key(user_id, day)
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.incrby(key, tokens)
        pipeline.expire(key, 86_400, nx=True)
        total, _ = await pipeline.execute()
        if total > self._daily_limit:
            await self._redis.incrby(key, -tokens)
            raise BudgetExceededError("daily user token quota exceeded")
        return QuotaReservation(key, tokens)

    async def forget(self, user_id: str) -> int:
        """Stage 9: delete the user's counters (today's and yesterday's; older ones expired)."""
        today = int(self._now() // 86_400)
        keys = [self._key(user_id, day) for day in (today - 1, today)]
        return int(await self._redis.delete(*keys))

    async def forget_once(self, user_id: str) -> bool:
        """:meth:`forget`, at most once in 24 hours per user; returns whether it ran.

        A data deletion must not become a way to reset the daily limit. The marker is set
        before the counters are touched (so a later failure cannot reopen the limit), holds
        only the keyed user hash and expires by itself. It is deliberately not in the audit
        log, whose erased rows must not be traceable to the user."""
        marker = f"hr:privacy:quota-reset:{user_id_hash(user_id, self._user_hash_key)}"
        if not await self._redis.set(marker, "1", nx=True, ex=86_400):
            return False
        try:
            await self.forget(user_id)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._redis.delete(marker)  # nothing was reset: a retry may try again
            raise
        return True

    async def reconcile(self, reservation: QuotaReservation, actual_tokens: int) -> None:
        delta = actual_tokens - reservation.tokens
        if delta:
            await self._redis.incrby(reservation.key, delta)


class CircuitBreaker:
    """In-process breaker. It protects the gateway while its provider is failing."""

    def __init__(
        self,
        failure_threshold: int,
        reset_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failure_threshold
        self._reset_seconds = reset_seconds
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = asyncio.Lock()

    async def allow(self) -> None:
        async with self._lock:
            if self._opened_at is None:
                return
            if self._clock() - self._opened_at >= self._reset_seconds:
                self._opened_at = None
                self._failures = 0
                return
            raise DependencyUnavailableError("LLM gateway circuit breaker is open")

    async def record_success(self) -> None:
        async with self._lock:
            self._failures = 0
            self._opened_at = None

    async def record_failure(self) -> None:
        async with self._lock:
            self._failures += 1
            if self._failures >= self._threshold:
                self._opened_at = self._clock()
