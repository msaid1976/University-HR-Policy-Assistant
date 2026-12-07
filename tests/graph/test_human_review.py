"""Stage 6, Checkpoint 6: interrupt -> approve / edit / reject resume correctly, for every trigger.

The real graph, chat service, review service and review queue (SQLite in memory, the same SQL
as Postgres) run; only the model and retrieval I/O are scripted.
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DependencyUnavailableError,
    InvalidRequestError,
    NotFoundError,
)
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.graph import prompts
from hr_assistant.graph.builder import build_graph
from hr_assistant.guardrails import REFUSAL_MESSAGE
from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.hitl.notifier import CompositeNotifier, MemoryNotifier
from hr_assistant.hitl.repository import ReviewRepository
from hr_assistant.hitl.service import ReviewService
from hr_assistant.memory.sql import SqliteDatabase
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.services.chat_service import ChatService
from tests.graph_fakes import FakeAdapters

USER = UserProfile(user_id="dev-user", role="employee")
OTHER = UserProfile(user_id="someone-else", role="employee")
HARASSMENT = "My manager keeps harassing me in meetings. What can I do?"


class _Guard:
    def __init__(self) -> None:
        self.result = GuardResult.allow()
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def check(self, text, **kwargs):
        self.calls.append(text)
        if self.error:
            raise self.error
        return self.result


class _Guards:
    def __init__(self) -> None:
        self.input, self.output = _Guard(), _Guard()

    def input_guardrails(self, **_):
        return self.input

    def output_guard(self, **_):
        return self.output


class Env:
    def __init__(self, service, reviews, repo, adapters, guards, notifier):
        self.service, self.reviews, self.repo = service, reviews, repo
        self.adapters, self.guards, self.notifier = adapters, guards, notifier

    async def ask(self, question, thread_id=None, user=USER):
        return await self.service.chat(question, user=user, request_id="req-12345678", thread_id=thread_id)

    async def messages(self, thread_id, user=USER):
        return [
            (m["role"], m["content"])
            for m in (await self.service.get_thread(thread_id, user=user))["messages"]
        ]

    async def actions(self, review_id):
        return [entry.action for entry in await self.repo.audit_trail(review_id)]


@pytest.fixture
async def env(make_settings):
    databases = []

    async def _make(**overrides):
        settings = make_settings(**overrides)
        guards = _Guards()
        adapters = FakeAdapters(guards)
        db = await SqliteDatabase.open(":memory:")
        databases.append(db)
        repo = ReviewRepository(db)
        await repo.setup()
        notifier = MemoryNotifier()
        reviews = ReviewService(repo, settings, notifier=CompositeNotifier([notifier]))
        graph = build_graph(adapters, settings, checkpointer=InMemorySaver())
        service = ChatService(
            graph,
            preferences=PreferenceStore(InMemoryStore()),
            budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
            reviews=reviews if settings.hitl_enabled else None,
        )
        reviews.register_resumer("chat", service.resume)
        return Env(service, reviews, repo, adapters, guards, notifier)

    yield _make
    for db in databases:
        await db.aclose()


# ---- sensitive cases --------------------------------------------------------------------------
async def test_sensitive_question_pauses_then_approve_releases_the_draft(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    assert result.status == "pending_review" and result.review_id
    assert result.answer == prompts.PENDING_REVIEW_ANSWER.format(reference=result.review_id[:8])
    assert e.adapters.answer not in result.answer  # the draft is not shown before HR decides
    assert await e.messages(result.thread_id) == []  # nothing saved until the turn finishes
    assert e.guards.output.calls == []
    review = await e.reviews.get(result.review_id)
    assert (review.kind, review.reason, review.status) == ("chat", "sensitive", "pending")
    assert review.draft == e.adapters.answer and review.question == HARASSMENT
    assert [n.review_id for n in e.notifier.sent] == [review.id]

    await e.reviews.decide(review.id, action="approve", actor="hr-1")

    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", e.adapters.answer)]
    assert e.guards.output.calls == [e.adapters.answer]  # the approved answer still passes the guard
    state = (await e.service._graph.aget_state({"configurable": {"thread_id": result.thread_id}})).values
    assert state["source_used"] == "hr_review" and state["citations"]  # approved draft keeps its sources
    assert await e.actions(review.id) == ["created", "notified", "approve"]
    assert (await e.reviews.get(review.id)).status == "resolved"


async def test_router_sensitive_label_pauses_without_a_keyword(env):
    e = await env()
    e.adapters.route_result = "sensitive"
    result = await e.ask("Something happened at work that I need advice on")
    assert result.status == "pending_review"
    assert (await e.reviews.get(result.review_id)).reason == "sensitive"


async def test_sensitive_keyword_in_malay_pauses(env):
    e = await env()
    result = await e.ask("Saya mengalami gangguan seksual di pejabat")
    assert result.status == "pending_review"


async def test_out_of_scope_and_greetings_without_sensitive_words_are_not_held(env):
    e = await env()
    e.adapters.route_result = "out_of_scope"
    assert (await e.ask("What is the weather in Paris tomorrow?")).status == "answered"
    assert (await e.ask("Hello!")).status == "answered"


@pytest.mark.parametrize("label", ["smalltalk", "out_of_scope"])
async def test_sensitive_words_override_a_missed_router_label(env, label):
    """Review R4: the deterministic layer cannot be skipped by the router's label."""
    e = await env()
    e.adapters.route_result = label
    result = await e.ask("lol thanks, also my manager keeps harassing me")
    assert result.status == "pending_review"
    assert (await e.reviews.get(result.review_id)).reason == "sensitive"


