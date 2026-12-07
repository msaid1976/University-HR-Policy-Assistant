"""Central logging: one folder per day and session, request ids, PII redaction.

Evolved from Code A's ``logger.py``:

* Files live in ``logs/YYYY-MM-DD/<session-id>/app.log``. A session id is
  set per CLI run (``start_session_logging``). The API process uses the
  default session ``"app"``, so records are **never dropped**. Code A
  silently dropped every record when no session was set (eval/CI).
* Every record carries ``request_id`` (from a ``ContextVar`` set by the API
  middleware), so one request can be followed across log lines, Logfire
  and the audit trail.
* :class:`PIIRedactionFilter` masks emails, phone numbers, national IDs,
  salary amounts and API-key-like tokens **before** a record is written
  anywhere.
"""

from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from uuid import uuid4

DEFAULT_SESSION_ID = "app"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(request_id)s | %(name)s | %(message)s"

# Anchored at the project root (not the current directory). Overridden by
# configure_logging(...) from Settings in the app and the main entry points.
DEFAULT_LOGS_DIR = Path(__file__).resolve().parents[2] / "logs"
_LOGS_DIR: list[Path] = [DEFAULT_LOGS_DIR]
_SESSION_ID: ContextVar[str | None] = ContextVar("log_session_id", default=None)
_REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="-")
_SAFE_ID = re.compile(r"[^a-zA-Z0-9_-]+")


# ----------------------------------------------------------------------
# Session / request context
# ----------------------------------------------------------------------
def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID.sub("-", value).strip("-_")
    return cleaned or f"session_{uuid4().hex[:12]}"


def start_session_logging(session_id: str | None = None) -> str:
    """Route this context's log records to their own session folder (CLI/eval)."""
    active_id = _safe_id(session_id or f"session_{uuid4().hex[:12]}")
    _SESSION_ID.set(active_id)
    return active_id


def set_request_id(request_id: str) -> object:
    """Bind a request id to the current context. Returns a reset token."""
    return _REQUEST_ID.set(request_id)


def reset_request_id(token: object) -> None:
    _REQUEST_ID.reset(token)  # type: ignore[arg-type]


def get_request_id() -> str:
    return _REQUEST_ID.get()


# ----------------------------------------------------------------------
# Redaction
# ----------------------------------------------------------------------
_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    # Secrets first, so they are never partially matched by other rules.
    # Prefixed keys: OpenAI sk-/sk_, Groq gsk_, Jina jina_, LangSmith lsv2_, Mesh rsk_, Logfire pylf_
    (
        re.compile(r"\b(?:sk|gsk|jina|lsv2_pt|lsv2_sk|rsk|pylf_v\d+_[a-z]+|pylf)[-_][A-Za-z0-9_\-]{8,}"),
        "[REDACTED_KEY]",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(bearer)(\s+)(?=\S)\S+"), r"\1\2[REDACTED]"),
    # "password is X", "api_key=X", "secret: X" (an explicit separator is required,
    # so ordinary words like "token budget" are left alone).
    (
        re.compile(
            r"(?i)\b(api[-_ ]?key|password|passwd|secret|token)\b"
            r"(\s*(?:[:=]|\bis\b|\bwas\b)\s*)(?=\S)\S+"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    # Malaysian NRIC (YYMMDD-PB-###G).
    (re.compile(r"\b\d{6}-\d{2}-\d{4}\b"), "[REDACTED_ID]"),
    # Currency amounts (salary-like): RM 5,000 / $5000 / USD 1,200.50 / 5000 MYR
    (re.compile(r"(?i)(?:\b(?:RM|MYR|USD|SGD|EUR|GBP)\s?|[$€£])\s?\d[\d,]*(?:\.\d+)?"), "[REDACTED_AMOUNT]"),
    (re.compile(r"(?i)\b\d[\d,]*(?:\.\d+)?\s?(?:RM|MYR|USD|SGD|EUR|GBP)\b"), "[REDACTED_AMOUNT]"),
    # Phone numbers need a country code (+60 12-345 6789) or a trunk 0 (012-345 6789),
    # so ticket numbers, dates and ids are not masked.
    (
        re.compile(r"(?<![\w+])(?:\+\d{1,3}[\s\-]?|0)\d{1,3}[\s\-]?\d{3,4}[\s\-]?\d{3,4}(?!\w)"),
        "[REDACTED_PHONE]",
    ),
]


def redact(text: str) -> str:
    """Mask PII and secret-like values in free text."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


_TRACEBACK_FORMATTER = logging.Formatter()


class PIIRedactionFilter(logging.Filter):
    """Redacts the formatted message **and** any traceback text on the record.

    The formatter normally renders ``exc_info`` *after* filters run, so an
    exception message (e.g. ``"password is hunter2"``) would bypass
    redaction. We render and redact it here and cache it in ``exc_text``,
    which formatters reuse instead of re-rendering.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never let logging crash the app
            return True
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not getattr(record, "_hr_redacted_exc", False):
            record.exc_text = redact(_TRACEBACK_FORMATTER.formatException(record.exc_info))
            record._hr_redacted_exc = True  # type: ignore[attr-defined]
        elif record.exc_text and not getattr(record, "_hr_redacted_exc", False):
            record.exc_text = redact(record.exc_text)
            record._hr_redacted_exc = True  # type: ignore[attr-defined]
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


class RequestContextFilter(logging.Filter):
    """Adds ``request_id`` to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = getattr(record, "request_id", None) or get_request_id()
        return True


# ----------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------
class DailySessionFileHandler(logging.Handler):
    """Write each record to ``<logs>/<date>/<session>/app.log``."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            timestamp = datetime.fromtimestamp(record.created)
            session_id = _SESSION_ID.get() or DEFAULT_SESSION_ID
            log_path = _LOGS_DIR[0] / timestamp.strftime("%Y-%m-%d") / session_id / "app.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            message = self.format(record)
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(f"{message}\n")
        except Exception:  # noqa: BLE001
            self.handleError(record)


def configure_logging(
    level: str = "INFO", logs_dir: Path | None = None, *, to_console: bool = True, to_file: bool = True
) -> None:
    """(Re)configure the root logger. Safe to call more than once."""
    if logs_dir is not None:
        _LOGS_DIR[0] = Path(logs_dir)

    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(LOG_FORMAT)
    filters: list[logging.Filter] = [RequestContextFilter(), PIIRedactionFilter()]

    for handler in list(root.handlers):
        if getattr(handler, "_hr_assistant", False):
            root.removeHandler(handler)

    handlers: list[logging.Handler] = []
    if to_file:
        handlers.append(DailySessionFileHandler())
    if to_console:
        handlers.append(logging.StreamHandler())
    if not handlers:
        # Logs go to Logfire only; this stops Python printing warnings itself, unredacted.
        handlers.append(logging.NullHandler())
    for handler in handlers:
        handler.setFormatter(formatter)
        for flt in filters:
            handler.addFilter(flt)
        handler._hr_assistant = True  # type: ignore[attr-defined]
        root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    """Return a logger; records flow through the configured root handlers."""
    return logging.getLogger(name)


# Configure with defaults on import (matches Code A's behaviour); the app
# re-configures from Settings at startup.
if not any(getattr(h, "_hr_assistant", False) for h in logging.getLogger().handlers):
    configure_logging()
