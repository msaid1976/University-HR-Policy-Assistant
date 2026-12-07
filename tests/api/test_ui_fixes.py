"""Stage 10 review findings: blocked turns, threads waiting for HR, feedback, the thread list
and the disclosures.
"""

from __future__ import annotations

import pytest

from hr_assistant.core.settings import AppEnv
from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.services.chat_service import THREAD_LIST_LIMIT
from tests.conftest import VALID_RUNTIME

LEAVE = "How many days of paid annual leave do I get each year?"
UNKNOWN = "What is the pet policy for the office?"
HARASSMENT = "My manager keeps harassing me in meetings. What can I do?"


@pytest.fixture
async def world(api, make_settings, fake_graph):
    client, _, container = await api(make_settings(**VALID_RUNTIME, app_env=AppEnv.TEST))
    return client, container, fake_graph


async def _ask(client, question, thread_id=None):
    body = {"question": question} | ({"thread_id": thread_id} if thread_id else {})
    response = await client.post("/api/chat", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _thread(client, thread_id):
    response = await client.get(f"/api/threads/{thread_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _block_marked_questions(adapters):
    original = adapters.input_check

    async def check(ctx):
        if "BLOCKME" in ctx.question:
            return GuardResult.block("prompt_injection", Severity.HIGH, "test")
        return await original(ctx)

    adapters.input_check = check


async def _unanswered(client, adapters, question=UNKNOWN):
    adapters.grades = ["weak", "weak", "weak"]
    first = await _ask(client, question)
    assert first["escalation_available"] is True
    return first


async def test_a_blocked_turn_has_no_message_to_rate(world):
    client, _, adapters = world
    _block_marked_questions(adapters)
    first = await _ask(client, LEAVE)

    blocked = await _ask(client, "BLOCKME please", first["thread_id"])

    assert blocked["source_used"] == "guardrails"
    assert blocked["message_id"] is None


async def test_a_blocked_turn_offers_no_escalation_of_an_older_question(world):
    client, _, adapters = world
    _block_marked_questions(adapters)
    first = await _unanswered(client, adapters)

    blocked = await _ask(client, "BLOCKME please", first["thread_id"])

    assert blocked["escalation_available"] is False
    # The older unanswered question can still be escalated from its own answer.
    assert (await _thread(client, first["thread_id"]))["escalation_available"] is True


async def test_a_thread_waiting_for_hr_offers_no_escalation(world):
    client, _, adapters = world
    first = await _unanswered(client, adapters)
    held = await client.post(f"/api/threads/{first['thread_id']}/escalate")
    assert held.json()["status"] == "pending_review"

    thread = await _thread(client, first["thread_id"])

    assert (thread["pending_review"], thread["escalation_available"]) == (True, False)
    assert thread["review_missing"] is False


async def _pause_without_review(client, container, monkeypatch):
    service = await container.chat_service()
    original = service._reviews.open

    async def broken(request):
        raise ConnectionError("down")

    monkeypatch.setattr(service._reviews, "open", broken)
    response = await client.post("/api/chat/stream", json={"question": HARASSMENT})
    assert "event: error" in response.text
    [listed] = (await client.get("/api/threads")).json()["threads"]
    return service, original, listed["thread_id"]


async def _queue(client):
    return (await client.get("/api/admin/reviews?status=all")).json()


async def test_reopening_a_pause_without_a_review_sends_it_to_hr_once(world, monkeypatch):
    client, container, _ = world
    service, original, thread_id = await _pause_without_review(client, container, monkeypatch)
    assert await _queue(client) == []
    monkeypatch.setattr(service._reviews, "open", original)

    first = await _thread(client, thread_id)
    second = await _thread(client, thread_id)

    assert first["review_missing"] is False and second["review_missing"] is False
    assert len(await _queue(client)) == 1


async def test_a_review_that_still_cannot_be_stored_is_reported_not_claimed(world, monkeypatch):
    client, container, _ = world
    _, _, thread_id = await _pause_without_review(client, container, monkeypatch)

    thread = await _thread(client, thread_id)

    assert (thread["pending_review"], thread["review_missing"]) == (True, True)


async def test_streaming_to_a_thread_waiting_for_hr_is_a_real_409(world):
    client, _, _ = world
    held = await _ask(client, HARASSMENT)

    response = await client.post("/api/chat/stream", json={"question": LEAVE, "thread_id": held["thread_id"]})

    assert response.status_code == 409
    assert "waiting for an HR review" in response.json()["detail"]


@pytest.mark.parametrize("removal", ["/api/threads/{thread_id}", "/api/privacy/me"])
async def test_a_question_deleted_while_reopening_never_reaches_hr(world, monkeypatch, removal):
    client, container, _ = world
    service, original, thread_id = await _pause_without_review(client, container, monkeypatch)
    monkeypatch.setattr(service._reviews, "open", original)
    open_for = service._reviews.open_for
    removed = []

    async def deleted_meanwhile(subject):
        monkeypatch.setattr(service._reviews, "open_for", open_for)
        removed.append(await client.delete(removal.format(thread_id=thread_id)))
        return await open_for(subject)

    monkeypatch.setattr(service._reviews, "open_for", deleted_meanwhile)

    reopened = await client.get(f"/api/threads/{thread_id}")

    assert removed[0].status_code in (200, 204), removed[0].text
    assert reopened.status_code == 404
    assert await _queue(client) == []


async def test_a_thread_deleted_during_the_stream_check_never_reaches_hr(world, monkeypatch):
    client, container, _ = world
    service, original, thread_id = await _pause_without_review(client, container, monkeypatch)
    monkeypatch.setattr(service._reviews, "open", original)
    check = service.check_thread

    async def deleted_after_check(checked, *, user):
        await check(checked, user=user)
        monkeypatch.setattr(service, "check_thread", check)
        assert (await client.delete(f"/api/threads/{checked}")).status_code == 204

    monkeypatch.setattr(service, "check_thread", deleted_after_check)

    await client.post("/api/chat/stream", json={"question": LEAVE, "thread_id": thread_id})

    assert await _queue(client) == []


async def test_a_refused_stream_attempt_is_still_audited(world, monkeypatch):
    client, container, _ = world
    held = await _ask(client, HARASSMENT)
    service = await container.chat_service()
    events = []
    record = service._audit.record_safely

    async def spy(event, **details):
        events.append((event, details.get("outcome")))
        return await record(event, **details)

    monkeypatch.setattr(service._audit, "record_safely", spy)

    await client.post("/api/chat/stream", json={"question": LEAVE, "thread_id": held["thread_id"]})

    assert events == [("chat", "error")]


async def test_a_list_cut_off_by_the_scan_limit_says_it_is_incomplete(world, monkeypatch):
    client, _, adapters = world
    monkeypatch.setattr("hr_assistant.services.chat_service.THREAD_SCAN_LIMIT", THREAD_LIST_LIMIT)
    await _ask(client, LEAVE)
    adapters.generate_error = RuntimeError("down")
    for number in range(THREAD_LIST_LIMIT):
        await client.post("/api/chat", json={"question": f"How long is probation {number}?"})

    body = (await client.get("/api/threads")).json()

    assert body == {"threads": [], "incomplete": True}


async def _candidates(client):
    return (await client.get("/api/admin/feedback/candidates")).json()


@pytest.mark.parametrize("rating", [-1, 1])
async def test_rating_after_a_report_keeps_the_report_and_its_comment(world, rating):
    client, _, _ = world
    answer = await _ask(client, LEAVE)
    target = {"thread_id": answer["thread_id"], "message_id": answer["message_id"]}
    await client.post("/api/feedback", json=target | {"rating": -1, "report": True, "comment": "Wrong."})

    response = await client.post("/api/feedback", json=target | {"rating": rating})

    assert response.json()["eval_candidate"] is True
    [candidate] = await _candidates(client)
    assert (candidate["reported"], candidate["comment"], candidate["rating"]) == (True, "Wrong.", rating)


async def test_a_new_comment_replaces_the_old_one(world):
    client, _, _ = world
    answer = await _ask(client, LEAVE)
    target = {"thread_id": answer["thread_id"], "message_id": answer["message_id"]}
    for comment in ("First.", "Second."):
        await client.post("/api/feedback", json=target | {"rating": -1, "report": True, "comment": comment})

    assert [c["comment"] for c in await _candidates(client)] == ["Second."]


async def test_a_list_where_no_conversation_can_be_read_is_an_error(world, monkeypatch):
    client, container, _ = world
    await _ask(client, LEAVE)
    service = await container.chat_service()

    async def broken(*args, **kwargs):
        raise ConnectionError("secret-host unreachable")

    monkeypatch.setattr(service._graph, "aget_state", broken)

    response = await client.get("/api/threads")

    assert response.status_code == 503
    assert "secret-host" not in response.text


async def test_a_partly_readable_list_says_it_is_incomplete(world, monkeypatch):
    client, container, _ = world
    broken_id = (await _ask(client, LEAVE))["thread_id"]
    good_id = (await _ask(client, LEAVE))["thread_id"]
    service = await container.chat_service()
    original = service._graph.aget_state

    async def partly(config, *args, **kwargs):
        if config["configurable"]["thread_id"] == broken_id:
            raise ConnectionError("down")
        return await original(config, *args, **kwargs)

    monkeypatch.setattr(service._graph, "aget_state", partly)

    body = (await client.get("/api/threads")).json()

    assert [t["thread_id"] for t in body["threads"]] == [good_id]
    assert body["incomplete"] is True


async def test_failed_new_conversations_do_not_push_real_ones_off_the_list(world):
    client, _, adapters = world
    real = (await _ask(client, LEAVE))["thread_id"]
    adapters.generate_error = RuntimeError("down")
    for number in range(THREAD_LIST_LIMIT + 1):
        failed = await client.post("/api/chat", json={"question": f"How long is probation {number}?"})
        assert failed.status_code == 503

    body = (await client.get("/api/threads")).json()

    assert [t["thread_id"] for t in body["threads"]] == [real]
    assert body["incomplete"] is False


@pytest.mark.parametrize(
    ("action", "payload"),
    [("approve", None), ("edit", {"answer": "Please see HR on Monday."}), ("reject", None)],
)
async def test_a_reopened_hr_reply_says_how_it_was_decided(world, action, payload):
    client, _, _ = world
    held = await _ask(client, HARASSMENT)
    decided = await client.post(f"/api/admin/reviews/{held['review_id']}/{action}", json=payload)
    assert decided.status_code == 200, decided.text

    reply = (await _thread(client, held["thread_id"]))["messages"][-1]

    assert (reply["source_used"], reply["review_decision"]) == ("hr_review", action)


async def test_privacy_notice_covers_feedback_deletion_and_the_list_limit(world):
    client, _, _ = world

    page = (await client.get("/privacy")).text

    assert "HR reviewers also see that question, the answer and your comment" in page
    assert f"shows your {THREAD_LIST_LIMIT} most recently used ones" in page
    assert "HR review records (with the question and any reply)" in page
    assert "It receives your question" in page
    assert "Cloudflare and Groq: the AI models" in page and "Portkey" not in page


async def test_privacy_notice_names_only_the_providers_in_use(api, make_settings, fake_graph):
    values = {**VALID_RUNTIME, "cloudflare_api_token": None}
    client, _, _ = await api(make_settings(**values, app_env=AppEnv.DEVELOPMENT))

    page = (await client.get("/privacy")).text

    assert "Groq: the AI models" in page and "Cloudflare" not in page


async def test_privacy_notice_names_the_judge_provider(api, make_settings, fake_graph):
    settings = make_settings(
        **VALID_RUNTIME,
        llm_judge_provider="mesh",
        mesh_api_key="mesh-test-key",
        app_env=AppEnv.DEVELOPMENT,
    )
    client, _, _ = await api(settings)

    assert "Cloudflare and Groq and Mesh API: the AI models" in (await client.get("/privacy")).text
