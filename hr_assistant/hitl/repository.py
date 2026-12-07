"""The HR review queue and its audit trail (Postgres in production, SQLite locally and in tests).

Rules enforced here, in SQL, so they hold across workers:
* One review per paused graph run: ``interrupt_id`` is unique, so a retried hand-off never
  creates a second review.
* A review is decided once: the decision is a conditional ``UPDATE … WHERE status IN
  ('pending', 'escalated')``. A second decision (or a race between two reviewers) finds no
  open row and is refused.
* Every state change writes an audit row in the same transaction. Audit details never hold
  the employee's question or the answer text.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from hr_assistant.core.exceptions import ConflictError, NotFoundError
from hr_assistant.memory.sql import Database, purge_rows

OPEN_STATUSES = ("pending", "escalated")
STATUSES = ("pending", "escalated", "resolved", "cancelled")
KINDS = ("chat", "document")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS hitl_reviews (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        subject TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        interrupt_id TEXT NOT NULL UNIQUE,
        question TEXT NOT NULL,
        draft TEXT NOT NULL,
        request_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        due_at TEXT NOT NULL,
        escalated_at TEXT,
        decided_at TEXT,
        decided_by TEXT,
        decision TEXT,
        final_answer TEXT,
        ticket_ref TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS hitl_reviews_status_due ON hitl_reviews (status, due_at)",
    "CREATE INDEX IF NOT EXISTS hitl_reviews_subject ON hitl_reviews (subject, status)",
    """CREATE TABLE IF NOT EXISTS hitl_audit (
        id TEXT PRIMARY KEY,
        review_id TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        detail TEXT NOT NULL,
        at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS hitl_audit_review ON hitl_audit (review_id, id)",
)


_AUDIT_SEQ = itertools.count()


