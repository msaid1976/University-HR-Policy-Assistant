"""Employee feedback on answers (👍/👎 and "report wrong answer") and eval-dataset candidates.

* Feedback is given on one assistant message of the caller's own conversation (the same
  404 rule as reading the thread). One row per (owner, thread, message): giving feedback
  again updates it.
* A 👎 or a report makes the turn an **eval candidate**: its question and answer are copied
  into the row when the feedback is given, so the candidate survives later history trimming.
  Candidates are only exported for a person to review; nothing is added to the eval dataset
  automatically.
* Deleting a conversation deletes its feedback rows too.
* Stage 9: identifiers in the comment are masked; rows are exported and deleted with the
  user's data, and expire after ``RETENTION_FEEDBACK_DAYS``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.exceptions import InvalidRequestError, NotFoundError
from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.memory.sql import Database, purge_rows
from hr_assistant.observability.logger import get_logger
from hr_assistant.privacy.redaction import redact_identifiers

logger = get_logger(__name__)

MAX_COMMENT_CHARS = 1000

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS feedback (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        rating INTEGER NOT NULL,
        reported INTEGER NOT NULL,
        comment TEXT NOT NULL,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        request_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (owner_id, thread_id, message_id)
    )""",
    "CREATE INDEX IF NOT EXISTS feedback_candidates ON feedback (rating, reported, updated_at)",
)


@dataclass(frozen=True)
class FeedbackRecord:
    id: str
    thread_id: str
    message_id: str
    rating: int  # -1, 0 (report only) or 1
    reported: bool

    @property
    def is_candidate(self) -> bool:
        return self.rating < 0 or self.reported


class FeedbackService:
    def __init__(
        self,
        db: Database,
        chat_service: Any,
        answer_cache: Any = None,
        redact: Callable[[str], str] | None = redact_identifiers,
    ) -> None:
        self._redact = redact  # Stage 9: identifiers are masked in the comment before it is stored
        self._db = db
        self._chat = chat_service
        self._answer_cache = answer_cache  # Stage 7: a 👎 or report evicts the cached answer

    async def _evict_cached_answer(self, user: UserProfile, thread_id: str, message_id: str) -> None:
        """The answer was reported wrong: no one else gets it from the cache (fails open)."""
        if self._answer_cache is None:
            return
        try:
            entry = await self._chat.answer_cache_entry(thread_id, message_id, user=user)
            if entry:
                await self._answer_cache.evict(entry)
        except Exception as exc:  # noqa: BLE001 - the feedback is stored; eviction is best effort
            logger.warning("cached answer not evicted: %s", type(exc).__name__)

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    async def submit(
        self,
        *,
        user: UserProfile,
        thread_id: str,
        message_id: str,
        rating: int,
        reported: bool,
        comment: str,
        request_id: str,
    ) -> FeedbackRecord:
        if rating not in (-1, 0, 1):
            raise InvalidRequestError("rating must be -1, 0 or 1")
        if rating == 0 and not reported:
            raise InvalidRequestError(
                "empty feedback", public_message="Choose a rating or report the answer."
            )
        comment = (comment or "").strip()
        if len(comment) > MAX_COMMENT_CHARS:
            raise InvalidRequestError("comment too long")
        if self._redact is not None:
            comment = self._redact(comment)
        # Counted as a turn: refused while the user's data is being deleted, and a deletion
        # waits for it, so no row is written after the user was erased.
        async with self._chat.turn(user.user_id):
            thread = await self._chat.get_thread(thread_id, user=user)  # 404 unless the caller owns it
            messages = thread["messages"]
            position = next((i for i, m in enumerate(messages) if m["id"] == message_id), None)
            if position is None or messages[position]["role"] != "assistant":
                raise NotFoundError("message not found in thread")
            question = next((m["content"] for m in reversed(messages[:position]) if m["role"] == "user"), "")
            answer = messages[position]["content"]
            now = iso(utc_now())
            async with self._db.transaction() as tx:
                await tx.execute(
                    "INSERT INTO feedback (id, owner_id, thread_id, message_id, rating, reported, comment, "
                    "question, answer, request_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (owner_id, thread_id, message_id) DO UPDATE SET "
                    "rating = excluded.rating, "
                    # A report stays, with its comment, when the answer is rated afterwards.
                    "reported = CASE WHEN feedback.reported = 1 THEN 1 ELSE excluded.reported END, "
                    "comment = CASE WHEN excluded.comment = '' "
                    "THEN feedback.comment ELSE excluded.comment END, "
                    "request_id = excluded.request_id, updated_at = excluded.updated_at",
                    (
                        uuid4().hex,
                        user.user_id,
                        thread_id,
                        message_id,
                        rating,
                        int(reported),
                        comment,
                        question,
                        answer,
                        request_id,
                        now,
                        now,
                    ),
                )
                row = await tx.fetchone(
                    "SELECT id, thread_id, message_id, rating, reported FROM feedback "
                    "WHERE owner_id = ? AND thread_id = ? AND message_id = ?",
                    (user.user_id, thread_id, message_id),
                )
            assert row is not None
            record = FeedbackRecord(
                row["id"], row["thread_id"], row["message_id"], int(row["rating"]), bool(row["reported"])
            )
            logger.info(
                "feedback stored rating=%s reported=%s candidate=%s request_id=%s",
                record.rating,
                record.reported,
                record.is_candidate,
                request_id,
            )
            if record.is_candidate:
                await self._evict_cached_answer(user, thread_id, message_id)
            return record

    async def eval_candidates(self, limit: int = 500) -> list[dict[str, Any]]:
        """👎 or reported answers, newest first, in the eval dataset's shape plus context."""
        rows = await self._db.fetchall(
            "SELECT id, question, answer, rating, reported, comment, updated_at FROM feedback "
            "WHERE rating < 0 OR reported = 1 ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        )
        return [
            {
                "feedback_id": row["id"],
                "inputs": {"question": row["question"]},
                "assistant_answer": row["answer"],
                "rating": int(row["rating"]),
                "reported": bool(row["reported"]),
                "comment": row["comment"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def delete_thread(self, thread_id: str, *, user: UserProfile) -> None:
        await self._db.execute(
            "DELETE FROM feedback WHERE owner_id = ? AND thread_id = ?", (user.user_id, thread_id)
        )

    # ---- privacy (Stage 9) -------------------------------------------------------------
    async def for_owner(self, owner_id: str) -> list[dict[str, Any]]:
        return await self._db.fetchall(
            "SELECT thread_id, message_id, rating, reported, comment, question, answer, created_at, "
            "updated_at FROM feedback WHERE owner_id = ? ORDER BY created_at, id",
            (owner_id,),
        )

    async def delete_owner(self, owner_id: str) -> int:
        return await purge_rows(self._db, "feedback", "owner_id = ?", (owner_id,))

    async def purge_thread(
        self, thread_id: str, *, dry_run: bool = False, newer_than: datetime | None = None
    ) -> int:
        """Delete (or count) a conversation's feedback; ``newer_than`` limits it to rows that
        the age rule would not already remove, so a dry run does not count a row twice."""
        where, params = "thread_id = ?", [thread_id]
        if newer_than is not None:
            where, params = where + " AND updated_at >= ?", [thread_id, iso(newer_than)]
        return await purge_rows(self._db, "feedback", where, params, dry_run=dry_run)

    async def purge_before(self, cutoff: datetime, *, dry_run: bool = False) -> int:
        return await purge_rows(self._db, "feedback", "updated_at < ?", (iso(cutoff),), dry_run=dry_run)
