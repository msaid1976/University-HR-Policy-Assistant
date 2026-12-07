"""Middleware: request ids, security headers, CORS, body size, safe errors."""

import pytest
from fastapi import APIRouter

from hr_assistant.observability.logger import get_request_id


async def test_request_id_is_generated(api, make_settings):
    client, _, _ = await api(make_settings())
    response = await client.get("/api/health")
    request_id = response.headers["x-request-id"]
    assert len(request_id) == 32


async def test_valid_incoming_request_id_is_propagated(api, make_settings):
    client, _, _ = await api(make_settings())
    response = await client.get("/api/health", headers={"X-Request-ID": "trace-abc-123456"})
    assert response.headers["x-request-id"] == "trace-abc-123456"


@pytest.mark.parametrize("bad", ["short", "has space in it!!", "x" * 65, "abc\r\nSet-Cookie:x"])
async def test_invalid_incoming_request_id_is_replaced(api, make_settings, bad):
    client, _, _ = await api(make_settings())
    try:
        response = await client.get("/api/health", headers={"X-Request-ID": bad})
    except Exception:  # httpx refuses CR/LF in headers itself - also safe
        return
    assert response.headers["x-request-id"] != bad


async def test_request_id_is_bound_to_logging_context(api, make_settings):
    client, app, _ = await api(make_settings())
    router = APIRouter()

    @router.get("/_test/rid")
    async def rid() -> dict:
        return {"rid": get_request_id()}

    app.include_router(router)
    response = await client.get("/_test/rid", headers={"X-Request-ID": "ctx-check-123456"})
    assert response.json()["rid"] == "ctx-check-123456"


async def test_security_headers(api, make_settings):
    client, _, _ = await api(make_settings())
    headers = (await client.get("/")).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "strict-transport-security" not in headers  # dev: no HSTS


async def test_hsts_and_no_docs_in_production(api, make_settings):
    from tests.conftest import VALID_RUNTIME

    settings = make_settings(
        app_env="production",
        database_url="postgresql://u:p@db:5432/x",
        redis_url="redis://r:6379/0",
        logfire_token="pylf_test",
        **VALID_RUNTIME,
    )
    client, _, _ = await api(settings)
    response = await client.get("/api/health")
    assert "max-age=31536000" in response.headers["strict-transport-security"]
    assert (await client.get("/docs")).status_code == 404
    assert (await client.get("/openapi.json")).status_code == 404


async def test_docs_available_in_development_without_csp(api, make_settings):
    client, _, _ = await api(make_settings())
    response = await client.get("/docs")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


async def test_cors_allows_configured_origin_only(api, make_settings):
    client, _, _ = await api(make_settings(cors_origins="https://hr.example.org"))
    preflight = {"Access-Control-Request-Method": "POST"}
    allowed = await client.options("/api/chat", headers={"Origin": "https://hr.example.org", **preflight})
    assert allowed.headers.get("access-control-allow-origin") == "https://hr.example.org"
    denied = await client.options("/api/chat", headers={"Origin": "https://evil.example", **preflight})
    assert "access-control-allow-origin" not in denied.headers


async def test_body_too_large_by_content_length(api, make_settings, fake_graph):
    client, _, _ = await api(make_settings(max_body_bytes=100))
    response = await client.post("/api/chat", json={"question": "x" * 500})
    assert response.status_code == 413
    assert fake_graph.calls == []


async def test_body_too_large_when_streamed_without_length(api, make_settings, fake_graph):
    client, _, _ = await api(make_settings(max_body_bytes=100))

    async def chunks():
        yield b'{"question": "'
        yield b"y" * 300
        yield b'"}'

    response = await client.post("/api/chat", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert fake_graph.calls == []


async def test_unhandled_error_returns_generic_500_with_request_id(api, make_settings):
    client, app, _ = await api(make_settings())
    router = APIRouter()

    @router.get("/_test/boom")
    async def boom() -> dict:
        raise RuntimeError("database password is hunter2")

    app.include_router(router)
    response = await client.get("/_test/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal server error."
    assert body["request_id"] == response.headers["x-request-id"]
    assert "hunter2" not in response.text
    assert response.headers["x-content-type-options"] == "nosniff"


def test_request_id_regex_rejects_trailing_newline():
    from hr_assistant.api.middleware import _VALID_REQUEST_ID

    assert _VALID_REQUEST_ID.fullmatch("abcdefgh") is not None
    assert _VALID_REQUEST_ID.fullmatch("abcdefgh\n") is None


async def test_safe_500_carries_cors_headers(api, make_settings):
    client, app, _ = await api(make_settings(cors_origins="https://hr.example.org"))
    router = APIRouter()

    @router.get("/_test/boom-cors")
    async def boom() -> dict:
        raise RuntimeError("kaboom")

    app.include_router(router)
    response = await client.get("/_test/boom-cors", headers={"Origin": "https://hr.example.org"})
    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == "https://hr.example.org"
