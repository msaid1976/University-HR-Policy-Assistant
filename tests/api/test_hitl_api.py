"""Stage 6 over HTTP: pending answers, admin review routes, escalation, feedback, document upload.

The real app, container wiring, graph, review queue (SQLite in memory) and notifier run; models,
retrieval and Qdrant are faked (``tests/conftest.py``).
"""

from __future__ import annotations

import pytest

from hr_assistant.core.settings import AppEnv
from tests.conftest import VALID_RUNTIME

HARASSMENT = "My manager keeps harassing me in meetings. What can I do?"


@pytest.fixture
async def client(api, make_settings, fake_graph):
    settings = make_settings(**VALID_RUNTIME, app_env=AppEnv.TEST)
    client, app, container = await api(settings)
    return client, container, fake_graph


async def _pending(client):
    response = await client.post("/api/chat", json={"question": HARASSMENT})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending_review" and body["review_id"]
    return body


async def test_sensitive_chat_is_held_listed_and_approved(client):
    client, container, adapters = client
    body = await _pending(client)
    assert adapters.answer not in body["answer"] and body["message_id"] is None
    await container._reviews.drain()  # notifications are sent after the response (review R2)
    assert [n.review_id for n in container.memory_notifier.sent] == [body["review_id"]]

    listed = (await client.get("/api/admin/reviews")).json()
    assert [r["id"] for r in listed] == [body["review_id"]]
    assert listed[0]["question"] == HARASSMENT and listed[0]["draft"] == adapters.answer

    approved = await client.post(f"/api/admin/reviews/{body['review_id']}/approve")
    assert approved.status_code == 200 and approved.json()["decision"] == "approve"
    assert approved.json()["decided_by"] == container.settings.dev_user_id

    thread = (await client.get(f"/api/threads/{body['thread_id']}")).json()
    assert [m["content"] for m in thread["messages"]] == [HARASSMENT, adapters.answer]
    assert thread["pending_review"] is False

    again = await client.post(f"/api/admin/reviews/{body['review_id']}/reject")
    assert again.status_code == 409 and again.json()["detail"] == "This review is already decided."
    audit = (await client.get(f"/api/admin/reviews/{body['review_id']}/audit")).json()
    assert [a["action"] for a in audit] == ["created", "notified", "approve"]


async def test_edit_and_reject_routes(client):
    client, _, _ = client
    first = await _pending(client)
    bad = await client.post(f"/api/admin/reviews/{first['review_id']}/edit", json={"answer": ""})
    assert bad.status_code == 422
    edited = await client.post(
        f"/api/admin/reviews/{first['review_id']}/edit", json={"answer": "Call HR on 100."}
    )
    assert edited.status_code == 200
    thread = (await client.get(f"/api/threads/{first['thread_id']}")).json()
    assert thread["messages"][-1]["content"] == "Call HR on 100."

    second = await _pending(client)
    assert (await client.post(f"/api/admin/reviews/{second['review_id']}/reject")).status_code == 200
    assert (await client.get("/api/admin/reviews?status=resolved")).json()[0]["status"] == "resolved"


async def test_paused_thread_refuses_new_turns(client):
    client, _, _ = client
    body = await _pending(client)
    response = await client.post(
        "/api/chat", json={"question": "Any update?", "thread_id": body["thread_id"]}
    )
    assert response.status_code == 409 and "waiting for an HR review" in response.json()["detail"]
    stream = await client.post(
        "/api/chat/stream", json={"question": "Any update?", "thread_id": body["thread_id"]}
    )
    assert "waiting for an HR review" in stream.text


async def test_stream_final_event_reports_the_pending_review(client):
    client, _, _ = client
    response = await client.post("/api/chat/stream", json={"question": HARASSMENT})
    final = [
        line for line in response.text.splitlines() if line.startswith("data:") and "pending_review" in line
    ]
    assert final and '"review_id"' in final[0]
    assert "__interrupt__" not in response.text


async def test_unknown_and_malformed_review_ids(client):
    client, _, _ = client
    assert (await client.post(f"/api/admin/reviews/{'0' * 32}/approve")).status_code == 404
    assert (await client.post("/api/admin/reviews/not-hex/approve")).status_code == 422


async def test_escalation_endpoint(client):
    client, _, adapters = client
    adapters.grades = ["weak", "weak"]
    first = (await client.post("/api/chat", json={"question": "What about sabbaticals?"})).json()
    assert first["escalation_available"] is True and first["source_used"] == "insufficient_evidence"
    escalated = await client.post(f"/api/threads/{first['thread_id']}/escalate")
    assert escalated.status_code == 200 and escalated.json()["status"] == "pending_review"
    assert (await client.post(f"/api/threads/{first['thread_id']}/escalate")).status_code == 409
    assert (await client.post("/api/threads/unknown-thread-1/escalate")).status_code == 404


