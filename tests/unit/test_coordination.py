"""Stage 12: rules that must hold across several app instances, and the client address."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from hr_assistant.api.middleware import ClientAddressMiddleware
from hr_assistant.core.container import AppContainer
from hr_assistant.core.coordination import ENTER_SCRIPT, LEAVE_SCRIPT, RedisCoordinator, guarded
from hr_assistant.core.exceptions import ConflictError
from hr_assistant.services.chat_service import ChatService


class FakeLock:
    def __init__(self, held: dict[str, asyncio.Lock], name: str) -> None:
        self._lock = held.setdefault(name, asyncio.Lock())

    async def acquire(self) -> bool:
        await self._lock.acquire()
        return True

    async def extend(self, ttl, replace_ttl=False):
        self.extended = getattr(self, "extended", 0) + 1
        return True

    async def release(self) -> None:
        self._lock.release()


class FakeRedis:
    """The few Redis commands the coordinator uses, shared by two "instances"."""

    def __init__(self) -> None:
        self.data: dict[str, int | str] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def lock(self, name, **kwargs):
        return FakeLock(self.locks, name)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def exists(self, key):
        return int(key in self.data)

    async def delete(self, key):
        self.data.pop(key, None)

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def decr(self, key):
        self.data[key] = int(self.data.get(key, 0)) - 1
        return self.data[key]

    async def expire(self, key, ttl):
        self.expired = [*getattr(self, "expired", []), key]
        return True

    async def eval(self, script, keys, key, *args):
        if script == ENTER_SCRIPT:
            count = await self.incr(key)
            await self.expire(key, args[0])
            return count
        assert script == LEAVE_SCRIPT
        count = await self.decr(key)
        if count <= 0:
            await self.delete(key)
        return count

    async def get(self, key):
        return self.data.get(key)


def instances(redis=None):
    redis = redis or FakeRedis()
    make = lambda: ChatService(  # noqa: E731
        graph=None,
        preferences=None,
        budget_factory=None,
        coordinator=RedisCoordinator(redis, ttl_seconds=30),
        erase_wait_seconds=0.3,
    )
    return redis, make(), make()


async def test_a_lock_is_held_across_instances():
    redis = FakeRedis()
    order: list[str] = []

    async def work(name):
        async with guarded(asyncio.Lock(), RedisCoordinator(redis, ttl_seconds=30), "thread:1"):
            order.append(f"{name} in")
            await asyncio.sleep(0.02)
            order.append(f"{name} out")

    await asyncio.gather(work("a"), work("b"))

    assert order in (["a in", "a out", "b in", "b out"], ["b in", "b out", "a in", "a out"])


async def test_a_deletion_on_one_instance_refuses_turns_on_the_other():
    redis, first, second = instances()
    async with first.erasing("alice"):
        with pytest.raises(ConflictError):
            async with second.turn("alice"):
                pass
        with pytest.raises(ConflictError):
            async with second.erasing("alice"):
                pass
    async with second.turn("alice"):
        pass
    assert redis.data == {}  # nothing is left behind


async def test_a_deletion_waits_for_a_turn_running_on_the_other_instance():
    _, first, second = instances()
    async with second.turn("alice"):
        with pytest.raises(ConflictError, match="turns still running"):
            async with first.erasing("alice"):
                pass
    async with first.erasing("alice"):
        pass


@pytest.mark.parametrize(
    ("env", "backend"), [("production", "redis"), ("staging", "redis"), ("development", "memory")]
)
def test_deployed_instances_coordinate_through_redis(make_settings, env, backend):
    assert make_settings(app_env=env).resolved_coordination_backend == backend
    assert (AppContainer(make_settings()).coordinator) is None


async def test_a_redis_failure_at_the_end_of_a_turn_does_not_block_deletion_forever():
    redis, first, _ = instances()
    original = redis.eval

    async def failing_leave(script, *args):
        if script == LEAVE_SCRIPT:
            raise ConnectionError("down")
        return await original(script, *args)

    redis.eval = failing_leave
    async with first.turn("alice"):
        pass
    assert first._active == {}  # the local count did not stick


async def test_long_work_keeps_its_lock_and_flag_alive():
    redis = FakeRedis()
    coordinator = RedisCoordinator(redis, ttl_seconds=0.06)  # a beat every 20 ms
    lock = guarded(asyncio.Lock(), coordinator, "document:1")
    async with lock:
        remote = lock._remote
        await asyncio.sleep(0.1)
    assert remote.extended >= 2
    service = ChatService(None, preferences=None, budget_factory=None, coordinator=coordinator)
    async with service.erasing("alice"):
        await asyncio.sleep(0.1)
    assert len([key for key in redis.expired if ":flag:" in key]) >= 2


def test_per_process_coordination_is_refused_when_deployed(make_settings):
    with pytest.raises(ValidationError):
        make_settings(app_env="production", coordination_backend="memory")


@pytest.mark.parametrize(
    ("hops", "header", "client"),
    [
        (0, "6.6.6.6, 1.2.3.4", "10.0.0.9"),
        (1, "6.6.6.6, 1.2.3.4", "1.2.3.4"),  # the left entry is whatever the caller sent
        (2, "1.2.3.4, 10.1.1.1", "1.2.3.4"),
        (2, "1.2.3.4", "10.0.0.9"),
        (1, "", "10.0.0.9"),
    ],
)
async def test_the_client_address_counts_only_our_proxies(hops, header, client):
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    headers = [(b"x-forwarded-for", header.encode())] if header else []
    scope = {"type": "http", "headers": headers, "client": ("10.0.0.9", 1)}
    await ClientAddressMiddleware(app, hops=hops)(scope, None, None)

    assert seen["client"] == client


async def test_a_failed_warm_up_is_tried_again(make_settings, monkeypatch):
    container = AppContainer(make_settings(assistant_retry_backoff_seconds=0.01))
    attempts = []

    async def build():
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("database still starting")

    async def no_wait(_):
        return None

    monkeypatch.setattr(container, "chat_service", build)
    monkeypatch.setattr("hr_assistant.core.container.asyncio.sleep", no_wait)
    await asyncio.wait_for(container._warmup(), 2)
    assert len(attempts) == 3