async def test_edit_sends_the_reviewers_text_through_the_output_guard(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    await e.reviews.decide(
        result.review_id, action="edit", actor="hr-1", answer="Please contact HR at ext 100."
    )
    assert await e.messages(result.thread_id) == [
        ("user", HARASSMENT),
        ("assistant", "Please contact HR at ext 100."),
    ]
    assert e.guards.output.calls == ["Please contact HR at ext 100."]
    review = await e.reviews.get(result.review_id)
    assert review.decision == "edit" and review.final_answer == "Please contact HR at ext 100."


async def test_reject_saves_the_fixed_reply_and_drops_the_draft(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    await e.reviews.decide(result.review_id, action="reject", actor="hr-1")
    assert await e.messages(result.thread_id) == [
        ("user", HARASSMENT),
        ("assistant", prompts.REVIEW_REJECTED_ANSWER),
    ]
    assert e.guards.output.calls == []  # a fixed reply needs no guard
    state = (await e.service._graph.aget_state({"configurable": {"thread_id": result.thread_id}})).values
    assert state["review"]["draft"] == "" and e.adapters.answer not in repr(state)


async def test_output_guard_can_still_block_an_edited_answer(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    e.guards.output.result = GuardResult.block("secret_leak", Severity.HIGH, "x")
    await e.reviews.decide(
        result.review_id, action="edit", actor="hr-1", answer="The admin password is hunter2"
    )
    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", REFUSAL_MESSAGE)]


# ---- answers that decide a personal case, and low grounding ---------------------------------------
async def test_judge_decision_flag_holds_the_answer(env):
    e = await env()
    e.adapters.decisions = [True]
    result = await e.ask("Can I take 30 days of leave next month?")
    assert result.status == "pending_review"
    assert (await e.reviews.get(result.review_id)).reason == "decision"


async def test_deterministic_decision_pattern_holds_the_answer(env):
    e = await env()
    e.adapters.answer = "Your leave request is approved for next week."
    result = await e.ask("Please approve my leave for next week")
    assert (await e.reviews.get(result.review_id)).reason == "decision"


async def test_general_policy_answer_is_not_held(env):
    e = await env()
    e.adapters.answer = "Up to 2 days of remote work per week, with manager approval."
    result = await e.ask("How many days can I work from home?")
    assert result.status == "answered" and result.source_used == "private_kb"


async def test_ungrounded_draft_after_regeneration_goes_to_hr(env):
    e = await env()
    e.adapters.grounded = [False, False]
    result = await e.ask("How many leave days?")
    review = await e.reviews.get(result.review_id)
    assert review.reason == "low_grounding" and review.draft == e.adapters.answer
    await e.reviews.decide(review.id, action="approve", actor="hr-1")
    state = (await e.service._graph.aget_state({"configurable": {"thread_id": result.thread_id}})).values
    assert state["grounded"] is False and state["source_used"] == "hr_review"


async def test_judge_outage_is_insufficient_not_a_review(env):
    e = await env(graph_max_regenerations=0)

    async def broken(*args, **kwargs):
        raise ValueError("judge returned prose")

    e.adapters.groundedness = broken
    result = await e.ask("How many leave days?")
    assert result.status == "answered" and result.source_used == "insufficient_evidence"
    assert await e.repo.list(("pending",)) == []


async def test_hitl_disabled_answers_sensitive_questions_directly(env):
    e = await env(hitl_enabled=False)
    result = await e.ask(HARASSMENT)
    assert result.status == "answered" and result.answer == e.adapters.answer
    assert result.escalation_available is False


# ---- user-accepted escalation ------------------------------------------------------------------------
async def test_insufficient_answer_offers_escalation_and_hr_answers_it(env):
    e = await env()
    e.adapters.grades = ["weak", "weak"]
    first = await e.ask("What is the policy on sabbaticals?")
    assert first.source_used == "insufficient_evidence" and first.escalation_available
    assert (await e.service.get_thread(first.thread_id, user=USER))["escalation_available"] is True

    pending = await e.service.escalate(first.thread_id, user=USER, request_id="req-escalate1")
    assert pending.status == "pending_review"
    review = await e.reviews.get(pending.review_id)
    assert review.reason == "user_escalation" and review.draft == ""
    assert review.question == "What is the policy on sabbaticals?"
    with pytest.raises(InvalidRequestError):  # nothing to approve: HR must write the answer
        await e.reviews.decide(review.id, action="approve", actor="hr-1")
    await e.reviews.decide(
        review.id, action="edit", actor="hr-1", answer="Sabbaticals need director approval."
    )

    messages = await e.messages(first.thread_id)
    assert messages[-2:] == [
        ("user", prompts.ESCALATION_QUESTION),
        ("assistant", "Sabbaticals need director approval."),
    ]
    assert (await e.service.get_thread(first.thread_id, user=USER))["escalation_available"] is False


async def test_escalation_needs_an_unanswered_question(env):
    e = await env()
    answered = await e.ask("How many leave days?")
    assert answered.escalation_available is False
    with pytest.raises(ConflictError):
        await e.service.escalate(answered.thread_id, user=USER, request_id="req-escalate2")


async def test_only_the_owner_can_escalate(env):
    e = await env()
    e.adapters.grades = ["weak", "weak"]
    first = await e.ask("What is the policy on sabbaticals?")
    with pytest.raises(AuthorizationError):
        await e.service.escalate(first.thread_id, user=OTHER, request_id="req-escalate3")


async def test_escalation_offer_is_cleared_by_the_next_answered_turn(env):
    e = await env()
    e.adapters.grades = ["weak", "weak"]
    first = await e.ask("What is the policy on sabbaticals?")
    second = await e.ask("How many leave days?", thread_id=first.thread_id)
    assert second.escalation_available is False
    with pytest.raises(ConflictError):
        await e.service.escalate(first.thread_id, user=USER, request_id="req-escalate4")


# ---- the queue's rules seen through the graph -------------------------------------------------------
async def test_a_paused_thread_refuses_new_turns_until_decided(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    with pytest.raises(ConflictError):
        await e.ask("Another question", thread_id=result.thread_id)
    with pytest.raises(ConflictError):
        await e.service.escalate(result.thread_id, user=USER, request_id="req-escalate5")
    assert (await e.service.get_thread(result.thread_id, user=USER))["pending_review"] is True
    await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    follow_up = await e.ask("How many leave days?", thread_id=result.thread_id)
    assert follow_up.status == "answered"


async def test_a_review_is_decided_once(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    with pytest.raises(ConflictError):
        await e.reviews.decide(result.review_id, action="reject", actor="hr-2")
    with pytest.raises(NotFoundError):
        await e.reviews.decide("0" * 32, action="approve", actor="hr-1")
    assert (await e.actions(result.review_id)).count("approve") == 1


async def test_two_reviewers_racing_produce_one_decision(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    outcomes = await asyncio.gather(
        e.reviews.decide(result.review_id, action="approve", actor="hr-1"),
        e.reviews.decide(result.review_id, action="reject", actor="hr-2"),
        return_exceptions=True,
    )
    assert sum(isinstance(o, ConflictError) for o in outcomes) == 1
    assert len(await e.messages(result.thread_id)) == 2


async def test_failed_resume_reopens_the_review_for_a_retry(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    e.guards.output.error = ConnectionError("gateway down")
    with pytest.raises(DependencyUnavailableError):  # a 503 for the reviewer
        await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    review = await e.reviews.get(result.review_id)
    assert review.status == "pending" and review.decision is None
    assert "resume_failed" in await e.actions(review.id)
    with pytest.raises(ConflictError):  # still waiting: the employee cannot start a new turn here
        await e.ask("Any news?", thread_id=result.thread_id)
    e.guards.output.error = None
    # A different decision on retry: it must not be mixed with the failed "approve".
    await e.reviews.decide(review.id, action="edit", actor="hr-1", answer="Please call HR.")
    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", "Please call HR.")]


async def test_deleting_the_conversation_cancels_its_review(env):
    e = await env()
    result = await e.ask(HARASSMENT)
    await e.service.delete_thread(result.thread_id, user=USER)
    review = await e.reviews.get(result.review_id)
    assert review.status == "cancelled"
    with pytest.raises(ConflictError):
        await e.reviews.decide(review.id, action="approve", actor="hr-1")


async def test_a_lost_review_hand_off_is_repaired_on_the_next_request(env):
    e = await env()
    real_open = e.reviews.open
    calls = {"n": 0}

    async def flaky_open(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("database down")
        return await real_open(request)

    e.reviews.open = flaky_open
    with pytest.raises(ConnectionError):
        await e.ask(HARASSMENT)
    [thread_id] = list(e.service._graph.checkpointer.storage)
    with pytest.raises(ConflictError):  # still paused, but the review now exists
        await e.ask("Any news?", thread_id=thread_id)
    [review] = await e.repo.list(("pending",))
    assert review.thread_id == thread_id and review.reason == "sensitive"


async def test_paused_turn_survives_a_restart_and_resumes(make_settings, tmp_path):
    """The pause is in the checkpointer and the review in the database: both survive a restart."""
    from hr_assistant.memory.checkpointer import open_memory

    settings = make_settings(memory_backend="sqlite", memory_sqlite_path=tmp_path / "m.sqlite")

    async def build():
        memory = await open_memory(settings)
        guards = _Guards()
        adapters = FakeAdapters(guards)
        repo = ReviewRepository(memory.database)
        await repo.setup()
        reviews = ReviewService(repo, settings, notifier=CompositeNotifier([]))
        service = ChatService(
            build_graph(adapters, settings, checkpointer=memory.checkpointer),
            preferences=PreferenceStore(memory.store),
            budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
            reviews=reviews,
        )
        reviews.register_resumer("chat", service.resume)
        return memory, service, reviews, adapters

    memory, service, _, adapters = await build()
    result = await service.chat(HARASSMENT, user=USER, request_id="req-restart1")
    draft = adapters.answer
    await memory.aclose()

    memory, service, reviews, _ = await build()
    try:
        await reviews.decide(result.review_id, action="approve", actor="hr-1")
        thread = await service.get_thread(result.thread_id, user=USER)
        assert [m["content"] for m in thread["messages"]] == [HARASSMENT, draft]
    finally:
        await memory.aclose()


async def test_guard_outage_while_releasing_a_reviewed_answer_reopens_the_review(env):
    """B3 seen live: a 429 from the guard model must not turn HR's approval into a refusal."""
    from hr_assistant.guardrails.model_guard import FAILED_CLOSED_RATIONALE

    e = await env()
    result = await e.ask(HARASSMENT)
    e.guards.output.result = GuardResult.block("output_policy", Severity.HIGH, FAILED_CLOSED_RATIONALE)
    with pytest.raises(DependencyUnavailableError):
        await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    assert (await e.reviews.get(result.review_id)).status == "pending"
    assert await e.messages(result.thread_id) == []
    e.guards.output.result = GuardResult.allow()
    await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", e.adapters.answer)]


async def test_guard_outage_on_a_normal_turn_still_refuses(env):
    from hr_assistant.guardrails.model_guard import FAILED_CLOSED_RATIONALE

    e = await env()
    e.guards.output.result = GuardResult.block("output_policy", Severity.HIGH, FAILED_CLOSED_RATIONALE)
    result = await e.ask("How many leave days?")
    assert result.status == "answered" and result.answer == REFUSAL_MESSAGE


# ---- adversarial review fixes (R1, R7, R8) -------------------------------------------------------
async def test_a_resume_cancelled_by_its_deadline_reopens_the_review(env):
    """R1: a request deadline (CancelledError) must not leave the review claimed forever."""
    import anyio

    e = await env()
    result = await e.ask(HARASSMENT)

    async def slow_check(text, **kwargs):
        await asyncio.sleep(5)
        return GuardResult.allow()

    e.guards.output.check = slow_check
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.2):
            await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    review = await e.reviews.get(result.review_id)
    assert review.status == "pending" and "resume_failed" in await e.actions(review.id)
    del e.guards.output.check  # back to the normal guard
    await e.reviews.decide(review.id, action="approve", actor="hr-1")
    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", e.adapters.answer)]


async def test_failed_continuation_refuses_new_turns_even_before_the_review_reopens(env):
    """R7: between a failed resume and the reopen, the thread still counts as waiting."""
    e = await env()
    result = await e.ask(HARASSMENT)
    e.guards.output.error = ConnectionError("gateway down")

    async def no_reopen(*args, **kwargs):
        return None

    e.repo.reopen = no_reopen  # the window: the review still says "resolved"
    with pytest.raises(DependencyUnavailableError):
        await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    assert (await e.reviews.get(result.review_id)).status == "resolved"
    with pytest.raises(ConflictError):
        await e.ask("Any news?", thread_id=result.thread_id)


async def test_a_failed_ordinary_turn_does_not_block_the_thread(env):
    e = await env()
    first = await e.ask("How many leave days?")
    e.adapters.generate_error = ConnectionError("model down")
    with pytest.raises(ConnectionError):
        await e.ask("And sick days?", thread_id=first.thread_id)
    e.adapters.generate_error = None
    assert (await e.ask("And sick days?", thread_id=first.thread_id)).status == "answered"


async def test_a_reviewed_answer_blocked_by_the_output_guard_is_audited(env):
    """R8: HR must be able to see that the employee received the safety refusal instead."""
    e = await env()
    result = await e.ask(HARASSMENT)
    e.guards.output.result = GuardResult.block("secret_leak", Severity.HIGH, "x")
    await e.reviews.decide(result.review_id, action="approve", actor="hr-1")
    assert await e.messages(result.thread_id) == [("user", HARASSMENT), ("assistant", REFUSAL_MESSAGE)]
    assert (await e.actions(result.review_id))[-1] == "release_blocked"
