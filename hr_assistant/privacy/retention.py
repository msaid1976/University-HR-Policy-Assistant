"""Retention: delete data older than its period (``python -m hr_assistant.scripts.retention_job``).

| Data | Period (setting) | Measured from |
|---|---|---|
| Conversations (checkpoints) and their feedback | ``RETENTION_THREADS_DAYS`` | last turn |
| Feedback | ``RETENTION_FEEDBACK_DAYS`` | last update |
| HR reviews, decided or cancelled | ``RETENTION_REVIEWS_DAYS`` | decision (or creation) |
| Audit rows (``audit_log``, ``hitl_audit``) | ``RETENTION_AUDIT_DAYS`` | when written |
| Log files (``logs/YYYY-MM-DD/``) | ``RETENTION_LOGS_DAYS`` | folder date |
| Withdrawn or replaced policy versions | ``RETENTION_ARCHIVED_DOCUMENT_DAYS`` | withdrawal, or end date |
| Uploads never approved | ``RETENTION_PENDING_UPLOAD_DAYS`` | upload |
| Blocked questions | ``RETENTION_SECURITY_EVENTS_DAYS`` | when blocked |

Caches, cost counters and quota counters expire by their own TTLs.

Safety rules:

* A **dry run** (the default) counts and deletes nothing. The first run does add earlier
  conversations to the thread index, which retention needs to see them.
* A conversation waiting for an HR review is never deleted, however old.
* A published policy version that is still in force is never deleted.
* A withdrawn version or unapproved upload stored before Stage 9 has no date for it. Its
  effective date says nothing about when that happened, so it is not deleted: an applied run
  dates it today, and its period starts then.
* Only folders named as dates, directly inside the logs folder, are removed.
* Each category, conversation and document version runs on its own: one failure is reported
  and the others still run.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import anyio

from hr_assistant.core.settings import Settings
from hr_assistant.hitl.documents import document_subject
from hr_assistant.hitl.repository import utc_now
from hr_assistant.observability.audit import SYSTEM
from hr_assistant.observability.logger import get_logger
from hr_assistant.services.chat_service import thread_subject

logger = get_logger(__name__)

_DAY_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}")


class DocumentStore(Protocol):
    async def inventory(self) -> list[dict[str, Any]]: ...
    async def purge_version(self, doc_id: str, version: int) -> None: ...
    async def stamp_version(self, doc_id: str, version: int, field: str, when: datetime) -> None: ...


@dataclass
class RetentionReport:
    dry_run: bool
    threads: int = 0
    threads_waiting_for_review: int = 0
    feedback: int = 0
    reviews: int = 0
    review_audit_rows: int = 0
    audit_rows: int = 0
    blocked_questions: int = 0
    log_days: int = 0
    document_versions: int = 0
    undated_document_versions: int = 0  # no date to measure from: dated by an applied run
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class RetentionService:
    def __init__(
        self,
        settings: Settings,
        *,
        chat: Any,
        threads: Any,
        checkpointer: Any,
        reviews: Any,
        feedback: Any,
        audit: Any,
        documents: DocumentStore | None = None,
        blocked: Any = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._settings = settings
        self._chat = chat
        self._threads = threads
        self._checkpointer = checkpointer
        self._reviews = reviews  # the ReviewRepository
        self._feedback = feedback
        self._audit = audit
        self._documents = documents
        self._blocked = blocked
        self._clock = clock

    async def run(
        self, *, dry_run: bool = True, include_documents: bool = True, reindex: bool = False
    ) -> RetentionReport:
        """``reindex`` reads every checkpoint again to rebuild the thread index (after an upgrade
        during which an older version was still writing conversations)."""
        report = RetentionReport(dry_run=dry_run)
        self._reindex = reindex
        steps: list[tuple[str, Callable[[RetentionReport], Awaitable[None]]]] = [
            ("threads", self._expire_threads),
            ("feedback", self._expire_feedback),
            ("reviews", self._expire_reviews),
            ("audit", self._expire_audit),
            ("logs", self._expire_logs),
        ]
        if self._blocked is not None:
            steps.append(("blocked_questions", self._expire_blocked))
        if include_documents and self._documents is not None:
            steps.append(("documents", self._expire_documents))
        for name, step in steps:
            try:
                await step(report)
            except Exception as exc:  # noqa: BLE001 - reported; the other categories still run
                logger.error("retention step failed: step=%s error=%s", name, type(exc).__name__)
                report.errors.append(f"{name}: {type(exc).__name__}")
        counts = " ".join(  # numbers only (dry_run is a bool, so excluded by type)
            f"{key}={value}" for key, value in report.as_dict().items() if type(value) is int and value
        )
        logger.info("retention %s finished: %s", "dry run" if dry_run else "run", counts or "nothing due")
        if not dry_run:
            await self._audit.record_safely(
                "delete",
                actor=SYSTEM,
                subject="retention",
                outcome="failed" if report.errors else "completed",
                detail=counts,
            )
        return report

    def _cutoff(self, days: int) -> datetime:
        return self._clock() - timedelta(days=days)

    # ---- categories ------------------------------------------------------------------
    async def _expire_threads(self, report: RetentionReport) -> None:
        await self._threads.backfill(self._checkpointer, force=self._reindex)
        cutoff = self._cutoff(self._settings.retention_threads_days)
        feedback_cutoff = self._cutoff(self._settings.retention_feedback_days)
        failures: list[Exception] = []
        for entry in await self._threads.idle_since(cutoff):
            try:
                if await self._reviews.open_for(subject=thread_subject(entry.thread_id)):
                    report.threads_waiting_for_review += 1
                    continue
                if not report.dry_run:
                    if not await self._chat.purge_thread(entry.thread_id, idle_before=cutoff):
                        continue  # used again since the list was read
                report.threads += 1
                report.feedback += await self._feedback.purge_thread(
                    entry.thread_id,
                    dry_run=report.dry_run,
                    newer_than=feedback_cutoff if report.dry_run else None,
                )
            except Exception as exc:  # noqa: BLE001 - one conversation must not block the rest
                failures.append(exc)
        _report_failures(report, "threads", failures)

    async def _expire_feedback(self, report: RetentionReport) -> None:
        cutoff = self._cutoff(self._settings.retention_feedback_days)
        report.feedback += await self._feedback.purge_before(cutoff, dry_run=report.dry_run)

    async def _expire_reviews(self, report: RetentionReport) -> None:
        cutoff = self._cutoff(self._settings.retention_reviews_days)
        report.reviews = await self._reviews.purge_closed_before(cutoff, dry_run=report.dry_run)

    async def _expire_audit(self, report: RetentionReport) -> None:
        cutoff = self._cutoff(self._settings.retention_audit_days)
        report.review_audit_rows = await self._reviews.purge_audit_before(cutoff, dry_run=report.dry_run)
        report.audit_rows = await self._audit.purge_before(cutoff, dry_run=report.dry_run)

    async def _expire_blocked(self, report: RetentionReport) -> None:
        cutoff = self._cutoff(self._settings.retention_security_events_days)
        report.blocked_questions = await self._blocked.purge_before(cutoff, dry_run=report.dry_run)

    async def _expire_logs(self, report: RetentionReport) -> None:
        oldest_kept = self._cutoff(self._settings.retention_logs_days).date()
        report.log_days = await anyio.to_thread.run_sync(
            _remove_log_days, Path(self._settings.logs_dir), oldest_kept, report.dry_run
        )

    async def _expire_documents(self, report: RetentionReport) -> None:
        assert self._documents is not None
        today = self._clock().date()
        failures: list[Exception] = []
        for row in await self._documents.inventory():
            try:
                await self._expire_version(report, row, today)
            except Exception as exc:  # noqa: BLE001 - one version must not block the rest
                failures.append(exc)
        _report_failures(report, "documents", failures)

    async def _expire_version(self, report: RetentionReport, row: dict[str, Any], today: date) -> None:
        assert self._documents is not None
        doc_id, version = str(row["doc_id"]), int(row["version"])
        status = row.get("status")
        archived_before = today - timedelta(days=self._settings.retention_archived_document_days)
        if status == "published":
            ends = _day(row.get("effective_to"))
            expired = ends is not None and ends < archived_before  # replaced long ago
        elif status in ("archived", "pending"):
            # Measured from the withdrawal or the upload, never from the effective date.
            dated_by = "status_changed_at" if status == "archived" else "stored_at"
            since = _day(row.get(dated_by))
            if since is None:
                report.undated_document_versions += 1
                if not report.dry_run:
                    await self._documents.stamp_version(doc_id, version, dated_by, self._clock())
                return
            if status == "archived":
                expired = since < archived_before
            else:
                pending_before = today - timedelta(days=self._settings.retention_pending_upload_days)
                expired = since < pending_before
                subject = document_subject(doc_id, version)
                if expired and await self._reviews.open_for(subject=subject):
                    expired = False  # HR still has it to decide
        else:
            expired = False
        if not expired:
            return
        if not report.dry_run:
            await self._documents.purge_version(doc_id, version)
        report.document_versions += 1


def _report_failures(report: RetentionReport, category: str, failures: list[Exception]) -> None:
    if not failures:
        return
    kinds = ", ".join(sorted({type(exc).__name__ for exc in failures}))
    logger.error("retention: category=%s failed_items=%d errors=%s", category, len(failures), kinds)
    report.errors.append(f"{category}: {len(failures)} failed ({kinds})")


def _day(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _remove_log_days(logs_dir: Path, oldest_kept: date, dry_run: bool) -> int:
    """Blocking: remove ``logs/<date>/`` folders older than ``oldest_kept``; returns how many."""
    if not logs_dir.is_dir():
        return 0
    removed = 0
    for folder in sorted(logs_dir.iterdir()):
        if not _DAY_FOLDER.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        day = _day(folder.name)
        if day is None or day >= oldest_kept:
            continue
        if not dry_run:
            shutil.rmtree(folder)
        removed += 1
    return removed
