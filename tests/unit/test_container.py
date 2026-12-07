"""AppContainer: startup policy and readiness aggregation."""

import asyncio

import pytest

from hr_assistant.core.container import AppContainer
from tests.conftest import VALID_RUNTIME, FakeContainer, failing_check, ok_check


async def test_startup_tolerates_missing_settings_in_development(make_settings):
    container = AppContainer(make_settings())
    await container.startup()
    assert container.started
    await container.shutdown()


async def test_startup_fails_fast_in_production_when_settings_missing(make_settings):
    container = AppContainer(make_settings(app_env="production", **VALID_RUNTIME))
    with pytest.raises(ValueError, match="DATABASE_URL"):
        await container.startup()


async def test_readiness_all_ok(runtime_settings):
    container = FakeContainer(runtime_settings, checks={"a": (ok_check, True), "b": (ok_check, True)})
    report = await container.check_readiness()
    assert report.ready
    assert report.as_dict()["status"] == "ready"


async def test_readiness_required_failure_is_not_ready(runtime_settings):
    container = FakeContainer(runtime_settings, checks={"a": (ok_check, True), "db": (failing_check, True)})
    report = await container.check_readiness()
    assert not report.ready
    detail = report.as_dict()["dependencies"]["db"]
    assert detail["ok"] is False
    assert detail["detail"] == "ConnectionError"  # type only, never the message


async def test_readiness_optional_failure_stays_ready(runtime_settings):
    container = FakeContainer(
        runtime_settings, checks={"a": (ok_check, True), "cache": (failing_check, False)}
    )
    report = await container.check_readiness()
    assert report.ready
    assert report.as_dict()["dependencies"]["cache"]["ok"] is False


async def test_readiness_check_timeout(make_settings):
    settings = make_settings(readiness_timeout_seconds=0.05, **VALID_RUNTIME)

    async def slow() -> None:
        await asyncio.sleep(1)

    container = FakeContainer(settings, checks={"slow": (slow, True)})
    report = await container.check_readiness()
    assert not report.ready
    assert report.as_dict()["dependencies"]["slow"]["detail"] == "timeout"


async def test_readiness_checks_run_concurrently(make_settings):
    settings = make_settings(readiness_timeout_seconds=2, **VALID_RUNTIME)

    async def nap() -> None:
        await asyncio.sleep(0.2)

    container = FakeContainer(settings, checks={f"c{i}": (nap, True) for i in range(5)})
    loop = asyncio.get_running_loop()
    start = loop.time()
    await container.check_readiness()
    assert loop.time() - start < 0.6  # 5 x 0.2s sequentially would be 1s


async def test_default_checks_cover_all_dependencies(runtime_settings, make_settings):
    names = set(AppContainer(runtime_settings).readiness_checks())
    assert names == {"config", "qdrant", "gateway", "assistant", "postgres", "redis"}
    dev = AppContainer(runtime_settings).readiness_checks()
    assert dev["postgres"][1] is False and dev["redis"][1] is False  # optional until Stage 5/7
    prod = AppContainer(make_settings(app_env="production", **VALID_RUNTIME)).readiness_checks()
    assert prod["postgres"][1] is True and prod["redis"][1] is True


async def test_missing_urls_fail_their_check(make_settings):
    report = await AppContainer(make_settings()).check_readiness()
    deps = report.as_dict()["dependencies"]
    assert not report.ready
    assert deps["config"]["ok"] is False
    assert deps["qdrant"]["ok"] is False
    assert deps["redis"]["ok"] is False and deps["postgres"]["ok"] is False


# ---------------------------------------------------------------------------
# Assistant warm-up, timeout and failure backoff (review finding 1)
# ---------------------------------------------------------------------------
class BuildCounter(AppContainer):
    """Real chat_service() logic (lock, timeout, backoff) with a fake graph build."""

    def __init__(self, settings, *, delay=0.0, fail=False):
        super().__init__(settings)
        self.builds = 0
        self.delay = delay
        self.fail = fail

    async def _build_chat_service(self):
        self.builds += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise ConnectionError("qdrant down")
        return "agent"


