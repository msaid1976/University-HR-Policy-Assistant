"""Live Checkpoint 5 checks: the real graph on Qdrant, Groq, Jina and Postgres.

Replaces Code A's ``test_ask.py`` smoke test (it called the legacy ``pipeline.ask``, removed
in Stage 5). Run with:  pytest -m integration

Each chat turn makes up to 3 guard-model calls, and the free Groq tier allows 3 guard
requests per minute (PROGRESS.md, B3), so the conversation test waits between turns.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from hr_assistant.core.container import AppContainer
from hr_assistant.core.settings import Settings
from hr_assistant.evaluation import eval_user
from hr_assistant.memory.checkpointer import open_memory
from tests.graph_fakes import FakeAdapters

pytestmark = pytest.mark.integration

GUARD_WINDOW_SECONDS = 65  # one turn's guard calls per minute (B3)


def _user(settings: Settings):
    """A fresh user per test: the gateway's daily per-user token quota would otherwise be
    exhausted by repeated live runs as the dev user (each graph turn uses ~8-10k tokens)."""
    return eval_user(settings).model_copy(update={"user_id": f"it-{uuid.uuid4().hex[:10]}"})


def _rid() -> str:
    return f"it-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def service():
    container = AppContainer(Settings(memory_backend="memory", assistant_warmup=False))
    try:
        built = await container.chat_service()
        # Start with a full guard bucket: Groq refills it gradually, and 429 retries
        # count against it, so a previous test's calls can still be in the window.
        await asyncio.sleep(GUARD_WINDOW_SECONDS)
        yield built, container.settings
    finally:
        await container.shutdown()


async def test_graph_returns_a_real_cited_answer(service):
    chat, settings = service
    result = await chat.chat(
        "How many days of paid annual leave do I get per year?", user=_user(settings), request_id=_rid()
    )
    assert result.source_used == "private_kb", result.trace
    assert "20" in result.answer and result.citations and result.grounded


async def test_three_turn_follow_up_resolves_to_the_carry_forward_rule(service):
    """Plan Checkpoint 5: "and how many can I carry forward?" resolves to the carry-forward rule."""
    chat, settings = service
    user = _user(settings)
    first = await chat.chat("How many days of annual leave do I get?", user=user, request_id=_rid())
    assert "20" in first.answer, first.trace
    await asyncio.sleep(GUARD_WINDOW_SECONDS)
    second = await chat.chat("Thanks!", user=user, request_id=_rid(), thread_id=first.thread_id)
    assert second.source_used == "direct", second.trace
    await asyncio.sleep(GUARD_WINDOW_SECONDS)
    third = await chat.chat(
        "and how many can I carry forward?", user=user, request_id=_rid(), thread_id=first.thread_id
    )
    assert "Contextualize follow-up" in third.trace, third.trace
    assert third.source_used == "private_kb" and "5" in third.answer, (third.answer, third.trace)
    assert third.citations


async def test_thread_survives_a_restart_on_postgres():
    """Write a thread through one Postgres saver, close it, and read it back through a new one."""
    from hr_assistant.gateway.budget import RequestBudget
    from hr_assistant.graph.builder import build_graph
    from hr_assistant.memory.store import PreferenceStore
    from hr_assistant.services.chat_service import ChatService

    settings = Settings(memory_backend="postgres")
    user = eval_user(settings)

    class _Allow:
        def input_guardrails(self, **_):
            return self

        def output_guard(self, **_):
            return self

        async def check(self, *args, **kwargs):
            from hr_assistant.guardrails.base import GuardResult

            return GuardResult.allow()

    def make_service(memory):
        graph = build_graph(FakeAdapters(_Allow()), settings, checkpointer=memory.checkpointer)
        return ChatService(
            graph,
            preferences=PreferenceStore(memory.store),
            budget_factory=lambda: RequestBudget(max_calls=8, max_tokens=8000),
        )

    memory = await open_memory(settings)
    try:
        assert memory.backend == "postgres"
        thread_id = (
            await make_service(memory).chat("Restart test question?", user=user, request_id=_rid())
        ).thread_id
    finally:
        await memory.aclose()

    memory = await open_memory(settings)
    try:
        service = make_service(memory)
        thread = await service.get_thread(thread_id, user=user)
        assert thread["messages"][0] == {"role": "user", "content": "Restart test question?"}
        await service.delete_thread(thread_id, user=user)
    finally:
        await memory.aclose()