def _audit_id() -> str:
    """Sorts in write order: wall-clock nanoseconds, then an in-process sequence (the clock
    can repeat a value on Windows), then randomness for uniqueness across workers."""
    return f"{time.time_ns():020d}-{next(_AUDIT_SEQ):012d}-{uuid4().hex[:8]}"


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    """Fixed-width UTC ISO text: sorts and compares correctly as a string in both databases."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


@dataclass
class Review:
    id: str
    kind: str
    reason: str
    status: str
    thread_id: str
    subject: str
    owner_id: str
    interrupt_id: str
    question: str
    draft: str
    request_id: str
    created_at: str
    due_at: str
    escalated_at: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    decision: str | None = None
    final_answer: str | None = None
    ticket_ref: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_COLUMNS = tuple(field.name for field in fields(Review))


def _review(row: dict[str, Any] | None) -> Review | None:
    return Review(**{name: row.get(name) for name in _COLUMNS}) if row else None


@dataclass(frozen=True)
class AuditEntry:
    id: str
    review_id: str
    actor: str
    action: str
    detail: str
    at: str


class ReviewRepository:
    def __init__(self, db: Database, *, prompt_version: str = "") -> None:
        self._db = db
        # Stage 8: every audit row names the prompt set in use (e.g. "v1:8b9328470df5").
        self._prompt_version = prompt_version

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    # ---- create -----------------------------------------------------------------
    async def create(self, review: Review, *, actor: str) -> tuple[Review, bool]:
        """Insert ``review`` unless its ``interrupt_id`` already has one. Returns (review, created)."""
        columns = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        async with self._db.transaction() as tx:
            # Atomic on both databases: two workers opening the same pause get one row.
            inserted = await tx.fetchone(
                f"INSERT INTO hitl_reviews ({columns}) VALUES ({marks}) "  # noqa: S608 - fixed columns  # nosec B608
                "ON CONFLICT (interrupt_id) DO NOTHING RETURNING id",
                [getattr(review, name) for name in _COLUMNS],
            )
            if inserted is None:
                existing = await tx.fetchone(
                    "SELECT * FROM hitl_reviews WHERE interrupt_id = ?", (review.interrupt_id,)
                )
                return _review(existing), False  # type: ignore[return-value]
            await self._audit(tx, review.id, actor, "created", f"kind={review.kind} reason={review.reason}")
        return review, True

    # ---- read -------------------------------------------------------------------
    async def get(self, review_id: str) -> Review | None:
        return _review(await self._db.fetchone("SELECT * FROM hitl_reviews WHERE id = ?", (review_id,)))

    async def list(self, statuses: tuple[str, ...] = OPEN_STATUSES, limit: int = 100) -> list[Review]:
        marks = ", ".join("?" for _ in statuses)
        rows = await self._db.fetchall(
            f"SELECT * FROM hitl_reviews WHERE status IN ({marks}) "  # noqa: S608 - placeholders only  # nosec B608
            "ORDER BY due_at, created_at LIMIT ?",
            [*statuses, limit],
        )
        return [_review(row) for row in rows]  # type: ignore[misc]

    async def open_for(self, *, subject: str) -> Review | None:
        row = await self._db.fetchone(
            "SELECT * FROM hitl_reviews WHERE subject = ? AND status IN ('pending', 'escalated') "
            "ORDER BY created_at DESC LIMIT 1",
            (subject,),
        )
        return _review(row)

    async def audit_trail(self, review_id: str) -> list[AuditEntry]:
        rows = await self._db.fetchall(
            "SELECT * FROM hitl_audit WHERE review_id = ? ORDER BY id", (review_id,)
        )
        return [AuditEntry(**row) for row in rows]

    # ---- decide -----------------------------------------------------------------
    async def claim(
        self, review_id: str, *, actor: str, decision: str, final_answer: str | None, detail: str
    ) -> tuple[Review, str]:
        """Mark an open review resolved; returns (review, previous status). Decided once only."""
        async with self._db.transaction() as tx:
            current = await tx.fetchone("SELECT status FROM hitl_reviews WHERE id = ?", (review_id,))
            if current is None:
                raise NotFoundError("review not found")
            row = await tx.fetchone(
                "UPDATE hitl_reviews SET status = 'resolved', decision = ?, decided_by = ?, "
                "decided_at = ?, final_answer = ? "
                "WHERE id = ? AND status IN ('pending', 'escalated') RETURNING *",
                (decision, actor, iso(utc_now()), final_answer, review_id),
            )
            if row is None:
                raise ConflictError(
                    "review already decided", public_message="This review is already decided."
                )
            await self._audit(tx, review_id, actor, decision, detail)
        return _review(row), current["status"]  # type: ignore[return-value]

    async def reopen(self, review_id: str, *, status: str, actor: str, detail: str) -> None:
        """Undo a claim whose resume failed, so the review can be decided again."""
        async with self._db.transaction() as tx:
            await tx.execute(
                "UPDATE hitl_reviews SET status = ?, decision = NULL, decided_by = NULL, "
                "decided_at = NULL, final_answer = NULL WHERE id = ? AND status = 'resolved'",
                (status, review_id),
            )
            await self._audit(tx, review_id, actor, "resume_failed", detail)

    async def cancel(self, review_id: str, *, actor: str, detail: str) -> None:
        async with self._db.transaction() as tx:
            await tx.execute("UPDATE hitl_reviews SET status = 'cancelled' WHERE id = ?", (review_id,))
            await self._audit(tx, review_id, actor, "cancelled", detail)

    async def escalate_overdue(self, now: datetime) -> list[Review]:
        """Mark pending reviews past their deadline as escalated (each once)."""
        async with self._db.transaction() as tx:
            rows = await tx.fetchall(
                "UPDATE hitl_reviews SET status = 'escalated', escalated_at = ? "
                "WHERE status = 'pending' AND due_at < ? RETURNING *",
                (iso(now), iso(now)),
            )
            for row in rows:
                await self._audit(tx, row["id"], "system", "escalated", "deadline passed")
        return [_review(row) for row in rows]  # type: ignore[misc]

    async def set_ticket(self, review_id: str, ticket_ref: str) -> None:
        await self._db.execute("UPDATE hitl_reviews SET ticket_ref = ? WHERE id = ?", (ticket_ref, review_id))

    async def audit(self, review_id: str, *, actor: str, action: str, detail: str = "") -> None:
        async with self._db.transaction() as tx:
            await self._audit(tx, review_id, actor, action, detail)

    # ---- privacy (Stage 9) -------------------------------------------------------
    async def for_owner(self, owner_id: str) -> list[Review]:
        rows = await self._db.fetchall(
            "SELECT * FROM hitl_reviews WHERE owner_id = ? ORDER BY created_at, id", (owner_id,)
        )
        return [_review(row) for row in rows]  # type: ignore[misc]

    async def delete_chat_reviews(self, owner_id: str) -> int:
        """Remove an employee's conversation reviews (question, draft, answer). The audit rows,
        which hold no text, stay."""
        async with self._db.transaction() as tx:
            rows = await tx.fetchall(
                "DELETE FROM hitl_reviews WHERE owner_id = ? AND kind = 'chat' RETURNING id", (owner_id,)
            )
        return len(rows)

    async def pseudonymise(self, user_id: str, pseudonym: str) -> int:
        """Replace the user id wherever a remaining row names them (uploader, reviewer, actor)."""
        changed = 0
        async with self._db.transaction() as tx:
            for statement in (
                "UPDATE hitl_reviews SET owner_id = ? WHERE owner_id = ? RETURNING id",
                "UPDATE hitl_reviews SET decided_by = ? WHERE decided_by = ? RETURNING id",
                "UPDATE hitl_audit SET actor = ? WHERE actor = ? RETURNING id",
            ):
                changed += len(await tx.fetchall(statement, (pseudonym, user_id)))
        return changed

    async def purge_closed_before(self, cutoff: datetime, *, dry_run: bool = False) -> int:
        """Retention: decided or cancelled reviews older than the cut-off. Open ones stay."""
        return await purge_rows(
            self._db,
            "hitl_reviews",
            "status IN ('resolved', 'cancelled') AND COALESCE(decided_at, created_at) < ?",
            (iso(cutoff),),
            dry_run=dry_run,
        )

    async def purge_audit_before(self, cutoff: datetime, *, dry_run: bool = False) -> int:
        return await purge_rows(self._db, "hitl_audit", "at < ?", (iso(cutoff),), dry_run=dry_run)

    async def _audit(self, tx: Any, review_id: str, actor: str, action: str, detail: str) -> None:
        if self._prompt_version:
            # The version in use when this row is written; a review's "created" row therefore names
            # the version that drafted the answer. The detail is shortened, never the version.
            suffix = f" prompt={self._prompt_version}"
            detail = f"{detail[: 200 - len(suffix)]}{suffix}".strip()
        await tx.execute(
            "INSERT INTO hitl_audit (id, review_id, actor, action, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
            (_audit_id(), review_id, actor, action, detail[:200], iso(utc_now())),
        )
