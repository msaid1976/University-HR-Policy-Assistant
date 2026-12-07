"""Key-value storage for the caches and the cost counters: Redis, or in-process memory.

Redis is the production backend (shared by every worker, so one publish invalidates the
cache everywhere). The memory backend is for development without Redis and for tests; it
lives in one process only, which ``Settings`` refuses in production.

Every key is written with a TTL except the knowledge-base version counter.
"""

from __future__ import annotations

import time
from typing import Any, Protocol


class CacheBackend(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def set(self, key: str, value: bytes, ttl: int) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def hincrbyfloat(self, key: str, values: dict[str, float], ttl: int) -> None: ...
    async def hgetall(self, key: str) -> dict[str, float]: ...
    async def delete(self, key: str) -> None: ...
    async def hdel(self, key: str, field: str) -> bool: ...


class RedisBackend:
    """Over the container's ``redis.asyncio`` client (bytes in, bytes out)."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def get(self, key: str) -> bytes | None:
        return await self._redis.get(key)

    async def set(self, key: str, value: bytes, ttl: int) -> None:
        await self._redis.set(key, value, ex=ttl)

    async def incr(self, key: str) -> int:
        return int(await self._redis.incr(key))

    async def hincrbyfloat(self, key: str, values: dict[str, float], ttl: int) -> None:
        pipeline = self._redis.pipeline(transaction=True)
        for field, amount in values.items():
            pipeline.hincrbyfloat(key, field, float(amount))
        pipeline.expire(key, ttl)
        await pipeline.execute()

    async def delete(self, key: str) -> None:
        await self._redis.delete(key)

    async def hdel(self, key: str, field: str) -> bool:
        return bool(await self._redis.hdel(key, field))

    async def hgetall(self, key: str) -> dict[str, float]:
        raw = await self._redis.hgetall(key)
        return {_text(field): float(_text(value)) for field, value in raw.items()}


class MemoryBackend:
    """One process only. Expired entries are dropped when read."""

    def __init__(self, *, clock: Any = time.time) -> None:
        self._clock = clock
        self._values: dict[str, tuple[float | None, bytes]] = {}
        self._hashes: dict[str, tuple[float, dict[str, float]]] = {}

    async def get(self, key: str) -> bytes | None:
        entry = self._values.get(key)
        if entry is None:
            return None
        expires, value = entry
        if expires is not None and expires <= self._clock():
            del self._values[key]
            return None
        return value

    async def set(self, key: str, value: bytes, ttl: int) -> None:
        self._values[key] = (self._clock() + ttl, bytes(value))

    async def incr(self, key: str) -> int:
        current = int((await self.get(key)) or b"0") + 1
        expires = self._values.get(key, (None, b""))[0]
        self._values[key] = (expires, str(current).encode())
        return current

    async def hincrbyfloat(self, key: str, values: dict[str, float], ttl: int) -> None:
        current = await self.hgetall(key)
        for field, amount in values.items():
            current[field] = current.get(field, 0.0) + float(amount)
        self._hashes[key] = (self._clock() + ttl, current)

    async def delete(self, key: str) -> None:
        self._values.pop(key, None)
        self._hashes.pop(key, None)

    async def hdel(self, key: str, field: str) -> bool:
        entry = self._hashes.get(key)
        return entry is not None and entry[1].pop(field, None) is not None

    async def hgetall(self, key: str) -> dict[str, float]:
        entry = self._hashes.get(key)
        if entry is None or entry[0] <= self._clock():
            self._hashes.pop(key, None)
            return {}
        return dict(entry[1])


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
