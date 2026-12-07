"""Coordination between several app instances (Stage 12), through Redis.

One process orders its own work with ``asyncio`` locks. With two or more instances behind a
load balancer, the same rules must hold across them: one turn per conversation at a time, one
writer per policy document, one password check per account, and no new writes for a user whose
data is being deleted. :class:`RedisCoordinator` adds that; without it (one instance, tests)
everything stays in-process.

Every key expires, so a crashed instance cannot block others for longer than ``ttl``. A Redis
outage makes the guarded operation fail rather than run unguarded.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from hr_assistant.core.exceptions import DependencyUnavailableError
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

PREFIX = "hr-coord:"
POLL_SECONDS = 0.1
# Counting is one atomic step each, so a count can neither lose its expiry nor be deleted
# between another instance's increment and ours.
ENTER_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return count
"""
LEAVE_SCRIPT = """
local count = redis.call('DECR', KEYS[1])
if count <= 0 then redis.call('DEL', KEYS[1]) end
return count
"""


class RedisCoordinator:
    def __init__(self, redis: Any, *, ttl_seconds: int) -> None:
        self._redis = redis
        self.ttl = ttl_seconds

    @staticmethod
    def _key(kind: str, name: str) -> str:
        # Names may contain user ids: only their hash is stored.
        return f"{PREFIX}{kind}:{hashlib.sha256(name.encode()).hexdigest()}"

    def lock(self, name: str) -> Any:
        """A Redis lock with ``acquire()``, ``extend()`` and ``release()``."""
        return self._redis.lock(
            self._key("lock", name), timeout=self.ttl, blocking_timeout=self.ttl, sleep=POLL_SECONDS
        )

    async def claim(self, name: str) -> bool:
        """Set a flag; False if another instance holds it."""
        return bool(await self._redis.set(self._key("flag", name), "1", nx=True, ex=self.ttl))

    async def refresh(self, name: str) -> None:
        await self._redis.expire(self._key("flag", name), self.ttl)

    async def flagged(self, name: str) -> bool:
        return bool(await self._redis.exists(self._key("flag", name)))

    async def unclaim(self, name: str) -> None:
        await self._redis.delete(self._key("flag", name))

    async def enter(self, name: str) -> None:
        await self._redis.eval(ENTER_SCRIPT, 1, self._key("count", name), self.ttl)

    async def leave(self, name: str) -> None:
        await self._redis.eval(LEAVE_SCRIPT, 1, self._key("count", name))

    async def count(self, name: str) -> int:
        return int(await self._redis.get(self._key("count", name)) or 0)

    @contextlib.asynccontextmanager
    async def kept_alive(self, renew: Callable[[], Awaitable[object]]) -> AsyncIterator[None]:
        """Renew an expiring key while the block runs, however long it takes."""

        async def beat() -> None:
            while True:
                await asyncio.sleep(self.ttl / 3)
                try:
                    await renew()
                except Exception as exc:  # noqa: BLE001 - retried at the next beat
                    logger.warning("coordination key not renewed: %s", type(exc).__name__)

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


class SharedLock:
    """A process lock plus the cross-instance lock, used like an ``asyncio.Lock``.

    ``locked()`` only knows about this process (it is a hint for skipping optional work)."""

    def __init__(self, local: asyncio.Lock, coordinator: RedisCoordinator, name: str) -> None:
        self._local = local
        self._coordinator = coordinator
        self._name = name
        self._remote: Any = None
        self._alive: Any = None

    def locked(self) -> bool:
        return self._local.locked()

    async def __aenter__(self) -> None:
        await self._local.acquire()
        try:
            remote = self._coordinator.lock(self._name)
            if not await remote.acquire():
                raise DependencyUnavailableError("another instance holds the lock for too long")
            self._remote = remote
            ttl = self._coordinator.ttl
            self._alive = self._coordinator.kept_alive(lambda: remote.extend(ttl, replace_ttl=True))
            await self._alive.__aenter__()
        except BaseException:
            self._local.release()
            raise

    async def __aexit__(self, *exc_info: object) -> None:
        remote, self._remote = self._remote, None
        alive, self._alive = self._alive, None
        try:
            await alive.__aexit__(None, None, None)
            await asyncio.shield(remote.release())
        except Exception as exc:  # noqa: BLE001 - it expires by itself
            logger.warning("shared lock not released: %s", type(exc).__name__)
        finally:
            self._local.release()


def guarded(local: asyncio.Lock, coordinator: RedisCoordinator | None, name: str) -> Any:
    """``local`` alone for one instance; with a coordinator, held across instances too."""
    return local if coordinator is None else SharedLock(local, coordinator, name)
