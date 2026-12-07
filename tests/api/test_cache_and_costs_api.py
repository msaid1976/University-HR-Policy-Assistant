"""Stage 7 over HTTP: cached answers are marked, and the cost dashboard shows the requests."""

from __future__ import annotations

import json

import pytest

from tests.conftest import VALID_RUNTIME

QUESTION = {"question": "How many days of paid annual leave do I get each year?"}


@pytest.fixture
async def client(api, make_settings, fake_graph):
    client, _, container = await api(make_settings(**VALID_RUNTIME, assistant_warmup=False))
    return client, container


async def test_a_repeated_question_is_marked_cached(client):
    http, _ = client
    first = (await http.post("/api/chat", json=QUESTION)).json()
    second = (await http.post("/api/chat", json=QUESTION)).json()
    assert first["cached"] is None and second["cached"] == "exact"
    assert second["answer"] == first["answer"] and second["citations"] == first["citations"]


async def test_the_stream_final_event_is_marked_cached(client):
    http, _ = client
    await http.post("/api/chat", json=QUESTION)
    response = await http.post("/api/chat/stream", json=QUESTION)
    finals = [
        json.loads(block.split("data: ", 1)[1])
        for block in response.text.split("\n\n")
        if block.startswith("event: final")
    ]
    assert finals and finals[0]["cached"] == "exact"


async def test_the_cost_dashboard_shows_the_requests(client):
    http, container = client
    await http.post("/api/chat", json=QUESTION)
    await http.post("/api/chat", json=QUESTION)

    report = (await http.get("/api/admin/costs?days=2")).json()

    today = report["days"][0]
    assert report["currency"] == "USD" and len(report["days"]) == 2
    assert (today["requests"], today["cache_hits"], today["users"]) == (2, 1, 1)
    assert today["top_users"][0]["user"] == container.cost_recorder.user_hash("dev-user")
    assert "dev-user" not in json.dumps(report)
    assert report["prices"]["openai/gpt-oss-20b"] == [0.075, 0.3]


async def test_the_cost_report_validates_its_window(client):
    http, _ = client
    assert (await http.get("/api/admin/costs?days=0")).status_code == 422
    assert (await http.get("/api/admin/costs?days=91")).status_code == 422


async def test_the_cost_dashboard_page_is_served_in_development(client):
    http, _ = client
    page = await http.get("/admin/costs")
    assert page.status_code == 200 and "/static/js/costs.js" in page.text
    script = await http.get("/static/js/costs.js")
    assert script.status_code == 200 and "innerHTML" not in script.text


@pytest.mark.parametrize("feedback", [{"rating": -1}, {"rating": 0, "report": True}])
async def test_a_reported_answer_is_evicted_from_the_cache(client, feedback):
    """Review finding 6: one 👎 or report stops a wrong answer being served from the cache."""
    http, container = client
    await http.post("/api/chat", json=QUESTION)
    hit = (await http.post("/api/chat", json=QUESTION)).json()
    assert hit["cached"] == "exact"
    response = await http.post(
        "/api/feedback", json={"thread_id": hit["thread_id"], "message_id": hit["message_id"], **feedback}
    )
    assert response.status_code == 201
    assert (await http.post("/api/chat", json=QUESTION)).json()["cached"] is None  # answered afresh


async def test_positive_feedback_keeps_the_cached_answer(client):
    http, _ = client
    first = (await http.post("/api/chat", json=QUESTION)).json()
    response = await http.post(
        "/api/feedback",
        json={"thread_id": first["thread_id"], "message_id": first["message_id"], "rating": 1},
    )
    assert response.status_code == 201
    assert (await http.post("/api/chat", json=QUESTION)).json()["cached"] == "exact"


async def test_the_cache_entry_is_never_exposed_in_the_thread_api(client):
    http, _ = client
    first = (await http.post("/api/chat", json=QUESTION)).json()
    thread = (await http.get(f"/api/threads/{first['thread_id']}")).json()
    assert "cache_entry" not in json.dumps(thread)
