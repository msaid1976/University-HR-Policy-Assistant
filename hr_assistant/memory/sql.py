"""A small async SQL layer shared by the review queue, the audit trail and feedback.

The same SQL runs on Postgres (production, the Docker stack) and SQLite (local development,
and ``:memory:`` in tests), so tests exercise the real statements. SQL is written with ``?``
placeholders; the Postgres adapter rewrites them to ``%s``. Statements must therefore not
contain a literal ``?`` or ``%``.

Every write that must be atomic runs inside :meth:`Database.transaction`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol

Params = Sequence[Any]


class Tx(Protocol):
    async def execute(self, sql: str, params: Params = ()) -> None: ...
    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None: ...
    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]: ...


class Database(Protocol):
    dialect: str

    def transaction(self) -> Any: ...
    async def setup(self, statements: Sequence[str]) -> None: ...
    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None: ...
    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]: ...
    async def execute(self, sql: str, params: Params = ()) -> None: ...


class _Shortcuts:
    """One-statement helpers, each in its own transaction."""

    def transaction(self) -> Any:  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        async with self.transaction() as tx:
            return await tx.fetchone(sql, params)

    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        async with self.transaction() as tx:
            return await tx.fetchall(sql, params)

    async def execute(self, sql: str, params: Params = ()) -> None:
        async with self.transaction() as tx:
            await tx.execute(sql, params)


async def purge_rows(db: Database, table: str, where: str, params: Params, *, dry_run: bool = False) -> int:
    """Delete (or, in a dry run, count) rows. ``table`` and ``where`` are fixed code strings,
    never input."""
    async with db.transaction() as tx:
        if dry_run:
            row = await tx.fetchone(f"SELECT count(*) AS n FROM {table} WHERE {where}", params)  # noqa: S608  # nosec B608
            return int(row["n"]) if row else 0
        rows = await tx.fetchall(f"DELETE FROM {table} WHERE {where} RETURNING 1 AS gone", params)  # noqa: S608  # nosec B608
        return len(rows)


# ---- Postgres --------------------------------------------------------------------------
def _pg(sql: str) -> str:
    if "%" in sql:
        raise ValueError("SQL must not contain a literal '%'")
    return sql.replace("?", "%s")


class _PgTx:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Params = ()) -> None:
        await self._conn.execute(_pg(sql), tuple(params))

    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        cursor = await self._conn.execute(_pg(sql), tuple(params))
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        cursor = await self._conn.execute(_pg(sql), tuple(params))
        return [dict(row) for row in await cursor.fetchall()]


class PostgresDatabase(_Shortcuts):
    """Over a psycopg pool whose connections use ``autocommit`` and ``dict_row``."""

    dialect = "postgres"

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_PgTx]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                yield _PgTx(conn)

    async def setup(self, statements: Sequence[str]) -> None:
        async with self.transaction() as tx:
            # Two workers starting together must not race on CREATE TABLE IF NOT EXISTS.
            await tx.execute("SELECT pg_advisory_xact_lock(7300601)")
            for statement in statements:
                await tx.execute(statement)


# ---- SQLite ------------------------------------------------------------------------------
async def _to_completion(awaitable: Any) -> Any:
    """Await ``awaitable`` to the end even if the caller is cancelled, then re-raise the cancel."""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.done():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


class _SqliteTx:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Params = ()) -> None:
        await self._conn.execute(sql, tuple(params))

    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        async with self._conn.execute(sql, tuple(params)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        async with self._conn.execute(sql, tuple(params)) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


class SqliteDatabase(_Shortcuts):
    """One aiosqlite connection in autocommit mode; transactions are serialised in-process
    and use ``BEGIN IMMEDIATE`` so another process writing the same file waits its turn."""

    dialect = "sqlite"

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._lock = asyncio.Lock()

    @classmethod
    async def open(cls, path: str) -> SqliteDatabase:
        import aiosqlite

        conn = await aiosqlite.connect(path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout = 5000")
        return cls(conn)

    async def aclose(self) -> None:
        await self._conn.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_SqliteTx]:
        # A cancelled request must never leave the shared connection inside a transaction
        # (every later call would fail). aiosqlite runs statements in order on its own thread,
        # and a cancelled ``await`` does not stop them, so BEGIN/COMMIT/ROLLBACK are always
        # awaited to completion and the ROLLBACK is queued after anything the body started.
        async with self._lock:
            try:
                # Inside the try: a cancel that arrives during BEGIN is raised after BEGIN ran.
                await _to_completion(self._conn.execute("BEGIN IMMEDIATE"))
                yield _SqliteTx(self._conn)
            except BaseException:
                if self._conn.in_transaction:
                    await _to_completion(self._conn.execute("ROLLBACK"))
                raise
            try:
                await _to_completion(self._conn.execute("COMMIT"))
            except BaseException:
                if self._conn.in_transaction:
                    await _to_completion(self._conn.execute("ROLLBACK"))
                raise

    async def setup(self, statements: Sequence[str]) -> None:
        async with self.transaction() as tx:
            for statement in statements:
                await tx.execute(statement)
