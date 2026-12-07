"""Deleting conversations: by their owner, retention and erasure."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

import anyio
from langchain_core.messages import AIMessage

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.coordination import POLL_SECONDS
from hr_assistant.core.exceptions import (
    ConflictError,
)
from hr_assistant.services.chat.common import _erasing_conflict, logger, thread_subject


class ThreadLifecycleMixin:
    """Deleting conversations: by their owner, retention and erasure."""

    async def answer_cache_entry(self, thread_id: str, message_id: str, *, user: UserProfile) -> str | None:
        """The answer cache entry an answer came from or was stored in (internal; never sent out)."""
        state = await self._owned_state(thread_id, user)
        for message in state.values.get("messages", []):
            if message.id == message_id and isinstance(message, AIMessage):
                return (message.additional_kwargs or {}).get("cache_entry") or None
        return None

    async def delete_thread(self, thread_id: str, *, user: UserProfile) -> None:
        async with self.turn(user.user_id):
            await self._owned_state(thread_id, user)
            async with self._lock(thread_id):
                await self._graph.checkpointer.adelete_thread(thread_id)
                if self._reviews is not None:
                    await self._reviews.cancel_open(thread_subject(thread_id), detail="conversation deleted")
                if self._threads is not None:
                    await self._threads.remove(thread_id)
            if self._audit is not None:
                await self._audit.record_safely(
                    "delete", actor=user.user_id, subject=thread_subject(thread_id), outcome="deleted"
                )
        logger.info("conversation thread deleted by its owner")

    # ---- privacy (Stage 9) ----------------------------------------------------------
    async def purge_thread(self, thread_id: str, *, idle_before: datetime | None = None) -> bool:
        """Delete a conversation's checkpoints and its index entry (data deletion, retention).

        With ``idle_before``, nothing happens if the thread was used since; returns whether it
        was deleted. The index entry goes last, so a failed delete can be repeated."""
        async with self._lock(thread_id):
            if idle_before is not None and self._threads is not None:
                if not await self._threads.is_idle(thread_id, idle_before):
                    return False
            await self._graph.checkpointer.adelete_thread(thread_id)
            if self._threads is not None:
                await self._threads.remove(thread_id, idle_before=idle_before)
        return True

    @asynccontextmanager
    async def erasing(self, user_id: str) -> AsyncIterator[None]:
        """Refuse the user's new turns and wait for the running ones, for the length of the
        block. Per process: Stage 12 needs a shared lock for several workers."""
        if user_id in self._erasing:
            raise ConflictError(
                "deletion already running", public_message="A deletion of your data is already running."
            )
        shared = self._coordinator
        self._erasing.add(user_id)
        claimed = False
        alive = None
        try:
            if shared is not None:
                claimed = await shared.claim(f"erasing:{user_id}")
                if not claimed:
                    raise ConflictError(
                        "deletion already running",
                        public_message="A deletion of your data is already running.",
                    )
                # Renewed from now until the block ends, however long the deletion takes.
                alive = shared.kept_alive(lambda: shared.refresh(f"erasing:{user_id}"))
                await alive.__aenter__()
            if self._active.get(user_id):
                idle = self._idle[user_id] = asyncio.Event()
                with anyio.move_on_after(self._erase_wait):
                    await idle.wait()
                if self._active.get(user_id):
                    raise ConflictError(
                        "turns still running",
                        public_message="A request of yours is still running. Try again in a minute.",
                    )
            if shared is not None:  # turns running on other instances
                with anyio.move_on_after(self._erase_wait):
                    # A counter in Redis: there is no event to await across instances.
                    while await shared.count(f"turns:{user_id}"):  # noqa: ASYNC110
                        await asyncio.sleep(POLL_SECONDS)
                if await shared.count(f"turns:{user_id}"):
                    raise ConflictError(
                        "turns still running",
                        public_message="A request of yours is still running. Try again in a minute.",
                    )
            yield
        finally:
            self._erasing.discard(user_id)
            self._idle.pop(user_id, None)
            if alive is not None:
                await alive.__aexit__(None, None, None)
            if claimed:
                with anyio.CancelScope(shield=True):
                    await shared.unclaim(f"erasing:{user_id}")

    @asynccontextmanager
    async def turn(self, user_id: str) -> AsyncIterator[None]:
        """Run something that writes data naming ``user_id``: refused while their data is being
        deleted, and a deletion waits for it to end. Chat turns, HR releases, feedback,
        thread deletion, uploads, review decisions and exports all run inside it."""
        if user_id in self._erasing:
            raise _erasing_conflict()
        self._active[user_id] = self._active.get(user_id, 0) + 1
        shared, entered = self._coordinator, False
        try:
            if shared is not None:
                # Counted first, then the flag is read: a deletion that starts in between
                # sees this turn, or this turn sees the deletion.
                await shared.enter(f"turns:{user_id}")
                entered = True
                if await shared.flagged(f"erasing:{user_id}"):
                    raise _erasing_conflict()
            yield
        finally:
            if entered:
                try:
                    with anyio.CancelScope(shield=True):
                        await shared.leave(f"turns:{user_id}")
                except Exception as exc:  # noqa: BLE001 - the count expires; local state must not stick
                    logger.warning("turn not uncounted across instances: %s", type(exc).__name__)
            self._active[user_id] -= 1
            if not self._active[user_id]:
                del self._active[user_id]
                if user_id in self._idle:
                    self._idle[user_id].set()
