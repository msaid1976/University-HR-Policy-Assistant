"""Human review: escalation, holding an answer and resuming it."""

from __future__ import annotations

from typing import Any

from langgraph.types import Command

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
)
from hr_assistant.graph.state import TurnContext
from hr_assistant.hitl.service import ReviewRequest, StaleReviewError, paused_checkpoint
from hr_assistant.retrieval.access_filter import ATTRIBUTES
from hr_assistant.services.chat.common import DURABILITY, ChatResult, _paused, logger, thread_subject


class ReviewMixin:
    """Human review: escalation, holding an answer and resuming it."""

    async def escalate(self, thread_id: str, *, user: UserProfile, request_id: str) -> ChatResult:
        """The employee accepts passing their last unanswered question to HR."""
        if self._reviews is None:
            raise ConflictError("human review is off", public_message="HR escalation is not available.")
        await self._owned_state(thread_id, user)
        async with self.turn(user.user_id):
            _, config, ctx = await self._prepare(self._p.ESCALATION_QUESTION, user, request_id, thread_id)
            ctx.escalate = True
            async with (
                self._metered(user.user_id, request_id, "escalation", thread_id, ctx.question) as meter,
                self._lock(thread_id),
            ):
                await self._owned_state(thread_id, user)
                await self._refuse_if_paused(thread_id, request_id)
                state = await self._graph.aget_state(config)
                if not (state.values or {}).get("escalation_offer"):
                    raise ConflictError(
                        "nothing to escalate",
                        public_message="There is no unanswered question to pass to HR.",
                    )
                await self._graph.ainvoke({}, config, context=ctx, durability=DURABILITY)
                state = await self._graph.aget_state(config)
                meter["result"] = await self._finish(state, thread_id, request_id)
                return meter["result"]

    async def resume(self, review: Any, decision: dict[str, Any]) -> str | None:
        """Resume the run paused for ``review`` (the review service's resumer for chats)."""
        config = {"configurable": {"thread_id": review.thread_id}}
        async with self._lock(review.thread_id):
            paused = await paused_checkpoint(self._graph, config, review.interrupt_id)
            if paused is None:
                raise StaleReviewError("thread is not paused at this review")
            config, values = paused.config, paused.values
            await self._check_access_unchanged(values, decision)
            ctx = TurnContext(
                question=values.get("turn_question") or "",
                request_id=f"review-{review.id[:16]}",
                user=UserProfile(**values["user_ctx"]),
                budget=self._budget_factory(),
            )
            async with (
                self.turn(ctx.user_id),
                self._metered(ctx.user_id, ctx.request_id, "review_release", review.thread_id) as meter,
            ):
                if self._threads is not None:
                    # HR's answer is new activity: retention must not expire the conversation
                    # before the employee has had its full period to read it.
                    await self._threads.touch(review.thread_id, ctx.user_id)
                await self._graph.ainvoke(
                    Command(resume=decision), config, context=ctx, durability=DURABILITY
                )
                after = await self._graph.aget_state({"configurable": {"thread_id": review.thread_id}})
                if after.interrupts or after.next:
                    raise RuntimeError("the resumed run did not finish")
                meter["result"] = self._result(after.values, review.thread_id)
                meter["result"].prompt_version = self._p.fingerprint
        logger.info("conversation resumed after HR review review_id=%s", review.id)
        verdicts = [v for v in after.values.get("guard_verdicts") or [] if v.get("stage") == "output"]
        if verdicts and verdicts[-1].get("verdict") == "block":
            return "release_blocked"
        return None

    async def _check_access_unchanged(self, values: dict[str, Any], decision: dict[str, Any]) -> None:
        """The draft was built from the documents the employee could see when they asked. If
        their access has changed since (or their account was deactivated), it must not be
        released as it is: neither approved, nor "edited" without changing it."""
        action = decision.get("action")
        if action not in ("approve", "edit") or self._current_profile is None:
            return
        draft = str((values.get("review") or {}).get("draft") or "").strip()
        if action == "edit" and (not draft or str(decision.get("answer") or "").strip() != draft):
            return
        asked = UserProfile(**values["user_ctx"])
        now = await self._current_profile(asked.user_id)
        if now is None:  # no account behind this id
            return
        if now is False or any(getattr(now, name) != getattr(asked, name) for name in ATTRIBUTES):
            raise ConflictError(
                "access changed since the question",
                public_message=(
                    "This employee's access changed after they asked. Write a new answer or reject it."
                ),
            )

    async def _ensure_review(self, thread_id: str, user: UserProfile, request_id: str) -> bool:
        """False only if the paused run has no HR review and one could not be opened now."""
        try:
            if await self._reviews.open_for(thread_subject(thread_id)):
                return True
            lock = self._lock(thread_id)
            if lock.locked():
                return True  # a release or deletion is working on it
            # Under the lock and with the state read again: a thread deleted or erased in the
            # meantime must not put its question back in front of HR.
            async with self.turn(user.user_id), lock:
                state = await self._owned_state(thread_id, user)
                if state.interrupts:
                    await self._open_review(state, thread_id, request_id)
                return True
        except (NotFoundError, AuthorizationError):
            raise
        except Exception as exc:  # noqa: BLE001 - the conversation is still shown
            logger.warning("HR review could not be restored: %s", type(exc).__name__)
            return False

    async def _waiting(self, state: Any, thread_id: str) -> bool:
        """Whether the thread waits for HR: paused, or a release that failed partway and
        left its review open."""
        if state.interrupts:
            return True
        if not state.next or self._reviews is None:
            return False
        return bool(await self._reviews.open_for(thread_subject(thread_id)))

    async def _refuse_if_paused(self, thread_id: str, request_id: str) -> None:
        state = await self._graph.aget_state({"configurable": {"thread_id": thread_id}})
        if state and state.interrupts:
            # Repairs a pause whose review could not be stored earlier (idempotent).
            await self._open_review(state, thread_id, request_id)
            raise _paused()
        # Also waiting: a resume that failed partway. The latest state is then the failed
        # continuation of a pause (not the pause), and its review is, or is about to be,
        # reopened. (A failed ordinary turn has no paused parent: a new turn replaces it.)
        if state and state.next and state.parent_config:
            parent = await self._graph.aget_state(state.parent_config)
            if parent and parent.interrupts:
                raise _paused()
        if self._reviews is not None and await self._reviews.open_for(thread_subject(thread_id)):
            raise _paused()

    async def _open_review(self, state: Any, thread_id: str, request_id: str) -> str | None:
        if self._reviews is None:
            logger.error("a run paused for HR review but no review service is configured")
            return None
        pause = state.interrupts[0]
        payload = pause.value if isinstance(pause.value, dict) else {}
        review = await self._reviews.open(
            ReviewRequest(
                kind="chat",
                reason=str(payload.get("reason") or "unknown"),
                thread_id=thread_id,
                subject=thread_subject(thread_id),
                owner_id=str(state.values.get("owner_id") or ""),
                interrupt_id=pause.id,
                question=str(payload.get("question") or ""),
                draft=str(payload.get("draft") or ""),
                request_id=request_id,
            )
        )
        return review.id
