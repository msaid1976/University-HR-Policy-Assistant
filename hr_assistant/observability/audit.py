"""The compliance audit log: who did what, when, and how it ended. No question or answer text.

Ported from Code B's ``app/services/audit.py`` (a SQLite table of raw questions, the answer
source and the trace). Changes, by Plan decision or for safety:

* The question is **never stored**: only a keyed hash of it (HMAC under a key derived from
  ``GATEWAY_USER_HASH_KEY``), so the same question can be recognised but not read, and a
  guessed question cannot be confirmed by someone who only has the database.
* Postgres or SQLite through the app's SQL layer, async, with the acting user, the subject,
  the request id and the outcome.

**Bounded.** :meth:`AuditService.record_safely` finishes its write even if the request is
being cancelled (for at most ``WRITE_TIMEOUT_SECONDS``), and counts every row it could not
write. Refused callers are unauthenticated and could fill the table, so at most
``AUTH_FAIL_ROWS_PER_MINUTE`` ``auth_fail`` rows are stored per minute and process; the rest
are only counted (``hr_audit_rows_throttled``).

**Append-only.** The service only inserts and reads. Two privileged changes exist, each used
by one privacy job and nothing else:

* :meth:`AuditService.pseudonymise` (a delete-my-data request): the user's rows keep their
  event, time and outcome, but the user id becomes a random pseudonym that cannot be turned
  back into the user, and question hashes are blanked.
* :meth:`AuditService.purge_before` (retention): rows older than the audit retention period.

The database does not enforce this yet: Stage 12 gives the app a database role without
``UPDATE`` or ``DELETE`` on this table, and a separate one for the privacy jobs.
"""

from __future__ import annotations

import itertools
import json
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

import anyio

from hr_assistant.cache.keys import keyed_hash, normalize
from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.memory.sql import Database, purge_rows
from hr_assistant.observability import metrics
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

EVENTS = (
    "chat",
    "refuse",
    "escalate",
    "review",
    "ingest",
    "publish",
    "delete",
    "auth_fail",
    "privacy_request",
    "login",
    "user_admin",
)
SYSTEM = "system"  # the app itself (retention, scripts)
UNIDENTIFIED = "unidentified"  # refused before the caller was identified
ERASED_PREFIX = "erased:"
MAX_FIELD = 200
MAX_TRACE_STEPS = 40
WRITE_TIMEOUT_SECONDS = 5.0
AUTH_FAIL_ROWS_PER_MINUTE = 30

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS audit_log (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        event TEXT NOT NULL,
        actor TEXT NOT NULL,
        subject TEXT NOT NULL,
        request_id TEXT NOT NULL,
        outcome TEXT NOT NULL,
        question_hash TEXT NOT NULL,
        detail TEXT NOT NULL,
        trace TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS audit_log_actor ON audit_log (actor, id)",
    "CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log (at)",
    "CREATE INDEX IF NOT EXISTS audit_log_event ON audit_log (event, at)",
)

_SEQUENCE = itertools.count()


def _entry_id() -> str:
    """Sorts in write order (see ``hitl/repository.py::_audit_id``)."""
    return f"{time.time_ns():020d}-{next(_SEQUENCE):012d}-{uuid4().hex[:8]}"


@dataclass(frozen=True)
class AuditRecord:
    id: str
    at: str
    event: str
    actor: str
    subject: str
    request_id: str
    outcome: str
    question_hash: str
    detail: str
    trace: list[str]


