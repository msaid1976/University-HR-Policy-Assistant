"""An index of conversation threads: who owns each, and when it was last used (Stage 9).

The checkpointer holds the conversations, but it cannot be asked "which threads does this
user own?" or "which threads were idle for 90 days?" without reading every checkpoint. This
table answers both for data-subject requests and retention.

* A thread is registered **before** its turn runs, so every checkpointed thread is indexed.
  If the index cannot be written, the turn fails: an unindexed conversation could not be
  exported, deleted or expired.
* Threads saved before Stage 9 are added once by :meth:`ThreadRegistry.backfill`, which
  reads the checkpoints. Document-approval threads have no owner and are not indexed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.memory.sql import Database
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

BACKFILL_MARKER = "threads_backfilled"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS conversation_threads (
        thread_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS conversation_threads_owner ON conversation_threads (owner_id)",
    "CREATE INDEX IF NOT EXISTS conversation_threads_idle ON conversation_threads (updated_at)",
    "CREATE TABLE IF NOT EXISTS app_markers (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


@dataclass(frozen=True)
class ThreadEntry:
    thread_id: str
    owner_id: str
    created_at: str
    updated_at: str


class ThreadRegistry:
    def __init__(self, db: Database, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._db = db
        self._clock = clock

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    async def touch(self, thread_id: str, owner_id: str) -> None:
        """Register the thread, or note that it was just used. The owner never changes."""
        now = iso(self._clock())
        await self._db.execute(
            "INSERT INTO conversation_threads (thread_id, owner_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (thread_id) DO UPDATE SET updated_at = excluded.updated_at",
            (thread_id, owner_id, now, now),
        )

    async def for_owner(self, owner_id: str) -> list[ThreadEntry]:
        rows = await self._db.fetchall(
            "SELECT * FROM conversation_threads WHERE owner_id = ? ORDER BY created_at, thread_id",
            (owner_id,),
        )
        return [ThreadEntry(**row) for row in rows]

    async def recent_for_owner(self, owner_id: str, limit: int, *, offset: int = 0) -> list[ThreadEntry]:
        """The owner's most recently used threads, newest first (the UI's thread list)."""
        rows = await self._db.fetchall(
            "SELECT * FROM conversation_threads WHERE owner_id = ? "
            "ORDER BY updated_at DESC, thread_id LIMIT ? OFFSET ?",
            (owner_id, limit, offset),
        )
        return [ThreadEntry(**row) for row in rows]

    async def idle_since(self, cutoff: datetime) -> list[ThreadEntry]:
        rows = await self._db.fetchall(
            "SELECT * FROM conversation_threads WHERE updated_at < ? ORDER BY updated_at, thread_id",
            (iso(cutoff),),
        )
        return [ThreadEntry(**row) for row in rows]

    async def is_idle(self, thread_id: str, cutoff: datetime) -> bool:
        row = await self._db.fetchone(
            "SELECT thread_id FROM conversation_threads WHERE thread_id = ? AND updated_at < ?",
            (thread_id, iso(cutoff)),
        )
        return row is not None

    async def remove(self, thread_id: str, *, idle_before: datetime | None = None) -> None:
        """Drop the entry. With ``idle_before``, only while it is still idle: a turn that
        arrived during an expiry keeps its entry, so its conversation stays indexed."""
        if idle_before is None:
            await self._db.execute("DELETE FROM conversation_threads WHERE thread_id = ?", (thread_id,))
            return
        await self._db.execute(
            "DELETE FROM conversation_threads WHERE thread_id = ? AND updated_at < ?",
            (thread_id, iso(idle_before)),
        )

    async def backfill(self, checkpointer: Any, *, force: bool = False) -> int:
        """Index threads that exist only as checkpoints, and move an entry's last use forward
        if its checkpoints are newer. Runs once unless ``force``."""
        marker = await self._db.fetchone("SELECT value FROM app_markers WHERE name = ?", (BACKFILL_MARKER,))
        if marker is not None and not force:
            return 0
        found: dict[str, list[str]] = {}  # thread_id -> [owner, first seen, last seen]
        async for item in checkpointer.alist(None):
            thread_id = item.config["configurable"]["thread_id"]
            owner = (item.checkpoint.get("channel_values") or {}).get("owner_id")
            stamp = iso(datetime.fromisoformat(item.checkpoint["ts"]))
            seen = found.setdefault(thread_id, ["", stamp, stamp])
            seen[0] = seen[0] or str(owner or "")
            seen[1], seen[2] = min(seen[1], stamp), max(seen[2], stamp)
        added = 0
        for thread_id, (owner, first, last) in found.items():
            if not owner:
                continue
            row = await self._db.fetchone(
                "SELECT thread_id FROM conversation_threads WHERE thread_id = ?", (thread_id,)
            )
            await self._db.execute(
                "INSERT INTO conversation_threads (thread_id, owner_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (thread_id) DO UPDATE SET updated_at = "
                "excluded.updated_at WHERE excluded.updated_at > conversation_threads.updated_at",
                (thread_id, owner, first, last),
            )
            if row is None:
                added += 1
        await self._db.execute(
            "INSERT INTO app_markers (name, value) VALUES (?, ?) "
            "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
            (BACKFILL_MARKER, iso(self._clock())),
        )
        if added:
            logger.info("thread index: %d earlier conversations added", added)
        return added
