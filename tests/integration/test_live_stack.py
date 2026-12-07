"""Live readiness of the real dependencies, using the real .env settings.

Needs `docker compose up -d postgres redis` for Postgres/Redis, and network
access to Qdrant Cloud and the model providers.  Run with:  pytest -m integration
"""

import pytest

from hr_assistant.core.container import AppContainer
from hr_assistant.core.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
async def container():
    c = AppContainer(Settings())
    await c.startup()
    yield c
    await c.shutdown()


async def _status(container: AppContainer, name: str) -> dict:
    return (await container.check_readiness()).as_dict()["dependencies"][name]


async def test_config_complete(container):
    assert (await _status(container, "config"))["ok"]


async def test_postgres_reachable(container):
    assert (await _status(container, "postgres"))["ok"]


async def test_redis_reachable(container):
    assert (await _status(container, "redis"))["ok"]


async def test_gateway_reachable(container):
    assert (await _status(container, "gateway"))["ok"]


async def test_qdrant_reachable(container):
    assert (await _status(container, "qdrant"))["ok"]
