"""Stage 10 over HTTP: the UI pages, the thread list, citations and the document list.

The real app, graph, checkpointer and thread index run (in memory); models, retrieval and
ingestion are faked.
"""

from __future__ import annotations

import json
import re

import pytest

from hr_assistant.auth.dependencies import current_user
from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.settings import AppEnv
from tests.conftest import VALID_RUNTIME
from tests.graph_fakes import LEAVE_CITATION

LEAVE = "How many days of paid annual leave do I get each year?"
CARRY = "How many unused leave days can be carried forward?"
HARASSMENT = "My manager keeps harassing me in meetings. What can I do?"
BOB = UserProfile(user_id="bob-7734", role="employee")
PAGES = ["/", "/account", "/privacy", "/admin/reviews", "/admin/documents", "/admin/users", "/admin/costs"]
DEPLOYED = {
    "database_url": "postgresql://u:p@127.0.0.1:1/db",
    "redis_url": "redis://127.0.0.1:1/0",
    "logfire_token": "x",
    "cors_origins": "https://hr.example",
    "assistant_warmup": False,
}


@pytest.fixture
async def world(api, make_settings, fake_graph):
    client, app, container = await api(make_settings(**VALID_RUNTIME, app_env=AppEnv.TEST))
    return client, app, container, fake_graph