class AuditService:
    def __init__(
        self,
        db: Database,
        *,
        secret: bytes = b"",
        write_timeout: float = WRITE_TIMEOUT_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db = db
        self._secret = secret
        self._write_timeout = write_timeout
        self._monotonic = monotonic
        self._window_start = float("-inf")  # the current minute of auth_fail rows
        self._window_rows = 0

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    def question_hash(self, question: str) -> str:
        return keyed_hash(normalize(question), self._secret) if question else ""

    # ---- append -------------------------------------------------------------------
    async def record(
        self,
        event: str,
        *,
        actor: str,
        subject: str = "",
        request_id: str = "",
        outcome: str = "",
        question: str = "",
        detail: str = "",
        trace: Sequence[str] = (),
    ) -> None:
        """Append one row. Raises on a database failure: use it where the action must not
        happen unrecorded (privacy requests)."""
        if event not in EVENTS:
            raise ValueError(f"unknown audit event {event!r}")
        steps = [str(step)[:MAX_FIELD] for step in list(trace)[:MAX_TRACE_STEPS]]
        await self._db.execute(
            "INSERT INTO audit_log (id, at, event, actor, subject, request_id, outcome, question_hash, "
            "detail, trace) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _entry_id(),
                iso(utc_now()),
                event,
                actor[:MAX_FIELD],
                subject[:MAX_FIELD],
                request_id[:MAX_FIELD],
                outcome[:MAX_FIELD],
                self.question_hash(question),
                detail[:MAX_FIELD],
                json.dumps(steps),
            ),
        )

    async def record_safely(self, event: str, **fields: Any) -> None:
        """Append one row; a failure is logged and counted, never raised: an employee's
        answer or an HR decision is not lost because the audit database had a problem.

        The write is shielded from the caller's cancellation, so a request that reaches its
        deadline here still records what already happened and is not undone by the audit."""
        if event == "auth_fail" and not self._room_for_auth_failure():
            metrics.count("hr_audit_rows_throttled", event=event)
            return
        try:
            with anyio.CancelScope(shield=True), anyio.fail_after(self._write_timeout):
                await self.record(event, **fields)
        except Exception as exc:  # noqa: BLE001 - reported by the metric and the log
            logger.error("audit write failed: event=%s error=%s", event, type(exc).__name__)
            metrics.count("hr_audit_write_failures", event=event)

    def _room_for_auth_failure(self) -> bool:
        now = self._monotonic()
        if now - self._window_start >= 60:
            self._window_start, self._window_rows = now, 0
        self._window_rows += 1
        if self._window_rows == AUTH_FAIL_ROWS_PER_MINUTE + 1:
            logger.warning("many refused callers: further auth_fail rows this minute are only counted")
        return self._window_rows <= AUTH_FAIL_ROWS_PER_MINUTE

    # ---- read ---------------------------------------------------------------------
    async def for_actor(self, actor: str) -> list[AuditRecord]:
        """Every row of one actor (a data export must not be cut short)."""
        rows = await self._db.fetchall("SELECT * FROM audit_log WHERE actor = ? ORDER BY id", (actor,))
        return [_record(row) for row in rows]

    async def recent(self, limit: int = 100) -> list[AuditRecord]:
        rows = await self._db.fetchall("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [_record(row) for row in rows]

    # ---- the two privileged changes -----------------------------------------------
    @staticmethod
    def new_pseudonym() -> str:
        return ERASED_PREFIX + secrets.token_hex(12)

    async def pseudonymise(self, user_id: str, pseudonym: str = "") -> tuple[str, int]:
        """Replace ``user_id`` with a random pseudonym; returns (pseudonym, rows changed)."""
        pseudonym = pseudonym or self.new_pseudonym()
        async with self._db.transaction() as tx:
            rows = await tx.fetchall(
                "UPDATE audit_log SET actor = ?, question_hash = '' WHERE actor = ? RETURNING id",
                (pseudonym, user_id),
            )
            # Rows about the account (password changes, role changes) name it as their subject:
            # left alone, they would link the pseudonym straight back to the person.
            await tx.execute(
                "UPDATE audit_log SET subject = ? WHERE subject = ?",
                (f"user:{pseudonym}", f"user:{user_id}"),
            )
        return pseudonym, len(rows)

    async def purge_before(self, cutoff: datetime, *, dry_run: bool = False) -> int:
        return await purge_rows(self._db, "audit_log", "at < ?", (iso(cutoff),), dry_run=dry_run)


def _record(row: dict[str, Any]) -> AuditRecord:
    values = {name: row.get(name) for name in AuditRecord.__dataclass_fields__ if name != "trace"}
    try:
        trace = list(json.loads(row.get("trace") or "[]"))
    except ValueError:
        trace = []
    return AuditRecord(**values, trace=trace)  # type: ignore[arg-type]
