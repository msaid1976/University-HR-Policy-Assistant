"""The HR review workflow: open a review for a paused graph run, decide it, resume the run.

* :meth:`ReviewService.open` is called when a graph run pauses at ``interrupt()``. It stores
  the review (deadline = now + ``HITL_REVIEW_SLA_MINUTES``), then notifies reviewers and
  opens a ticket. Notification or ticketing failures are audited, never raised.
* :meth:`ReviewService.decide` claims the review (once only), then resumes the paused run
  with ``Command(resume=…)`` through the resumer registered for the review's kind. If the
  resume fails, the claim is undone so the review can be decided again. If the paused run
  no longer exists (the employee deleted the conversation), the review is cancelled.
* :meth:`ReviewService.escalate_overdue` marks reviews past their deadline as escalated
  and notifies again. :meth:`run_sla_loop` runs it periodically in the app.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import anyio

from hr_assistant.core.exceptions import (
    ConflictError,
    DependencyUnavailableError,
    InvalidRequestError,
    NotFoundError,
)
from hr_assistant.core.settings import Settings
from hr_assistant.hitl.notifier import Notification
from hr_assistant.hitl.repository import AuditEntry, Review, ReviewRepository, iso, utc_now
from hr_assistant.hitl.ticketing import NoopTicketing
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

ACTIONS = ("approve", "edit", "reject")
MAX_ANSWER_CHARS = 4000

# Returns None, or "release_blocked" when the output guard refused the reviewed answer.
Resumer = Callable[[Review, dict[str, Any]], Awaitable[str | None]]


async def _done() -> None:
    return None


class StaleReviewError(Exception):
    """The paused run behind a review no longer exists or is no longer waiting."""


async def paused_checkpoint(graph: Any, config: dict[str, Any], interrupt_id: str) -> Any:
    """The checkpoint of ``graph`` paused at ``interrupt_id``, or None (stale).

    Normally the thread's latest state. After a resume that failed partway (the output guard
    or Qdrant was unreachable), LangGraph has saved the failed continuation on top of the
    pause; a retry then resumes from the pause itself (a fork), so a different decision is
    never mixed with the failed one. Anything else (a finished run, a deleted thread) is stale.
    """
    state = await graph.aget_state(config)
    if not state or not state.values:
        return None
    if any(item.id == interrupt_id for item in state.interrupts):
        return state
    if state.next and not state.interrupts and state.parent_config:
        parent = await graph.aget_state(state.parent_config)
        if parent and any(item.id == interrupt_id for item in parent.interrupts):
            return parent
    return None


@dataclass(frozen=True)
class ReviewRequest:
    """What a paused graph run hands over to the review queue."""

    kind: str
    reason: str
    thread_id: str
    subject: str
    owner_id: str
    interrupt_id: str
    question: str
    draft: str
    request_id: str


class ReviewService:
    def __init__(
        self,
        repository: ReviewRepository,
        settings: Settings,
        *,
        notifier: Any,
        ticketing: Any = None,
        notify_in_background: bool = False,
        audit: Any = None,
    ) -> None:
        self._audit = audit  # Stage 9: the compliance audit log
        self._repo = repository
        self._settings = settings
        self._notifier = notifier
        self._ticketing = ticketing or NoopTicketing()
        self._resumers: dict[str, Resumer] = {}
        # In the app, notifications and tickets are sent after the employee's response, so a
        # slow mail server or webhook never delays (or cancels) the chat turn.
        self._background = notify_in_background
        self._tasks: set[asyncio.Task[None]] = set()

    def register_resumer(self, kind: str, resumer: Resumer) -> None:
        self._resumers[kind] = resumer

    # ---- open ------------------------------------------------------------------------
    async def open(self, request: ReviewRequest) -> Review:
        now = utc_now()
        review = Review(
            id=uuid4().hex,
            kind=request.kind,
            reason=request.reason,
            status="pending",
            thread_id=request.thread_id,
            subject=request.subject,
            owner_id=request.owner_id,
            interrupt_id=request.interrupt_id,
            question=request.question,
            draft=request.draft,
            request_id=request.request_id,
            created_at=iso(now),
            due_at=iso(now + timedelta(minutes=self._settings.hitl_review_sla_minutes)),
        )
        review, created = await self._repo.create(review, actor="system")
        if created:
            logger.info(
                "HR review opened review_id=%s kind=%s reason=%s request_id=%s",
                review.id,
                review.kind,
                review.reason,
                review.request_id,
            )
            await self._schedule(self._announce(review, "created"))
        return review

    def _schedule(self, work: Any) -> Any:
        if not self._background:
            return work
        task = asyncio.create_task(work, name="hitl-announce")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return _done()

    async def drain(self, grace_seconds: float = 15.0) -> None:
        """Wait for pending notifications (shutdown, tests); cancel any still running after the grace."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()

    async def _announce(self, review: Review, event: str) -> None:
        note = Notification(review.id, review.kind, review.reason, review.due_at, event)
        try:
            failed = await self._notifier.notify(note)
        except Exception as exc:  # noqa: BLE001 - a notifier must never fail the caller
            failed = [type(exc).__name__]
        channels = len(getattr(self._notifier, "notifiers", []) or [])
        action = "notify_failed" if failed or channels == 0 else "notified"
        detail = f"event={event} channels={channels}" + (f" failed={','.join(failed)}" if failed else "")
        await self._safe_audit(review.id, action, detail)
        if event != "created":
            return
        try:
            ref = await self._ticketing.create(review_id=review.id, kind=review.kind, reason=review.reason)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ticketing failed: %s review_id=%s", type(exc).__name__, review.id)
            await self._safe_audit(review.id, "ticket_failed", type(exc).__name__)
            return
        if ref:
            await self._repo.set_ticket(review.id, str(ref)[:200])
            await self._safe_audit(review.id, "ticket_created", f"backend={self._ticketing.name}")

    async def _safe_audit(self, review_id: str, action: str, detail: str) -> None:
        try:
            await self._repo.audit(review_id, actor="system", action=action, detail=detail)
        except Exception as exc:  # noqa: BLE001
            logger.error("audit write failed: %s review_id=%s", type(exc).__name__, review_id)

    # ---- read ------------------------------------------------------------------------
    async def get(self, review_id: str) -> Review:
        review = await self._repo.get(review_id)
        if review is None:
            raise NotFoundError("review not found")
        return review

    async def list(self, statuses: tuple[str, ...]) -> list[Review]:
        return await self._repo.list(statuses)

    async def open_for(self, subject: str) -> Review | None:
        return await self._repo.open_for(subject=subject)

    async def cancel_open(self, subject: str, *, detail: str) -> None:
        """Cancel the open review for ``subject`` (for example, the conversation was deleted)."""
        review = await self._repo.open_for(subject=subject)
        if review is not None:
            await self._repo.cancel(review.id, actor="system", detail=detail)

    async def audit_trail(self, review_id: str) -> list[AuditEntry]:
        await self.get(review_id)
        return await self._repo.audit_trail(review_id)

    # ---- decide ----------------------------------------------------------------------
    async def decide(self, review_id: str, *, action: str, actor: str, answer: str | None = None) -> Review:
        if action not in ACTIONS:
            raise InvalidRequestError("unknown review action")
        review = await self.get(review_id)
        if not review.is_open:
            raise ConflictError("review already decided", public_message="This review is already decided.")
        final = self._final_answer(review, action, answer)
        claimed, previous = await self._repo.claim(
            review_id,
            actor=actor,
            decision=action,
            final_answer=final,
            detail=f"answer_chars={len(final or '')}",
        )
        resumer = self._resumers.get(review.kind)
        try:
            if resumer is None:
                raise RuntimeError(f"no resumer for review kind {review.kind}")
            outcome = await resumer(claimed, {"action": action, "answer": final, "review_id": review_id})
        except StaleReviewError as exc:
            with anyio.CancelScope(shield=True):
                await self._repo.cancel(review_id, actor="system", detail="paused run no longer exists")
            raise ConflictError(
                "paused run is gone",
                public_message="What this review was about no longer exists or was withdrawn.",
            ) from exc
        except BaseException as exc:
            # Also on cancellation (a request deadline, a client gone): an undone claim is what
            # lets the review be decided again; otherwise the thread would wait forever.
            logger.warning("review resume failed: %s review_id=%s", type(exc).__name__, review_id)
            with anyio.CancelScope(shield=True):
                await self._repo.reopen(review_id, status=previous, actor="system", detail=type(exc).__name__)
            if not isinstance(exc, Exception) or isinstance(
                exc, ConflictError | NotFoundError | InvalidRequestError
            ):
                raise
            raise DependencyUnavailableError("review resume failed") from exc
        if outcome == "release_blocked":
            # The output guard refused the reviewed answer: the employee got the safety refusal.
            logger.warning("reviewed answer blocked by the output guard review_id=%s", review_id)
            await self._safe_audit(review_id, "release_blocked", "employee received the safety refusal")
        if self._audit is not None:
            await self._audit.record_safely(
                "review",
                actor=actor,
                subject=f"review:{review_id}",
                request_id=review.request_id,
                outcome=outcome or action,
                detail=f"kind={review.kind} action={action}",
            )
        logger.info("HR review decided review_id=%s action=%s", review_id, action)
        return claimed

    @staticmethod
    def _final_answer(review: Review, action: str, answer: str | None) -> str | None:
        if action == "reject":
            return None
        if review.kind == "document":
            if action == "edit":
                raise InvalidRequestError(
                    "documents cannot be edited",
                    public_message="A document can only be approved or rejected.",
                )
            return None
        if action == "approve":
            if not review.draft.strip():
                raise InvalidRequestError(
                    "no draft to approve",
                    public_message="There is no draft answer to approve. Write an answer with 'edit'.",
                )
            return review.draft
        text = (answer or "").strip()
        if not text or len(text) > MAX_ANSWER_CHARS:
            raise InvalidRequestError(
                "invalid edited answer",
                public_message=f"The answer must be 1 to {MAX_ANSWER_CHARS} characters.",
            )
        return text

    # ---- deadline ----------------------------------------------------------------------
    async def escalate_overdue(self, now: datetime | None = None) -> list[Review]:
        overdue = await self._repo.escalate_overdue(now or utc_now())
        for review in overdue:
            logger.warning("HR review overdue review_id=%s kind=%s", review.id, review.kind)
            await self._schedule(self._announce(review, "overdue"))
        return overdue

    async def run_sla_loop(self) -> None:
        """Check for overdue reviews every ``HITL_SLA_CHECK_SECONDS`` until cancelled."""
        while True:
            try:
                await self.escalate_overdue()
            except Exception as exc:  # noqa: BLE001 - keep checking
                logger.warning("overdue review check failed: %s", type(exc).__name__)
            await asyncio.sleep(self._settings.hitl_sla_check_seconds)
