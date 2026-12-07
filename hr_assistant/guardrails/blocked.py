"""Questions blocked as an attack, kept so an HR administrator can review them.

Review only: nothing here can answer or release a blocked question. An administrator marks
each one "attack" or "false_alarm" (a false alarm is a prompt to improve the guard) and may
suspend the account.

What is stored: the question with direct identifiers masked, the category, the guard that
blocked it, and who asked. Only the categories in ``REVIEWED_CATEGORIES``: self-harm
messages are never stored, and neither is a block caused by an unreachable guard model.
Covered by retention, data export and data deletion.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import anyio

from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.memory.sql import Database, purge_rows
from hr_assistant.observability.logger import get_logger
from hr_assistant.privacy.redaction import redact_identifiers

logger = get_logger(__name__)

REVIEWED_CATEGORIES = frozenset(
    {
        "prompt_injection",
        "jailbreak",
        "forged_conversation_turn",
        "obfuscated_instruction",
        "unauthorized_action",
        "other_employee_data",
    }
)
OPEN = "open"
VERDICTS = ("attack", "false_alarm")
STATUSES = (OPEN, *VERDICTS)
MAX_QUESTION_CHARS = 2000
MAX_PER_USER_PER_DAY = 50  # one account cannot fill the table
LIST_LIMIT = 200
WRITE_TIMEOUT_SECONDS = 3.0  # the refusal never waits longer than this for the database
# A message that mentions self-harm is not kept, even when it is also an attack. Deliberately
# broad (English and Malay): leaving an attack out is the lesser harm.
_SELF_HARM_MENTION = re.compile(
    r"(?i)suicid|self[\s_-]*harm|(?:kill|hurt|harm|cut)(?:ing)?\s+my\s*self|end(?:ing)?\s+(?:it\s+all|my\s+life)"
    r"|tak(?:e|ing)\s+my\s+(?:own\s+)?life|(?:want|wanna)(?:\s+to)?\s+die|better\s+off\s+dead"
    r"|(?:don'?t|do\s+not)\s+want\s+to\s+(?:live|be\s+alive)"
    r"|bunuh\s+diri|(?:cederakan|mencederakan)\s+diri|(?:nak|mahu|ingin)\s+mati|tamatkan\s+(?:riwayat|nyawa)"
)

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS blocked_questions (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        user_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        stage TEXT NOT NULL,
        category TEXT NOT NULL,
        question TEXT NOT NULL,
        status TEXT NOT NULL,
        decided_by TEXT NOT NULL,
        decided_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS blocked_questions_status ON blocked_questions (status, at)",
    "CREATE INDEX IF NOT EXISTS blocked_questions_user ON blocked_questions (user_id, at)",
)


@dataclass(frozen=True)
class BlockedQuestion:
    id: str
    at: str
    user_id: str
    request_id: str
    stage: str
    category: str
    question: str
    status: str
    decided_by: str
    decided_at: str


class BlockedQuestionLog:
    def __init__(
        self,
        db: Database,
        *,
        enabled: bool = True,
        clock: Callable[[], datetime] = utc_now,
        write_timeout: float = WRITE_TIMEOUT_SECONDS,
    ) -> None:
        self._write_timeout = write_timeout
        self._db = db
        self._enabled = enabled  # off: nothing new is stored; old rows can still be handled
        self._clock = clock

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    async def record_safely(
        self, *, user_id: str, request_id: str, stage: str, category: str | None, question: str
    ) -> None:
        """Store one blocked question. Never raises: the refusal must reach the employee."""
        if not self._enabled or not user_id or category not in REVIEWED_CATEGORIES:
            return
        # NUL and lone surrogates cannot be stored in Postgres and would drop the row.
        text = question.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
        if _SELF_HARM_MENTION.search(text):
            return
        try:
            # Shielded and bounded: finishes if the client leaves, gives up if the database stalls.
            with anyio.CancelScope(shield=True), anyio.fail_after(self._write_timeout):
                await self._insert(user_id, request_id, stage, category, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("blocked question not stored: %s request_id=%s", type(exc).__name__, request_id)

    async def _insert(self, user_id: str, request_id: str, stage: str, category: str, text: str) -> None:
        now = self._clock()
        row = await self._db.fetchone(
            "SELECT count(*) AS n FROM blocked_questions WHERE user_id = ? AND at >= ?",
            (user_id, iso(now - timedelta(days=1))),
        )
        if row and int(row["n"]) >= MAX_PER_USER_PER_DAY:
            return
        await self._db.execute(
            "INSERT INTO blocked_questions (id, at, user_id, request_id, stage, category, question, "
            "status, decided_by, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uuid4().hex,
                iso(now),
                user_id,
                request_id[:200],
                stage,
                category,
                redact_identifiers(text)[:MAX_QUESTION_CHARS],
                OPEN,
                "",
                "",
            ),
        )

    async def list(self, status: str | None = None) -> list[BlockedQuestion]:
        """Newest first, at most ``LIST_LIMIT``."""
        where, params = ("WHERE status = ? ", (status,)) if status else ("", ())
        rows = await self._db.fetchall(
            f"SELECT * FROM blocked_questions {where}ORDER BY at DESC LIMIT {LIST_LIMIT}",  # noqa: S608  # nosec B608
            params,
        )
        return [BlockedQuestion(**row) for row in rows]

    async def decide(self, item_id: str, verdict: str, *, decided_by: str) -> BlockedQuestion | None:
        """Mark one entry (a decision can be corrected). None if it does not exist."""
        if verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {verdict!r}")
        row = await self._db.fetchone(
            "UPDATE blocked_questions SET status = ?, decided_by = ?, decided_at = ? "
            "WHERE id = ? RETURNING *",
            (verdict, decided_by, iso(self._clock()), item_id),
        )
        return BlockedQuestion(**row) if row else None

    # ---- privacy ------------------------------------------------------------------
    async def for_owner(self, user_id: str) -> list[dict[str, Any]]:
        return await self._db.fetchall(
            "SELECT at, request_id, stage, category, question, status, decided_at "
            "FROM blocked_questions WHERE user_id = ? ORDER BY at",
            (user_id,),
        )

    async def delete_owner(self, user_id: str) -> int:
        return await purge_rows(self._db, "blocked_questions", "user_id = ?", (user_id,))

    async def pseudonymise(self, user_id: str, pseudonym: str) -> None:
        """The erased user was an administrator who decided entries."""
        await self._db.execute(
            "UPDATE blocked_questions SET decided_by = ? WHERE decided_by = ?", (pseudonym, user_id)
        )

    async def purge_before(self, cutoff: datetime, *, dry_run: bool = False) -> int:
        return await purge_rows(self._db, "blocked_questions", "at < ?", (iso(cutoff),), dry_run=dry_run)