async def test_startup_warms_assistant_in_background(make_settings):
    container = BuildCounter(make_settings(**VALID_RUNTIME), delay=0.05)
    await container.startup()  # returns immediately; build runs in the background
    assert not container.chat_ready
    await container._warmup_task
    assert container.chat_ready and container.builds == 1
    deps = (await container.check_readiness()).as_dict()["dependencies"]
    assert deps["assistant"]["ok"] is True
    await container.shutdown()


async def test_readiness_reports_assistant_building(make_settings):
    container = BuildCounter(make_settings(assistant_warmup=False, **VALID_RUNTIME))
    deps = (await container.check_readiness()).as_dict()["dependencies"]
    assert deps["assistant"] == {**deps["assistant"], "ok": False, "detail": "building"}


async def test_concurrent_first_requests_build_once(make_settings):
    container = BuildCounter(make_settings(assistant_warmup=False, **VALID_RUNTIME), delay=0.1)
    results = await asyncio.gather(*(container.chat_service() for _ in range(5)))
    assert results == ["agent"] * 5
    assert container.builds == 1


async def test_failed_build_backs_off_instead_of_rebuilding(make_settings):
    from hr_assistant.core.exceptions import DependencyUnavailableError

    settings = make_settings(assistant_warmup=False, assistant_retry_backoff_seconds=60, **VALID_RUNTIME)
    container = BuildCounter(settings, fail=True)
    with pytest.raises(ConnectionError):
        await container.chat_service()
    for _ in range(3):  # within the backoff window: fail fast, no rebuild
        with pytest.raises(DependencyUnavailableError):
            await container.chat_service()
    assert container.builds == 1
    deps = (await container.check_readiness()).as_dict()["dependencies"]
    assert deps["assistant"]["detail"] == "build failed"


async def test_failed_build_retries_after_backoff(make_settings):
    settings = make_settings(assistant_warmup=False, assistant_retry_backoff_seconds=0.05, **VALID_RUNTIME)
    container = BuildCounter(settings, fail=True)
    with pytest.raises(ConnectionError):
        await container.chat_service()
    await asyncio.sleep(0.1)
    container.fail = False
    assert await container.chat_service() == "agent"
    assert container.builds == 2


async def test_build_timeout(make_settings):
    settings = make_settings(assistant_warmup=False, assistant_build_timeout_seconds=0.05, **VALID_RUNTIME)
    container = BuildCounter(settings, delay=0.5)
    with pytest.raises(TimeoutError):
        await container.chat_service()
    assert not container.chat_ready


async def test_shutdown_cancels_pending_warmup(make_settings):
    container = BuildCounter(make_settings(**VALID_RUNTIME), delay=0.3)
    await container.startup()
    await container.shutdown()  # must not hang or raise
    assert container._warmup_task is None


# ---------------------------------------------------------------------------
# Postgres pool created once under concurrency (review finding 6)
# ---------------------------------------------------------------------------
async def test_pg_pool_created_once_under_concurrency(make_settings, monkeypatch):
    import psycopg_pool

    created = []

    class FakePool:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.closed = False

        async def open(self, wait=True, timeout=None):  # noqa: ASYNC109 - mirrors psycopg API
            await asyncio.sleep(0.05)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    container = AppContainer(make_settings(database_url="postgresql://u:p@db:5432/x"))
    pools = await asyncio.gather(*(container.pg_pool() for _ in range(5)))
    assert len(created) == 1 and all(p is created[0] for p in pools)
    await container.shutdown()
    assert created[0].closed


async def test_pg_pool_closed_when_open_fails(make_settings, monkeypatch):
    import psycopg_pool

    created = []

    class FailingPool:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.closed = False

        async def open(self, wait=True, timeout=None):  # noqa: ASYNC109 - mirrors psycopg API
            raise psycopg_pool.PoolTimeout("no db")

        async def close(self):
            self.closed = True

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FailingPool)
    container = AppContainer(make_settings(database_url="postgresql://u:p@db:5432/x"))
    with pytest.raises(psycopg_pool.PoolTimeout):
        await container.pg_pool()
    assert created[0].closed  # no leaked pool workers
