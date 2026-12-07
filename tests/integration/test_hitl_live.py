"""Live Checkpoint 6 checks: the review queue, audit trail and feedback on real Postgres, the
notification in the Mailpit dev mailbox, and a sensitive question held and released end to end.

Needs the Docker stack (``docker compose up -d``): Postgres on 127.0.0.1:5433 and Mailpit on
127.0.0.1:1025 (SMTP) / 127.0.0.1:8025 (API). Run with:  pytest -m integration
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.settings import Settings
from hr_assistant.feedback.service import FeedbackService
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.graph.builder import build_graph
from hr_assistant.guardrails.base import GuardResult
from hr_assistant.hitl.notifier import CompositeNotifier, EmailNotifier, MemoryNotifier, Notification
from hr_assistant.hitl.repository import ReviewRepository
from hr_assistant.hitl.service import ReviewService
from hr_assistant.memory.checkpointer import open_memory
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.services.chat_service import ChatService
from tests.graph_fakes import FakeAdapters

pytestmark = pytest.mark.integration

MAILPIT_API = "http://127.0.0.1:8025/api/v1"
HARASSMENT = "My manager keeps harassing me in meetings. What can I do?"


class _Allow:
    def input_guardrails(self, **_):
        return self

    def output_guard(self, **_):
        return self

    async def check(self, *args, **kwargs):
        return GuardResult.allow()


@pytest.fixture
async def postgres_env():
    settings = Settings(memory_backend="postgres", hitl_enabled=True)
    memory = await open_memory(settings)
    assert memory.backend == "postgres"
    repo = ReviewRepository(memory.database)
    await repo.setup()
    notifier = MemoryNotifier()
    reviews = ReviewService(repo, settings, notifier=CompositeNotifier([notifier]))
    chat = ChatService(
        build_graph(FakeAdapters(_Allow()), settings, checkpointer=memory.checkpointer),
        preferences=PreferenceStore(memory.store),
        budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
        reviews=reviews,
    )
    reviews.register_resumer("chat", chat.resume)
    feedback = FeedbackService(memory.database, chat)
    await feedback.setup()
    try:
        yield chat, reviews, repo, feedback, memory
    finally:
        await memory.aclose()


async def test_review_queue_audit_and_feedback_on_postgres(postgres_env):
    chat, reviews, repo, feedback, memory = postgres_env
    user = UserProfile(user_id=f"it-{uuid.uuid4().hex[:10]}", role="employee")
    pending = await chat.chat(HARASSMENT, user=user, request_id=f"it-{uuid.uuid4().hex[:12]}")
    assert pending.status == "pending_review"

    # Two reviewers at once: Postgres' conditional UPDATE lets exactly one decide.
    outcomes = await asyncio.gather(
        reviews.decide(pending.review_id, action="approve", actor="it-hr-1"),
        reviews.decide(pending.review_id, action="reject", actor="it-hr-2"),
        return_exceptions=True,
    )
    assert sum(not isinstance(o, BaseException) for o in outcomes) == 1, outcomes

    rows = await memory.database.fetchall(
        "SELECT action, actor FROM hitl_audit WHERE review_id = ? ORDER BY id", (pending.review_id,)
    )
    assert [r["action"] for r in rows][:2] == ["created", "notified"]
    assert sum(r["action"] in ("approve", "reject") for r in rows) == 1

    thread = await chat.get_thread(pending.thread_id, user=user)
    assert len(thread["messages"]) == 2 and thread["pending_review"] is False

    answer = await chat.chat(
        "How many leave days?", user=user, request_id="it-feedback-01", thread_id=pending.thread_id
    )
    record = await feedback.submit(
        user=user,
        thread_id=pending.thread_id,
        message_id=answer.message_id,
        rating=-1,
        reported=True,
        comment="integration test",
        request_id="it-feedback-02",
    )
    assert record.is_candidate
    assert any(c["feedback_id"] == record.id for c in await feedback.eval_candidates())
    await feedback.delete_thread(pending.thread_id, user=user)
    await chat.delete_thread(pending.thread_id, user=user)


async def test_overdue_escalation_on_postgres(postgres_env):
    chat, reviews, repo, _, memory = postgres_env
    from datetime import timedelta

    from hr_assistant.hitl.repository import utc_now

    user = UserProfile(user_id=f"it-{uuid.uuid4().hex[:10]}", role="employee")
    pending = await chat.chat(HARASSMENT, user=user, request_id=f"it-{uuid.uuid4().hex[:12]}")
    far_future = utc_now() + timedelta(minutes=reviews._settings.hitl_review_sla_minutes + 1)
    overdue = await reviews.escalate_overdue(far_future)
    assert pending.review_id in [r.id for r in overdue]
    assert (await repo.get(pending.review_id)).status == "escalated"
    await reviews.decide(pending.review_id, action="reject", actor="it-hr-1")
    await chat.delete_thread(pending.thread_id, user=user)


async def test_notification_reaches_the_mailpit_dev_mailbox():
    settings = Settings(
        smtp_host="127.0.0.1", smtp_port=1025, hitl_notify_email_to="hr-reviewers@example.com"
    )
    review_id = uuid.uuid4().hex
    await EmailNotifier(settings).notify(
        Notification(review_id, "chat", "sensitive", "2026-12-01T12:00:00.000000+00:00", "created")
    )
    async with httpx.AsyncClient(timeout=10) as http:
        found = []
        for _ in range(20):
            response = await http.get(f"{MAILPIT_API}/search", params={"query": review_id})
            found = response.json().get("messages", [])
            if found:
                break
            await asyncio.sleep(0.5)
    assert found, "notification not found in Mailpit"
    assert found[0]["To"][0]["Address"] == "hr-reviewers@example.com"
    assert "review needed: sensitive" in found[0]["Subject"]


async def test_concurrent_opens_of_one_pause_make_one_row_on_postgres(postgres_env):
    """Review R6: INSERT ... ON CONFLICT (interrupt_id) DO NOTHING is atomic on Postgres."""
    from hr_assistant.hitl.service import ReviewRequest

    _, reviews, repo, _, memory = postgres_env
    interrupt_id = f"it-{uuid.uuid4().hex}"
    request = ReviewRequest(
        kind="chat",
        reason="sensitive",
        thread_id="it-thread-0001",
        subject="thread:it-thread-0001",
        owner_id="it-user",
        interrupt_id=interrupt_id,
        question="q",
        draft="d",
        request_id="it-req",
    )
    first, second = await asyncio.gather(reviews.open(request), reviews.open(request))
    assert first.id == second.id
    rows = await memory.database.fetchall(
        "SELECT id FROM hitl_reviews WHERE interrupt_id = ?", (interrupt_id,)
    )
    assert len(rows) == 1
    await repo.cancel(first.id, actor="it", detail="integration test cleanup")
