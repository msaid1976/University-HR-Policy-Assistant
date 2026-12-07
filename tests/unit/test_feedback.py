"""Feedback storage and eval candidates (the real chat service and graph; SQLite in memory)."""

from __future__ import annotations

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.exceptions import AuthorizationError, InvalidRequestError, NotFoundError
from hr_assistant.feedback.service import FeedbackService
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.graph.builder import build_graph
from hr_assistant.guardrails.base import GuardResult
from hr_assistant.memory.sql import SqliteDatabase
from hr_assistant.memory.store import PreferenceStore
from hr_assistant.services.chat_service import ChatService
from tests.graph_fakes import FakeAdapters

USER = UserProfile(user_id="dev-user", role="employee")
OTHER = UserProfile(user_id="someone-else", role="employee")


class _Allow:
    def input_guardrails(self, **_):
        return self

    def output_guard(self, **_):
        return self

    async def check(self, *args, **kwargs):
        return GuardResult.allow()


@pytest.fixture
async def setup(make_settings):
    db = await SqliteDatabase.open(":memory:")
    adapters = FakeAdapters(_Allow())
    chat = ChatService(
        build_graph(adapters, make_settings(), checkpointer=InMemorySaver()),
        preferences=PreferenceStore(InMemoryStore()),
        budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
    )
    feedback = FeedbackService(db, chat)
    await feedback.setup()
    answer = await chat.chat("How many leave days?", user=USER, request_id="req-00000001")
    yield feedback, chat, answer, adapters
    await db.aclose()


def _submit(feedback, answer, *, user=USER, **overrides):
    values = {
        "user": user,
        "thread_id": answer.thread_id,
        "message_id": answer.message_id,
        "rating": -1,
        "reported": False,
        "comment": "",
        "request_id": "req-fb",
    }
    values.update(overrides)
    return feedback.submit(**values)


async def test_thumbs_down_is_stored_as_an_eval_candidate_with_the_turn(setup):
    feedback, _, answer, adapters = setup
    record = await _submit(feedback, answer, comment="The carry-over limit is wrong")
    assert record.is_candidate and answer.message_id
    [candidate] = await feedback.eval_candidates()
    assert candidate["inputs"] == {"question": "How many leave days?"}
    assert candidate["assistant_answer"] == adapters.answer
    assert candidate["comment"] == "The carry-over limit is wrong" and candidate["rating"] == -1


async def test_report_without_rating_is_a_candidate_and_thumbs_up_is_not(setup):
    feedback, chat, answer, _ = setup
    assert (await _submit(feedback, answer, rating=0, reported=True)).is_candidate
    second = await chat.chat(
        "And sick days?", user=USER, request_id="req-00000002", thread_id=answer.thread_id
    )
    assert not (await _submit(feedback, second, rating=1)).is_candidate
    assert len(await feedback.eval_candidates()) == 1


async def test_feedback_again_updates_the_same_row(setup):
    feedback, _, answer, _ = setup
    first = await _submit(feedback, answer, rating=-1)
    second = await _submit(feedback, answer, rating=1)
    assert first.id == second.id and second.rating == 1
    assert await feedback.eval_candidates() == []


async def test_only_the_owner_can_give_feedback(setup):
    feedback, _, answer, _ = setup
    with pytest.raises(AuthorizationError):
        await _submit(feedback, answer, user=OTHER)


async def test_feedback_must_point_at_an_assistant_message_of_the_thread(setup):
    feedback, chat, answer, _ = setup
    thread = await chat.get_thread(answer.thread_id, user=USER)
    user_message_id = thread["messages"][0]["id"]
    with pytest.raises(NotFoundError):
        await _submit(feedback, answer, message_id=user_message_id)
    with pytest.raises(NotFoundError):
        await _submit(feedback, answer, message_id="not-a-message")


async def test_invalid_feedback_is_refused(setup):
    feedback, _, answer, _ = setup
    with pytest.raises(InvalidRequestError):
        await _submit(feedback, answer, rating=0, reported=False)
    with pytest.raises(InvalidRequestError):
        await _submit(feedback, answer, rating=7)
    with pytest.raises(InvalidRequestError):
        await _submit(feedback, answer, comment="x" * 1001)


async def test_deleting_a_thread_deletes_its_feedback(setup):
    feedback, _, answer, _ = setup
    await _submit(feedback, answer)
    await feedback.delete_thread(answer.thread_id, user=USER)
    assert await feedback.eval_candidates() == []


async def test_candidate_survives_history_trimming(make_settings):
    """The question and answer are copied when feedback is given."""
    db = await SqliteDatabase.open(":memory:")
    adapters = FakeAdapters(_Allow())
    chat = ChatService(
        build_graph(adapters, make_settings(memory_max_history_tokens=60), checkpointer=InMemorySaver()),
        preferences=PreferenceStore(InMemoryStore()),
        budget_factory=lambda: RequestBudget(max_calls=10, max_tokens=20_000),
    )
    feedback = FeedbackService(db, chat)
    await feedback.setup()
    try:
        first = await chat.chat("How many leave days?", user=USER, request_id="req-00000001")
        await _submit(feedback, first)
        for i in range(3):
            await chat.chat(
                f"Question {i}?", user=USER, request_id=f"req-0000001{i}", thread_id=first.thread_id
            )
        [candidate] = await feedback.eval_candidates()
        assert candidate["inputs"]["question"] == "How many leave days?"
    finally:
        await db.aclose()
