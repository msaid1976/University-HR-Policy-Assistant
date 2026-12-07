"""Checkpointer (conversation threads) and store (preferences) for the graph.

* ``postgres``: ``AsyncPostgresSaver`` + ``AsyncPostgresStore``. Production/staging
  (``MEMORY_BACKEND=auto``) and the Docker stack.
* ``sqlite``: ``AsyncSqliteSaver`` (``MEMORY_SQLITE_PATH``) + ``AsyncSqliteStore`` (a
  separate ``-store`` file next to it). Development with ``auto``.
* ``memory``: ``InMemorySaver`` + ``InMemoryStore``. Tests (``APP_ENV=test`` with ``auto``).

Postgres gets its own small pool: LangGraph's savers need ``autocommit`` and ``dict_row``
connections, which the container's general pool does not use.

``database`` (Stage 6) holds the app's own tables: the HR review queue, its audit trail and
feedback. It uses the same Postgres pool, a separate ``-app`` SQLite file, or an in-memory
SQLite database for the ``memory`` backend.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from hr_assistant.core.settings import AppEnv, Settings
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)


def resolve_backend(settings: Settings) -> str:
    if settings.memory_backend != "auto":
        return settings.memory_backend
    if settings.is_production:
        return "postgres"
    return "memory" if settings.app_env is AppEnv.TEST else "sqlite"


@dataclass
class MemoryResources:
    backend: str
    checkpointer: Any
    store: Any
    _stack: AsyncExitStack
    database: Any = None

    async def aclose(self) -> None:
        await self._stack.aclose()


async def open_memory(settings: Settings) -> MemoryResources:
    """Open and set up the checkpointer and store; the caller must ``aclose()`` them."""
    backend = resolve_backend(settings)
    stack = AsyncExitStack()
    try:
        if backend == "postgres":
            checkpointer, store, database = await _open_postgres(settings, stack)
        elif backend == "sqlite":
            checkpointer, store, database = await _open_sqlite(settings, stack)
        else:
            from langgraph.checkpoint.memory import InMemorySaver
            from langgraph.store.memory import InMemoryStore

            from hr_assistant.memory.sql import SqliteDatabase

            checkpointer, store = InMemorySaver(), InMemoryStore()
            database = await SqliteDatabase.open(":memory:")
            stack.push_async_callback(database.aclose)
    except BaseException:
        await stack.aclose()
        raise
    logger.info("Conversation memory backend: %s", backend)
    return MemoryResources(backend, checkpointer, store, stack, database)


SETUP_LOCK = 7300602
SETUP_LOCK_ATTEMPTS = 240


@asynccontextmanager
async def _one_instance_at_a_time(url: str) -> AsyncIterator[None]:
    """LangGraph's table setup is not safe when instances start together on an empty database.

    Polled with ``pg_try_advisory_lock``: a statement left waiting for the lock would block the
    holder's ``CREATE INDEX CONCURRENTLY``."""
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row

    # Its own connection: the setup itself needs the pool, even one of size 1.
    async with await AsyncConnection.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for _ in range(SETUP_LOCK_ATTEMPTS):
            cursor = await conn.execute("SELECT pg_try_advisory_lock(%s) AS held", (SETUP_LOCK,))
            if (await cursor.fetchone())["held"]:
                break
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError("another instance is still setting up the database")
        try:
            yield
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (SETUP_LOCK,))


async def _open_postgres(settings: Settings, stack: AsyncExitStack) -> tuple[Any, Any, Any]:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    url = settings.secret("database_url")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    pool = AsyncConnectionPool(
        url,
        min_size=1,
        max_size=settings.memory_pool_max_size,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    stack.push_async_callback(pool.close)
    await pool.open(wait=True, timeout=settings.readiness_timeout_seconds * 3)
    checkpointer, store = AsyncPostgresSaver(pool), AsyncPostgresStore(pool)
    async with _one_instance_at_a_time(url):
        await checkpointer.setup()  # idempotent table migrations
        await store.setup()
    from hr_assistant.memory.sql import PostgresDatabase

    return checkpointer, store, PostgresDatabase(pool)


async def _open_sqlite(settings: Settings, stack: AsyncExitStack) -> tuple[Any, Any, Any]:
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.store.sqlite.aio import AsyncSqliteStore

    path = settings.memory_sqlite_path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Separate files: two connections writing one SQLite file lock each other out.
    saver_conn = await aiosqlite.connect(str(path))
    stack.push_async_callback(saver_conn.close)
    # The store runs its own BEGIN/COMMIT, so its connection is in autocommit mode.
    store_path = path.with_name(path.stem + "-store" + path.suffix)
    store_conn = await aiosqlite.connect(str(store_path), isolation_level=None)
    stack.push_async_callback(store_conn.close)
    checkpointer, store = AsyncSqliteSaver(saver_conn), AsyncSqliteStore(store_conn)
    await checkpointer.setup()
    await store.setup()
    from hr_assistant.memory.sql import SqliteDatabase

    database = await SqliteDatabase.open(str(path.with_name(path.stem + "-app" + path.suffix)))
    stack.push_async_callback(database.aclose)
    return checkpointer, store, database