async def _ask(client, question, thread_id=None):
    body = {"question": question} | ({"thread_id": thread_id} if thread_id else {})
    response = await client.post("/api/chat", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _threads(client):
    response = await client.get("/api/threads")
    assert response.status_code == 200, response.text
    return response.json()["threads"]


# ---- thread list ------------------------------------------------------------------
async def test_thread_list_is_newest_first_and_titled_by_the_first_question(world):
    client, *_ = world
    assert await _threads(client) == []
    first = await _ask(client, LEAVE)
    second = await _ask(client, CARRY)
    assert [t["thread_id"] for t in await _threads(client)] == [second["thread_id"], first["thread_id"]]
    await _ask(client, "And what about sick leave days?", first["thread_id"])
    listed = await _threads(client)
    assert [t["thread_id"] for t in listed] == [first["thread_id"], second["thread_id"]]
    assert [t["title"] for t in listed] == [LEAVE, CARRY]
    assert all(t["updated_at"] and t["pending_review"] is False for t in listed)


async def test_long_titles_are_shortened_and_identifiers_stay_masked(world):
    client, *_ = world
    await _ask(client, "My email is alice@acme.example. " + "How much leave do I get? " * 10)
    [thread] = await _threads(client)
    assert len(thread["title"]) <= 80 and thread["title"].endswith("…")
    assert "[EMAIL]" in thread["title"] and "alice@acme.example" not in thread["title"]


async def test_thread_list_holds_only_the_callers_threads(world):
    client, app, *_ = world
    mine = await _ask(client, LEAVE)
    app.dependency_overrides[current_user] = lambda: BOB
    assert await _threads(client) == []
    theirs = await _ask(client, CARRY)
    assert [t["thread_id"] for t in await _threads(client)] == [theirs["thread_id"]]
    del app.dependency_overrides[current_user]
    assert [t["thread_id"] for t in await _threads(client)] == [mine["thread_id"]]


async def test_deleted_and_never_saved_threads_are_not_listed(world):
    client, _, _, adapters = world
    kept = await _ask(client, LEAVE)
    gone = await _ask(client, CARRY)
    assert (await client.delete(f"/api/threads/{gone['thread_id']}")).status_code == 204
    adapters.generate_error = RuntimeError("model down")  # indexed before the turn, never saved
    failed = await client.post("/api/chat", json={"question": "How long is probation?"})
    assert failed.status_code == 503
    assert [t["thread_id"] for t in await _threads(client)] == [kept["thread_id"]]


async def test_one_unreadable_conversation_does_not_hide_the_others(world, monkeypatch):
    client, _, container, _ = world
    good = await _ask(client, LEAVE)
    bad = await _ask(client, CARRY)
    service = await container.chat_service()
    original = service._owned_state

    async def broken(thread_id, user):
        if thread_id == bad["thread_id"]:
            raise ConnectionError("checkpoint secret-detail")
        return await original(thread_id, user)

    monkeypatch.setattr(service, "_owned_state", broken)
    assert [t["thread_id"] for t in await _threads(client)] == [good["thread_id"]]


async def test_a_thread_waiting_for_hr_is_marked_and_shows_its_question(world):
    client, *_ = world
    held = await _ask(client, HARASSMENT)
    [listed] = await _threads(client)
    assert listed["pending_review"] is True and listed["title"] == HARASSMENT
    thread = (await client.get(f"/api/threads/{held['thread_id']}")).json()
    assert thread["pending_review"] is True and thread["pending_question"] == HARASSMENT


async def test_a_failed_release_still_shows_the_thread_as_waiting(world):
    client, _, container, _ = world
    held = await _ask(client, HARASSMENT)

    async def broken_output(*args, **kwargs):
        raise RuntimeError("release failed partway")

    original = container.fake_adapters.output_check
    container.fake_adapters.output_check = broken_output
    failed = await client.post(f"/api/admin/reviews/{held['review_id']}/approve")
    assert failed.status_code >= 500
    [listed] = await _threads(client)
    assert listed["thread_id"] == held["thread_id"] and listed["pending_review"] is True
    thread = (await client.get(f"/api/threads/{held['thread_id']}")).json()
    assert thread["pending_review"] is True and thread["pending_question"] == HARASSMENT
    container.fake_adapters.output_check = original
    assert (await client.post(f"/api/admin/reviews/{held['review_id']}/approve")).status_code == 200
    [listed] = await _threads(client)
    assert listed["pending_review"] is False


# ---- citations ----------------------------------------------------------------------
async def test_citations_survive_reopening_the_conversation(world):
    client, *_ = world
    answer = await _ask(client, LEAVE)
    thread = (await client.get(f"/api/threads/{answer['thread_id']}")).json()
    user, assistant = thread["messages"]
    assert user["citations"] == [] and user["source_used"] == ""
    assert assistant["citations"] == [LEAVE_CITATION] and assistant["source_used"] == "private_kb"
    assert thread["pending_question"] == ""


async def test_stream_final_event_carries_the_citation_details(world):
    client, *_ = world
    response = await client.post("/api/chat/stream", json={"question": LEAVE})
    events = re.findall(r"event: (\w+)\ndata: (.*)\n\n", response.text)
    assert [name for name, _ in events][-1] == "final" and events[0][0] == "progress"
    assert json.loads(events[-1][1])["citations"] == [LEAVE_CITATION]


@pytest.mark.parametrize(
    ("stored", "shown"),
    [("2026-03-01T00:00:00+00:00", "2026-03-01"), ("", ""), (None, ""), ("soon", "")],
)
async def test_citation_effective_date_is_a_plain_date_or_empty(world, stored, shown):
    client, _, _, adapters = world
    adapters.docs = [{**adapters.docs[0], "effective_from": stored}]
    [citation] = (await _ask(client, LEAVE))["citations"]
    assert citation["effective_from"] == shown


async def test_a_citation_without_a_version_has_no_suffix(world):
    client, _, _, adapters = world
    adapters.docs = [{**adapters.docs[0], "version": None}]
    [citation] = (await _ask(client, LEAVE))["citations"]
    assert citation["title"] == citation["document"] == "Leave Policy" and citation["version"] == ""


# ---- documents list -------------------------------------------------------------------
def _row(doc_id, version, title, **extra):
    return {
        "doc_id": doc_id,
        "version": version,
        "title": title,
        "status": "published",
        "language": "en",
        "effective_from": "2026-01-01T00:00:00+00:00",
        "effective_to": None,
        "held_reason": None,
    } | extra


async def test_document_list_is_sorted_by_title_then_newest_version(world, monkeypatch):
    client, _, container, _ = world

    async def catalogue():
        return [
            _row("b", 1, "Travel"),
            _row("a", 1, "leave", status="archived", effective_to="2026-02-01"),
            _row("a", 2, "leave", status="pending", held_reason="injection"),
        ]

    monkeypatch.setattr(container, "document_catalogue", catalogue)
    response = await client.get("/api/admin/documents")
    assert response.status_code == 200
    rows = response.json()
    assert [(r["title"], r["version"]) for r in rows] == [("leave", 2), ("leave", 1), ("Travel", 1)]
    assert rows[0]["held_reason"] == "injection" and rows[0]["effective_from"] == "2026-01-01"
    assert rows[1]["effective_to"] == "2026-02-01" and rows[2]["effective_to"] == ""


async def test_document_list_failure_is_a_safe_503(world, monkeypatch):
    client, _, container, _ = world

    async def broken():
        raise ConnectionError("qdrant key=secret-detail")

    monkeypatch.setattr(container, "document_catalogue", broken)
    response = await client.get("/api/admin/documents")
    assert response.status_code == 503 and "secret-detail" not in response.text


# ---- pages -----------------------------------------------------------------------------
@pytest.mark.parametrize("path", PAGES)
async def test_every_page_has_the_basic_accessible_structure(world, path):
    client, *_ = world
    page = await client.get(path)
    assert page.status_code == 200
    html = page.text
    assert '<html lang="en">' in html and 'name="viewport"' in html
    assert html.count("<main ") == 1 and html.count("<h1") == 1
    assert 'class="skip-link" href="#main"' in html and 'id="main"' in html
    assert 'aria-current="page"' in html and 'href="/privacy"' in html
    # The content security policy allows no inline script or style.
    assert not re.search(r"<script(?![^>]*\ssrc=)", html)
    assert " style=" not in html and "<style" not in html and not re.search(r"\son\w+=", html)
    ids = re.findall(r'\sid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    for control in re.findall(r"<(?:input|select|textarea)\b[^>]*>", html):
        control_id = re.search(r'\sid="([^"]+)"', control)
        assert control_id and f'for="{control_id[1]}"' in html, control
    for script in re.findall(r'<script src="([^"]+)"', html):
        assert (await client.get(script)).status_code == 200


async def test_chat_page_discloses_ai_and_offers_the_conversation_features(world):
    client, *_ = world
    html = (await client.get("/")).text
    assert "AI-generated — verify with HR." in html
    for element in ("threadList", "newThread", "chat", "chatForm", "checkReply", "reportDialog"):
        assert f'id="{element}"' in html
    # The employee app only links to the admin console (for staff); its pages are separate.
    assert 'role="log"' in html and 'href="/admin/reviews"' in html
    assert "/admin/documents" not in html and "uploadForm" not in html


async def test_privacy_notice_follows_the_settings(api, make_settings, fake_graph):
    client, _, _ = await api(
        make_settings(
            **VALID_RUNTIME, retention_threads_days=45, privacy_contact="privacy@acme.example <b>x</b>"
        )
    )
    html = (await client.get("/privacy")).text
    assert "45 days" in html and "<strong>Draft.</strong>" in html
    assert "privacy@acme.example &lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html
    assert "are masked where they are recognised" in html
    assert "LangSmith" not in html


async def test_privacy_notice_says_when_masking_is_off_and_tracing_is_on(api, make_settings, fake_graph):
    client, _, _ = await api(
        make_settings(**VALID_RUNTIME, pii_redaction_enabled=False, langsmith_content_tracing=True)
    )
    html = (await client.get("/privacy")).text
    assert "masking is switched off" in html and "are masked where" not in html
    assert "LangSmith: content tracing is switched on" in html
    assert "A privacy contact has not been named yet" in html


async def test_an_external_privacy_notice_replaces_the_link(api, make_settings, fake_graph):
    url = "https://intranet.acme.example/privacy"
    client, _, _ = await api(make_settings(**VALID_RUNTIME, privacy_notice_url=url))
    html = (await client.get("/")).text
    assert f'href="{url}"' in html and 'href="/privacy"' not in html


@pytest.mark.parametrize("env", [AppEnv.PRODUCTION, AppEnv.STAGING])
async def test_deployed_pages_ask_visitors_to_sign_in(api, make_settings, fake_graph, env):
    client, _, _ = await api(make_settings(**VALID_RUNTIME, app_env=env, **DEPLOYED), signed_in=False)
    for path in ("/login", "/privacy"):
        page = await client.get(path)
        assert page.status_code == 200 and "/admin/reviews" not in page.text
    for path, sign_in in (("/", "/login"), ("/admin/documents", "/admin/login")):
        page = await client.get(path)
        assert (page.status_code, page.headers["location"]) == (303, sign_in)
    assert (await client.get("/api/admin/documents")).status_code == 401
