"""Logfire: request spans carry the request id; PII is scrubbed from span data."""

import logfire

from hr_assistant.api.main import create_app


async def test_request_span_carries_request_id(capfire, make_settings):
    import httpx

    app = create_app(make_settings(), configure_observability=False)
    logfire.instrument_fastapi(app)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/health", headers={"X-Request-ID": "span-check-123456"})
    assert response.status_code == 200

    spans = capfire.exporter.exported_spans_as_dict()
    request_spans = [s for s in spans if s["attributes"].get("http.route") == "/api/health"]
    assert request_spans, [s["name"] for s in spans]
    assert any(s["attributes"].get("request_id") == "span-check-123456" for s in spans)


def test_scrubbing_patterns_match_pii_values_not_hr_words():
    import re

    from hr_assistant.observability.logfire_setup import PII_SCRUB_PATTERNS

    # Same construction Logfire uses (joined with "|", IGNORECASE | DOTALL).
    combined = re.compile("|".join(PII_SCRUB_PATTERNS), re.IGNORECASE | re.DOTALL)

    def scrubbed(text: str) -> bool:
        return combined.search(text) is not None

    for pii in ("jane@corp.com", "900101-14-5678", "+60 12-345 6789", "RM 12,500"):
        assert scrubbed(pii), pii
    for normal in ("How is salary reviewed?", "Update my phone number in the HR portal", "20 days"):
        assert not scrubbed(normal), normal


def test_observability_manager_reports_export_mode(make_settings):
    from hr_assistant.observability.logfire_setup import ObservabilityManager

    assert ObservabilityManager(make_settings()).exporting is False
    assert ObservabilityManager(make_settings(logfire_token="pylf_v1_x")).exporting is True


async def test_spans_never_contain_the_question_or_invalid_input(capfire, make_settings, fake_graph):
    import json

    import httpx

    from hr_assistant.observability.logfire_setup import ObservabilityManager
    from tests.conftest import VALID_RUNTIME, FakeContainer, sign_in_as_test_user

    settings = make_settings(**VALID_RUNTIME)
    app = create_app(settings, FakeContainer(settings), configure_observability=False)
    sign_in_as_test_user(app, settings)
    ObservabilityManager.instrument_app(app)
    question = "my manager is harassing me, can I take sick leave for depression?"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.post("/api/chat", json={"question": question})).status_code == 200
            bad = await client.post("/api/chat", json={"question": "x" * 3001 + "LEAKMARKER"})
            assert bad.status_code == 422

    dump = json.dumps(capfire.exporter.exported_spans_as_dict(), default=str)
    assert "harassing" not in dump
    assert "LEAKMARKER" not in dump
    assert "string_too_long" in dump  # error type/location are still recorded


def test_logfire_handler_receives_redacted_traceback(capfire):
    import logging

    from hr_assistant.observability.logfire_setup import RedactingLogfireHandler
    from hr_assistant.observability.logger import PIIRedactionFilter, RequestContextFilter

    handler = RedactingLogfireHandler()
    handler.addFilter(RequestContextFilter())
    handler.addFilter(PIIRedactionFilter())
    log = logging.getLogger("tests.logfire.redaction")
    log.addHandler(handler)
    try:
        try:
            raise RuntimeError("db login jane@corp.com password is hunter2")
        except RuntimeError:
            log.exception("operation failed")
    finally:
        log.removeHandler(handler)

    import json

    dump = json.dumps(capfire.exporter.exported_spans_as_dict(), default=str)
    assert "operation failed" in dump
    assert "hunter2" not in dump and "jane@corp.com" not in dump


def test_logfire_accepts_our_scrubbing_options():
    """Regression: an inline (?i) flag crashed logfire.configure() at app start."""
    from logfire._internal.scrubbing import Scrubber

    from hr_assistant.observability.logfire_setup import PII_SCRUB_PATTERNS

    Scrubber(PII_SCRUB_PATTERNS)  # raises re.error if Logfire cannot compile them
