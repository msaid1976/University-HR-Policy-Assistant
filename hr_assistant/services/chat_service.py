"""Runs the graph for a user and owns the conversation threads.

Thread rules:
* A new conversation gets a server-generated thread id. A client may only continue a
  thread id it was given: an unknown id is a 404, and a thread owned by someone else is a
  403 (Stage 11), the same for reading or deleting it. The owner is set once, at creation.
* Turns on the same thread run one at a time (per process), so two concurrent requests
  cannot interleave their checkpoints.

Human review (Stage 6):
* When a run pauses at ``human_review``, this service opens the HR review (idempotent on the
  interrupt id) and answers with a holding message and the review id.
* While a thread waits for HR, new turns on it are refused (409): a new run would silently
  discard the paused one. If opening the review failed earlier, the refusal retries it.
* :meth:`resume` is the review service's resumer for chat reviews: it checks the thread is
  still paused at that same interrupt, then resumes it with ``Command(resume=…)``.
* :meth:`escalate` runs the "pass my question to HR" turn after an "insufficient" answer.

Cost (Stage 7): every turn (chat, stream, escalation, release after an HR review) is metered.
The gateway adds each model call's cost to the turn opened for its request id, and the
``CostRecorder`` records the total per user and per day, including failed turns.

Privacy (Stage 9):
* Direct identifiers in the employee's question are masked before anything else sees it
  (``privacy/redaction.py``): models, search, the conversation, HR review and caches.
* Every thread is indexed by owner before its turn runs (``memory/threads.py``), for data
  requests and retention. Every turn writes one audit row, with a hash of the question.
* While a user's data is being deleted (:meth:`erasing`), their new turns, and every other
  write that names them (:meth:`turn`), are refused.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.coordination import RedisCoordinator, guarded
from hr_assistant.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
)
from hr_assistant.graph.state import TurnContext
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.observability import metrics
from hr_assistant.privacy.redaction import redact_identifiers
from hr_assistant.prompts.registry import DEFAULT_VERSION, PromptSet, load_version
from hr_assistant.services.chat.common import (
    DURABILITY,
    ERASE_WAIT_SECONDS,
    THREAD_READ_CONCURRENCY,
    ChatResult,
    ThreadListing,
    _message,
    _thread_title,
    logger,
    thread_subject,
)
from hr_assistant.services.chat.lifecycle import ThreadLifecycleMixin
from hr_assistant.services.chat.recording import RecordingMixin
from hr_assistant.services.chat.review import ReviewMixin

THREAD_LIST_LIMIT = 30

THREAD_SCAN_LIMIT = 150  # index entries read to fill the list past unusable ones


class ChatService(ReviewMixin, ThreadLifecycleMixin, RecordingMixin):
    def __init__(
        self,
        graph: Any,
        *,
        preferences: PreferenceStore,
        budget_factory: Any,
        reviews: Any = None,
        cost_recorder: Any = None,
        prompts: PromptSet | None = None,
        online_eval: Any = None,
        threads: Any = None,
        audit: Any = None,
        redact: Callable[[str], str] | None = redact_identifiers,
        blocked_log: Any = None,
        erase_wait_seconds: float = ERASE_WAIT_SECONDS,
        current_profile: Callable[[str], Awaitable[UserProfile | bool | None]] | None = None,
        coordinator: RedisCoordinator | None = None,
    ) -> None:
        self._coordinator = coordinator  # Stage 12: set when several instances run
        self._current_profile = current_profile  # Stage 11: the account as it is now
        self._threads = threads  # Stage 9: the thread index
        self._audit = audit  # Stage 9: the compliance audit log
        self._blocked = blocked_log
        self._redact = redact  # Stage 9: None turns identifier masking off
        self._erase_wait = erase_wait_seconds
        self._active: dict[str, int] = {}  # running turns per user
        self._idle: dict[str, asyncio.Event] = {}  # set when an erasing user's last turn ends
        self._erasing: set[str] = set()
        self._online_eval = online_eval  # Stage 8: samples answered turns for a groundedness check
        self._p = prompts or load_version(DEFAULT_VERSION)  # the selected prompt set (Stage 8)
        self._graph = graph
        self._preferences = preferences
        self._budget_factory = budget_factory
        self._reviews = reviews
        self._costs = cost_recorder
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    # ---- turns ---------------------------------------------------------------------
    async def chat(
        self, question: str, *, user: UserProfile, request_id: str, thread_id: str | None = None
    ) -> ChatResult:
        async with self.turn(user.user_id):
            existing = thread_id is not None
            thread_id, config, ctx = await self._prepare(question, user, request_id, thread_id)
            async with (
                self._metered(user.user_id, request_id, "chat", thread_id, ctx.question) as meter,
                self._lock(thread_id),
            ):
                if existing:  # it may have been deleted while this turn waited for the thread
                    await self._owned_state(thread_id, user)
                await self._refuse_if_paused(thread_id, request_id)
                await self._graph.ainvoke({}, config, context=ctx, durability=DURABILITY)
                state = await self._graph.aget_state(config)
                result = await self._finish(state, thread_id, request_id)
                meter["result"] = result
                return result

    async def stream(
        self, question: str, *, user: UserProfile, request_id: str, thread_id: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Progress events per graph step, then one ``final`` event with the checked answer.

        The answer text is only sent in the final event, after the groundedness check and the
        output guard have passed: streaming raw tokens would show unchecked text to the user.
        """
        async with self.turn(user.user_id):
            existing = thread_id is not None
            thread_id, config, ctx = await self._prepare(question, user, request_id, thread_id)
            async with (
                self._metered(user.user_id, request_id, "stream", thread_id, ctx.question) as meter,
                self._lock(thread_id),
            ):
                if existing:  # it may have been deleted while this turn waited for the thread
                    await self._owned_state(thread_id, user)
                await self._refuse_if_paused(thread_id, request_id)
                async for update in self._graph.astream(
                    {}, config, context=ctx, stream_mode="updates", durability=DURABILITY
                ):
                    for node, values in update.items():
                        if node.startswith("__"):  # "__interrupt__": the run paused for HR
                            continue
                        trace = (values or {}).get("trace") or []
                        yield {"event": "progress", "node": node, "step": trace[-1] if trace else node}
                state = await self._graph.aget_state(config)
                result = await self._finish(state, thread_id, request_id)
                meter["result"] = result
        yield {"event": "final", "result": result}

    # ---- threads ---------------------------------------------------------------------
    async def check_thread(self, thread_id: str, *, user: UserProfile) -> None:
        """Raise ``NotFoundError`` unless the thread exists and belongs to ``user``."""
        await self._owned_state(thread_id, user)

    async def check_not_waiting(
        self, thread_id: str, *, user: UserProfile, request_id: str, question: str
    ) -> None:
        """Raise ``ConflictError`` while the (already ownership-checked) thread waits for HR."""
        lock = self._lock(thread_id)
        if lock.locked():
            return  # something is working on the thread: the turn itself checks again
        # The check may repair a missing HR review, so it must not overlap a deletion.
        async with self.turn(user.user_id), lock:
            try:
                await self._refuse_if_paused(thread_id, request_id)
            except ConflictError:
                masked = self._redact(question) if self._redact else question
                async with self._metered(user.user_id, request_id, "stream", thread_id, masked):
                    raise  # a refused attempt is recorded like any other turn

    async def get_thread(
        self, thread_id: str, *, user: UserProfile, repair_request_id: str | None = None
    ) -> dict[str, Any]:
        """The caller's conversation. With ``repair_request_id``, a pause whose HR review could
        not be stored is retried first; ``review_missing`` says it still is not with HR."""
        state = await self._owned_state(thread_id, user)
        values = state.values
        paused = await self._waiting(state, thread_id)
        missing = False
        if repair_request_id is not None and state.interrupts and self._reviews is not None:
            missing = not await self._ensure_review(thread_id, user, repair_request_id)
        return {
            "thread_id": thread_id,
            "messages": [_message(message) for message in values.get("messages", [])],
            "summary": values.get("summary", ""),
            "pending_review": paused,
            # The question HR is looking at is not in the history until the run resumes.
            "pending_question": str(values.get("turn_question") or "") if paused else "",
            "review_missing": missing,
            # A thread waiting for HR cannot take a new turn, so nothing can be escalated.
            "escalation_available": not paused
            and bool(values.get("escalation_offer"))
            and self._reviews is not None,
        }

    async def list_threads(self, user: UserProfile, limit: int = THREAD_LIST_LIMIT) -> ThreadListing:
        """The caller's most recently used conversations, newest first.

        An indexed thread with nothing to show (its only turn failed) is left out, and older
        ones are read in its place. One that cannot be read is left out and the listing marked
        incomplete; if nothing can be shown because reads fail, the listing fails.
        """
        if self._threads is None:
            return ThreadListing()
        reading = asyncio.Semaphore(THREAD_READ_CONCURRENCY)
        failures: list[str] = []

        async def describe(entry: Any) -> dict[str, Any] | None:
            async with reading:
                try:
                    state = await self._owned_state(entry.thread_id, user)
                    waiting = await self._waiting(state, entry.thread_id)
                except (NotFoundError, AuthorizationError):
                    return None
                except Exception as exc:  # noqa: BLE001 - skip it, list the rest
                    logger.warning("thread list: a conversation could not be read: %s", type(exc).__name__)
                    failures.append(type(exc).__name__)
                    return None
            if not (state.values.get("messages") or waiting):
                return None
            return {
                "thread_id": entry.thread_id,
                "title": _thread_title(state.values),
                "updated_at": entry.updated_at,
                "pending_review": waiting,
            }

        found: dict[str, dict[str, Any]] = {}  # by id: paging may repeat a thread used meanwhile
        truncated = False
        for offset in range(0, THREAD_SCAN_LIMIT, limit):
            entries = await self._threads.recent_for_owner(user.user_id, limit, offset=offset)
            failed_before = len(failures)
            for item in await asyncio.gather(*map(describe, entries)):
                if item is not None:
                    found.setdefault(item["thread_id"], item)
            unreadable_page = entries and len(failures) - failed_before == len(entries)
            if len(found) >= limit or len(entries) < limit or unreadable_page:
                break
        else:
            truncated = True  # the scan limit was reached with older entries unread
        if failures and not found:
            raise DependencyUnavailableError(f"conversations unreadable: {failures[0]}")
        return ThreadListing(list(found.values())[:limit], incomplete=bool(failures) or truncated)

    # ---- helpers -------------------------------------------------------------------
    async def _prepare(
        self, question: str, user: UserProfile, request_id: str, thread_id: str | None
    ) -> tuple[str, dict[str, Any], TurnContext]:
        if thread_id is None:
            thread_id = uuid4().hex
        else:
            await self._owned_state(thread_id, user)
        if self._redact is not None:
            # Before anything else reads it: models, search, memory, HR review and caches.
            masked = self._redact(question)
            if masked != question:
                metrics.count("hr_pii_redactions")
                question = masked
        if self._threads is not None:
            # Indexed before the turn runs: no conversation exists that cannot be found.
            await self._threads.touch(thread_id, user.user_id)
        try:
            preferences = await self._preferences.get(user.user_id)
        except Exception as exc:  # noqa: BLE001 - preferences are optional
            logger.warning("preferences unavailable: %s", type(exc).__name__)
            preferences = {}
        ctx = TurnContext(
            question=question,
            request_id=request_id,
            user=user,
            budget=self._budget_factory(),
            preferences=preferences,
        )
        return thread_id, {"configurable": {"thread_id": thread_id}}, ctx

    async def _owned_state(self, thread_id: str, user: UserProfile) -> Any:
        state = await self._graph.aget_state({"configurable": {"thread_id": thread_id}})
        values = state.values if state else {}
        if not values or not values.get("owner_id"):  # unknown, or a document approval run
            raise NotFoundError("thread not found")
        if values["owner_id"] != user.user_id:
            raise AuthorizationError("thread owned by another user")
        return state

    async def _finish(self, state: Any, thread_id: str, request_id: str) -> ChatResult:
        if not state.interrupts:
            result = self._result(state.values, thread_id, escalation=self._reviews is not None)
            result.prompt_version = self._p.fingerprint
            return result
        review_id = await self._open_review(state, thread_id, request_id)
        values = state.values
        return ChatResult(
            answer=self._p.PENDING_REVIEW_ANSWER.format(reference=(review_id or "pending")[:8]),
            source_used="hr_review_pending",
            thread_id=thread_id,
            trace=list(values.get("trace") or []),
            status="pending_review",
            review_id=review_id,
            guard_verdicts=list(values.get("guard_verdicts") or []),
            prompt_version=self._p.fingerprint,
        )

    def _lock(self, thread_id: str) -> Any:
        lock = self._locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[thread_id] = lock
        return guarded(lock, self._coordinator, f"thread:{thread_id}")

    @staticmethod
    def _result(values: dict[str, Any], thread_id: str, *, escalation: bool = False) -> ChatResult:
        messages = values.get("messages") or []
        # A blocked turn is not saved: the last message is an earlier answer, so the refusal
        # has no id to rate and carries no escalation offer.
        blocked = bool(values.get("blocked"))
        saved = not blocked and messages and isinstance(messages[-1], AIMessage)
        message_id = messages[-1].id if saved else None
        cache = values.get("cache") or {}
        return ChatResult(
            answer=values.get("answer") or "",
            source_used=values.get("source_used") or "guardrails",
            thread_id=thread_id,
            trace=list(values.get("trace") or []),
            citations=list(values.get("citations") or []),
            grounded=bool(values.get("grounded")),
            docs=list(values.get("docs") or []),
            escalation_available=escalation and not blocked and bool(values.get("escalation_offer")),
            message_id=message_id,
            cached=cache.get("match") if cache.get("status") == "hit" else None,
            guard_verdicts=list(values.get("guard_verdicts") or []),
        )


__all__ = [
    "ChatResult",
    "ChatService",
    "THREAD_LIST_LIMIT",
    "THREAD_SCAN_LIMIT",
    "ThreadListing",
    "thread_subject",
]