async def test_feedback_route_and_candidates(client):
    client, _, adapters = client
    answer = (await client.post("/api/chat", json={"question": "How many leave days?"})).json()
    assert answer["message_id"]
    response = await client.post(
        "/api/feedback",
        json={
            "thread_id": answer["thread_id"],
            "message_id": answer["message_id"],
            "rating": -1,
            "report": True,
        },
    )
    assert response.status_code == 201 and response.json()["eval_candidate"] is True
    candidates = (await client.get("/api/admin/feedback/candidates")).json()
    assert candidates[0]["inputs"]["question"] == "How many leave days?"
    assert candidates[0]["assistant_answer"] == adapters.answer

    invalid = await client.post(
        "/api/feedback",
        json={"thread_id": answer["thread_id"], "message_id": answer["message_id"], "rating": 7},
    )
    assert invalid.status_code == 422
    missing = await client.post(
        "/api/feedback", json={"thread_id": "unknown-thread-1", "message_id": "m1", "rating": 1}
    )
    assert missing.status_code == 404

    assert (await client.delete(f"/api/threads/{answer['thread_id']}")).status_code == 204
    assert (await client.get("/api/admin/feedback/candidates")).json() == []


async def test_document_upload_waits_for_approval(client):
    client, container, _ = client
    files = {"file": ("leave.md", b"# Leave\nEmployees get 20 days.", "text/markdown")}
    response = await client.post("/api/admin/documents", files=files, data={"title": "Leave policy"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending" and body["review_id"] and container.fake_ingestion.published == []
    assert container.fake_ingestion.ingested[0]["name"] == "leave.md"
    assert (await client.post(f"/api/admin/reviews/{body['review_id']}/approve")).status_code == 200
    assert container.fake_ingestion.published == [(body["doc_id"], 1)]


async def test_reupload_of_a_published_version_opens_no_review(client):
    client, container, _ = client
    container.fake_ingestion.status = "published"
    files = {"file": ("leave.md", b"# Leave", "text/markdown")}
    body = (await client.post("/api/admin/documents", files=files)).json()
    assert body["status"] == "published" and body["review_id"] is None


async def test_document_upload_rejections(client):
    client, container, _ = client
    exe = await client.post(
        "/api/admin/documents", files={"file": ("tool.exe", b"MZ", "application/octet-stream")}
    )
    assert exe.status_code == 422
    container.fake_ingestion.ingest_error = ValueError("invalid PDF signature: internal detail")
    bad = await client.post("/api/admin/documents", files={"file": ("x.pdf", b"nope", "application/pdf")})
    assert bad.status_code == 422 and "internal detail" not in bad.text


async def test_document_upload_size_limit(api, make_settings, fake_graph):
    settings = make_settings(**VALID_RUNTIME, app_env=AppEnv.TEST, ingestion_max_upload_bytes=1000)
    client, _, _ = await api(settings)
    big = {"file": ("big.txt", b"a" * 5000, "text/plain")}
    response = await client.post("/api/admin/documents", files=big)
    assert response.status_code in (413, 422)


async def test_upload_route_allows_bodies_above_the_json_limit(api, make_settings, fake_graph):
    settings = make_settings(**VALID_RUNTIME, app_env=AppEnv.TEST, max_body_bytes=1024)
    client, _, _ = await api(settings)
    doc = {"file": ("leave.txt", b"Employees get 20 days. " * 200, "text/plain")}
    assert (await client.post("/api/admin/documents", files=doc)).status_code == 201
    too_big_json = await client.post("/api/chat", content=b'{"question": "' + b"a" * 2000 + b'"}')
    assert too_big_json.status_code == 413


async def test_review_panel_page(client):
    client, _, _ = client
    page = await client.get("/admin/reviews")
    assert page.status_code == 200 and "/static/js/admin.js" in page.text


@pytest.mark.parametrize("env", [AppEnv.PRODUCTION, AppEnv.STAGING])
async def test_admin_routes_need_a_signed_in_user_when_deployed(api, make_settings, fake_graph, env):
    settings = make_settings(
        **VALID_RUNTIME,
        app_env=env,
        database_url="postgresql://u:p@127.0.0.1:1/db",
        redis_url="redis://127.0.0.1:1/0",
        logfire_token="x",
        cors_origins="https://hr.example",
        assistant_warmup=False,
    )
    client, _, _ = await api(settings, signed_in=False)
    for method, path in [
        ("get", "/api/admin/reviews"),
        ("post", f"/api/admin/reviews/{'a' * 32}/approve"),
        ("get", "/api/admin/feedback/candidates"),
        ("post", "/api/admin/documents"),
        ("get", "/admin/reviews"),
        ("get", "/api/admin/costs"),  # Stage 7
        ("get", "/admin/costs"),
    ]:
        response = await getattr(client, method)(path)
        expected = 303 if path.startswith("/admin") else 401
        assert response.status_code == expected, (path, response.status_code)
