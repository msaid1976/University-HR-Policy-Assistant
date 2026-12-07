"""Logging: PII redaction, request-id context, daily/session files."""

import logging
from datetime import datetime

import pytest

from hr_assistant.observability import logger as log_module
from hr_assistant.observability.logger import (
    configure_logging,
    get_logger,
    redact,
    reset_request_id,
    set_request_id,
    start_session_logging,
)


@pytest.mark.parametrize(
    "text,secret",
    [
        ("contact john.doe@company.com for details", "john.doe@company.com"),
        ("call me at +60 12-345 6789 please", "345 6789"),
        ("my IC is 900101-14-5678", "900101-14-5678"),
        ("his salary is RM 12,500 per month", "12,500"),
        ("paid $5000 bonus", "5000"),
        ("budget 3,200 MYR", "3,200"),
        ("key gsk_gTwnYfFxG2yYXEHgOFwbWGdy leaked", "gsk_gTwnYfFxG2yYXEHgOFwbWGdy"),
        ("api_key=supersecretvalue123", "supersecretvalue123"),
        ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
        ("the database password is hunter2", "hunter2"),
        ("secret: s3cr3t-value", "s3cr3t-value"),
    ],
)
def test_redact_masks_pii_and_secrets(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "You get 20 days of paid annual leave per year.",
        "Notice period during probation is 15 days.",
        "Settlement is processed within 45 days.",
        "Up to 2 days of work from home per week.",
    ],
)
def test_redact_keeps_normal_policy_text(text):
    assert redact(text) == text


def test_log_files_include_request_id_and_are_redacted(tmp_path):
    configure_logging("INFO", tmp_path)
    try:
        session = start_session_logging("unit-test-session")
        token = set_request_id("req-abc-12345")
        try:
            get_logger("tests.logger").info("question from %s", "jane@corp.com")
        finally:
            reset_request_id(token)
        for handler in logging.getLogger().handlers:
            handler.flush()
        log_file = tmp_path / datetime.now().strftime("%Y-%m-%d") / session / "app.log"
        content = log_file.read_text(encoding="utf-8")
        assert "req-abc-12345" in content
        assert "jane@corp.com" not in content
        assert "[REDACTED_EMAIL]" in content
    finally:
        log_module._SESSION_ID.set(None)
        configure_logging("INFO", log_module.DEFAULT_LOGS_DIR)


def test_exception_tracebacks_are_redacted(tmp_path):
    configure_logging("INFO", tmp_path)
    try:
        log_module._SESSION_ID.set(None)
        try:
            raise RuntimeError("login failed for jane@corp.com, password is hunter2")
        except RuntimeError:
            get_logger("tests.logger").exception("boom")
        app_log = tmp_path / datetime.now().strftime("%Y-%m-%d") / log_module.DEFAULT_SESSION_ID / "app.log"
        content = app_log.read_text(encoding="utf-8")
        assert "Traceback" in content and "RuntimeError" in content
        assert "hunter2" not in content
        assert "jane@corp.com" not in content
    finally:
        configure_logging("INFO", log_module.DEFAULT_LOGS_DIR)


def test_records_are_kept_without_a_session(tmp_path):
    """Code A dropped every record when no session was started (eval/CI)."""
    configure_logging("INFO", tmp_path)
    try:
        log_module._SESSION_ID.set(None)
        get_logger("tests.logger").warning("no-session record")
        app_log = tmp_path / datetime.now().strftime("%Y-%m-%d") / log_module.DEFAULT_SESSION_ID / "app.log"
        assert "no-session record" in app_log.read_text(encoding="utf-8")
    finally:
        configure_logging("INFO", log_module.DEFAULT_LOGS_DIR)


def test_configure_logging_is_idempotent(tmp_path):
    configure_logging("INFO", tmp_path)
    configure_logging("INFO", tmp_path)
    ours = [h for h in logging.getLogger().handlers if getattr(h, "_hr_assistant", False)]
    assert len(ours) == 2  # one file + one console handler
    configure_logging("INFO", log_module.DEFAULT_LOGS_DIR)


def test_session_ids_are_sanitised():
    assert start_session_logging("../../etc/passwd") == "etc-passwd"
    log_module._SESSION_ID.set(None)


@pytest.mark.parametrize(
    "text,secret",
    [
        ("openai key sk-proj-AbCdEf123456789xyz", "sk-proj-AbCdEf123456789xyz"),
        ("logfire pylf_v1_us_AbCdEf1234567890", "pylf_v1_us_AbCdEf1234567890"),
        ("call 012-345 6789 now", "345 6789"),
        ("token: abc123secretvalue", "abc123secretvalue"),
    ],
)
def test_redact_more_secret_and_phone_formats(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "ticket 12345678 was closed",
        "event on 2026-11-30 at 14:30",
        "the token budget is limited",
        "request id 7d76913c0656438a866e850ef90acc47",
        "employee number 4512 3456 7890",
    ],
)
def test_redact_does_not_mask_ordinary_numbers_or_words(text):
    assert redact(text) == text
