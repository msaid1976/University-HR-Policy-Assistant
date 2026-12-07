"""Pydantic Logfire: traces, logs and metrics.

``ObservabilityManager.configure()`` is called once at startup:

* ``send_to_logfire="if-token-present"``: without ``LOGFIRE_TOKEN`` (local
  dev, unit tests) spans stay in-process and nothing is exported.
* **No request payloads in spans.** The FastAPI instrumentation would
  otherwise record every endpoint argument (the employee's full question)
  and the raw input of validation errors. :func:`request_attributes_mapper`
  keeps only the validation error *locations and messages*.
* **Scrubbing**: Logfire's built-in rules (password, secret, api_key,
  authorization...) plus *value-shaped* PII patterns (email, national ID,
  phone, currency amounts). There are no plain keywords such as "salary":
  those would wipe ordinary HR text such as "How is salary reviewed?".
* Std-lib ``logging`` records go to Logfire through
  :class:`RedactingLogfireHandler`. Messages **and tracebacks** are redacted
  by :class:`PIIRedactionFilter` before export.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import logfire

from hr_assistant.core.settings import Settings
from hr_assistant.observability.logger import PIIRedactionFilter, RequestContextFilter, get_logger

logger = get_logger(__name__)

# Value-shaped patterns only (Logfire matches them against keys and values).
# Logfire joins these with "|" and compiles them with IGNORECASE, so they must
# NOT contain inline global flags such as "(?i)" (invalid mid-expression).
PII_SCRUB_PATTERNS = [
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",  # email
    r"\b\d{6}-\d{2}-\d{4}\b",  # Malaysian NRIC
    r"(?:\+\d{1,3}[\s\-]?|\b0)\d{1,3}[\s\-]?\d{3,4}[\s\-]?\d{3,4}\b",  # phone
    r"(?:\b(?:RM|MYR|USD|SGD|EUR|GBP)\s?|[$€£])\s?\d[\d,]*(?:\.\d+)?",  # currency amount
]


def request_attributes_mapper(request: Any, attributes: dict[str, Any]) -> dict[str, Any] | None:
    """Drop endpoint argument values; keep validation errors without their input."""
    errors = attributes.get("errors")
    if not errors:
        return {}
    return {
        "errors": [
            {k: v for k, v in error.items() if k not in {"input", "ctx", "url"}}
            for error in errors
            if isinstance(error, dict)
        ]
    }


class RedactingLogfireHandler(logfire.LogfireLoggingHandler):
    """Sends std-lib log records to Logfire with exception text already redacted.

    The base handler would attach the *live* exception object (whose message
    may hold secrets/PII) to the span. We send a copy without ``exc_info``,
    with the redacted traceback text (prepared by PIIRedactionFilter) appended
    to the message.
    """

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info or record.exc_text:
            safe = copy.copy(record)
            text = record.exc_text or ""
            safe.msg = f"{record.getMessage()}\n{text}" if text else record.getMessage()
            safe.args = None
            safe.exc_info = None
            safe.exc_text = None
            super().emit(safe)
            return
        super().emit(record)


class ObservabilityManager:
    """Configures Logfire exactly once per process."""

    _configured: bool = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def exporting(self) -> bool:
        return bool(self.settings.logfire_token)

    def configure(self, **overrides: Any) -> None:
        if ObservabilityManager._configured:
            return
        options: dict[str, Any] = {
            "service_name": self.settings.logfire_service_name,
            "environment": self.settings.app_env.value,
            "send_to_logfire": "if-token-present",
            "token": self.settings.secret("logfire_token") or None,
            "console": False,
            "scrubbing": logfire.ScrubbingOptions(extra_patterns=PII_SCRUB_PATTERNS),
        }
        if self.settings.logfire_base_url:
            # The region normally follows the write token; this pins the API host (Stage 9).
            options["advanced"] = logfire.AdvancedOptions(base_url=self.settings.logfire_base_url)
        options.update(overrides)
        logfire.configure(**options)
        if self.settings.log_to_logfire:
            self._bridge_std_logging()
        logfire.instrument_httpx()
        ObservabilityManager._configured = True
        logger.info(
            "Logfire configured (service=%s, exporting=%s)",
            self.settings.logfire_service_name,
            self.exporting,
        )

    @staticmethod
    def instrument_app(app: Any) -> None:
        """Instrument a FastAPI app: one server span per request, no payloads."""
        logfire.instrument_fastapi(
            app,
            excluded_urls="/api/health",
            request_attributes_mapper=request_attributes_mapper,
        )

    @staticmethod
    def _bridge_std_logging() -> None:
        root = logging.getLogger()
        if any(isinstance(h, logfire.LogfireLoggingHandler) for h in root.handlers):
            return
        handler = RedactingLogfireHandler()
        handler.addFilter(RequestContextFilter())
        handler.addFilter(PIIRedactionFilter())
        root.addHandler(handler)
