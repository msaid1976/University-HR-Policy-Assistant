"""Data-subject requests: export my data, and delete my data (PDPA / GDPR).

``GET /api/privacy/me/export`` and ``DELETE /api/privacy/me`` call this for the current user
(the signed-in one).

**Export** returns what the app holds about the user: preferences, every conversation
(including turns already folded into a summary), HR reviews of their questions, feedback,
audit events and daily usage. An HR review's answer is included only if it was released into
the conversation: drafts still held for HR, or blocked by the output guard, are left out, as
are the names of the HR staff who decided a review (their personal data).

**Delete** removes, in this order:

1. their HR reviews (first, so a pending HR decision cannot resume a conversation);
2. for each conversation: cached answers it used, cached question vectors, its checkpoints;
3. feedback, preferences, per-user cost counters and token-quota counters;
4. then replaces the user id in what must remain (audit rows, documents they uploaded or
   reviews they decided) with a random pseudonym.

New turns of that user are refused while it runs. Every step can be repeated: if one fails,
the request reports an error and running it again finishes the job.

The token-quota counters (a security control, 24 hours) are deleted at most once in 24 hours,
so repeating the request cannot be used to reset the daily limit
(``DailyUserQuota.forget_once``).

Not covered, and listed in the response: copies held by vendors (see
your privacy impact assessment), database backups, and log files, which hold no names or questions
and expire by retention.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

# State fields that hold the employee's question text (their vectors are in the embedding cache).
QUESTION_FIELDS = ("standalone_question", "query", "turn_question", "escalation_offer", "route_hint")
REMAINS = [
    "Audit records, with your user id replaced by a random pseudonym and no question hashes.",
    "Copies held by the model, search, gateway and monitoring providers, under their own "
    "retention periods (see the privacy notice).",
    "Database backups, until they expire.",
    "Log files without names or question text, until log retention removes them.",
]


@dataclass
class ErasureReport:
    conversations: int = 0
    reviews: int = 0
    feedback: int = 0
    preferences: int = 0
    cached_answers: int = 0
    cost_days: int = 0
    blocked_questions: int = 0
    quota_counters_cleared: bool = False
    records_pseudonymised: int = 0
    remains: list[str] = field(default_factory=lambda: list(REMAINS))

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Conversation:
    messages: list[dict[str, str]] = field(default_factory=list)
    summary: str = ""
    questions: set[str] = field(default_factory=set)
    cache_entries: set[str] = field(default_factory=set)


class DataSubjectService:
    def __init__(
        self,
        *,
        chat: Any,
        threads: Any,
        checkpointer: Any,
        store: Any,
        reviews: Any,
        feedback: Any,
        audit: Any,
        answer_cache: Any = None,
        embedder: Any = None,
        costs: Any = None,
        quota: Any = None,
        blocked: Any = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._chat = chat
        self._threads = threads
        self._checkpointer = checkpointer
        self._store = store
        self._reviews = reviews  # the ReviewRepository
        self._feedback = feedback
        self._audit = audit
        self._answer_cache = answer_cache
        self._embedder = embedder
        self._costs = costs
        self._quota = quota
        self._blocked = blocked
        self._clock = clock

    # ---- export --------------------------------------------------------------------
    async def export(self, user: UserProfile, *, request_id: str) -> dict[str, Any]:
        # Counted as a turn: refused while the user's data is being deleted, and a deletion
        # waits for it, so no row naming the user is written after they were erased.
        async with self._chat.turn(user.user_id):
            return await self._export(user, request_id=request_id)

    async def _export(self, user: UserProfile, *, request_id: str) -> dict[str, Any]:
        # Recorded first: personal data is never handed out unrecorded.
        await self._audit.record(
            "privacy_request", actor=user.user_id, subject="export", request_id=request_id, outcome="started"
        )
        await self._threads.backfill(self._checkpointer)
        conversations = []
        released: dict[str, set[str]] = {}  # thread_id -> the answers the employee received
        for entry in await self._threads.for_owner(user.user_id):
            conversation = await self._read(entry.thread_id)
            released[entry.thread_id] = {
                m["content"] for m in conversation.messages if m["role"] == "assistant"
            }
            conversations.append(
                {
                    "thread_id": entry.thread_id,
                    "created_at": entry.created_at,
                    "last_used_at": entry.updated_at,
                    "summary": conversation.summary,
                    "messages": conversation.messages,
                }
            )
        reviews = [
            {
                **{
                    name: getattr(review, name)
                    for name in (
                        "id",
                        "kind",
                        "reason",
                        "status",
                        "question",
                        "created_at",
                        "decided_at",
                        "decision",
                    )
                },
                # The review row holds the decided text before the output guard has run, and
                # keeps it if the release is blocked: export it only if it reached the employee.
                "final_answer": review.final_answer
                if review.final_answer in released.get(review.thread_id, set())
                else None,
            }
            for review in await self._reviews.for_owner(user.user_id)
        ]
        audit = [
            {
                "at": row.at,
                "event": row.event,
                "subject": row.subject,
                "outcome": row.outcome,
                "request_id": row.request_id,
            }
            for row in await self._audit.for_actor(user.user_id)
        ]
        return {
            "generated_at": iso(self._clock()),
            "profile": user.model_dump(),
            "preferences": {item.key: item.value for item in await self._preference_items(user.user_id)},
            "conversations": conversations,
            "hr_reviews": reviews,
            "feedback": await self._feedback.for_owner(user.user_id),
            "blocked_questions": await self._blocked.for_owner(user.user_id)
            if self._blocked is not None
            else [],
            "audit_events": audit,
            "usage": await self._costs.user_usage(user.user_id) if self._costs is not None else [],
        }

    # ---- delete --------------------------------------------------------------------
    async def erase(self, user: UserProfile, *, request_id: str) -> ErasureReport:
        user_id = user.user_id
        # Recorded first (and fails the request if it cannot be): no unrecorded deletion.
        await self._audit.record(
            "privacy_request", actor=user_id, subject="erase", request_id=request_id, outcome="started"
        )
        async with self._chat.erasing(user_id):
            try:
                report, pseudonym = await self._erase(user_id)
            except BaseException:  # also a request deadline: the failure is still recorded
                await self._audit.record_safely(
                    "privacy_request",
                    actor=user_id,
                    subject="erase",
                    request_id=request_id,
                    outcome="failed",
                )
                raise
        await self._audit.record_safely(
            "privacy_request",
            actor=pseudonym,
            subject="erase",
            request_id=request_id,
            outcome="completed",
        )
        logger.info("delete-my-data request completed request_id=%s", request_id)
        return report

    async def _erase(self, user_id: str) -> tuple[ErasureReport, str]:
        report = ErasureReport()
        # Every checkpoint is read again: a conversation missing from the index (written by an
        # older version during an upgrade) must not survive a deletion.
        await self._threads.backfill(self._checkpointer, force=True)
        report.reviews = await self._reviews.delete_chat_reviews(user_id)
        for entry in await self._threads.for_owner(user_id):
            conversation = await self._read(entry.thread_id)
            if self._answer_cache is not None:
                for key in sorted(conversation.cache_entries):
                    await self._answer_cache.forget(key)
                    report.cached_answers += 1
            forget = getattr(self._embedder, "forget_queries", None)
            if forget is not None:
                await forget(sorted(conversation.questions))
            await self._chat.purge_thread(entry.thread_id)
            report.conversations += 1
        report.feedback = await self._feedback.delete_owner(user_id)
        if self._blocked is not None:
            report.blocked_questions = await self._blocked.delete_owner(user_id)
        for item in await self._preference_items(user_id):
            await self._store.adelete(item.namespace, item.key)
            report.preferences += 1
        if self._costs is not None:
            report.cost_days = await self._costs.forget_user(user_id)
        if self._quota is not None:
            if await self._quota.forget_once(user_id):
                report.quota_counters_cleared = True
                report.remains.append(
                    "A marker holding a keyed hash of your user id, for 24 hours, so deletion "
                    "cannot be used to reset the daily token limit."
                )
            else:
                report.remains.append(
                    "Today's token-quota counter: already deleted once in the last 24 hours; it "
                    "expires within 24 hours."
                )
        pseudonym = self._audit.new_pseudonym()
        report.records_pseudonymised = await self._reviews.pseudonymise(user_id, pseudonym)
        if self._blocked is not None:
            await self._blocked.pseudonymise(user_id, pseudonym)
        _, rows = await self._audit.pseudonymise(user_id, pseudonym)
        report.records_pseudonymised += rows
        return report, pseudonym

    # ---- helpers -------------------------------------------------------------------
    async def _preference_items(self, user_id: str) -> list[Any]:
        return list(await self._store.asearch(("users", user_id), limit=1000))

    async def _read(self, thread_id: str) -> _Conversation:
        """Everything saved for a thread, from **all** its checkpoints: turns that were folded
        into the summary are gone from the latest state but not from earlier ones."""
        config = {"configurable": {"thread_id": thread_id}}
        snapshots = [item.checkpoint async for item in self._checkpointer.alist(config)]
        conversation = _Conversation()
        seen: set[str] = set()
        for checkpoint in reversed(snapshots):  # oldest first
            values = checkpoint.get("channel_values") or {}
            conversation.summary = values.get("summary") or conversation.summary
            for name in QUESTION_FIELDS:
                if isinstance(values.get(name), str) and values[name]:
                    conversation.questions.add(values[name])
            cache = values.get("cache") or {}
            if cache.get("entry"):
                conversation.cache_entries.add(cache["entry"])
            for message in values.get("messages") or []:
                entry = (getattr(message, "additional_kwargs", None) or {}).get("cache_entry")
                if entry:
                    conversation.cache_entries.add(entry)
                if message.id in seen:
                    continue
                seen.add(message.id)
                role = "user" if message.type == "human" else "assistant"
                conversation.messages.append({"role": role, "content": str(message.content)})
                if role == "user":
                    conversation.questions.add(str(message.content))
        return conversation
