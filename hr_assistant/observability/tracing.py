"""LangSmith tracing policy (optional; Logfire is the primary platform).

LangChain reads LANGSMITH_TRACING / LANGSMITH_API_KEY / LANGSMITH_PROJECT straight from the
environment, and then sends every graph run to LangSmith **with its text**: the question,
the retrieved passages and the answer. :func:`apply_tracing_policy` (Stage 9) keeps that off
unless ``LANGSMITH_CONTENT_TRACING`` is set.
"""

from __future__ import annotations

from typing import Any

from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)


def apply_tracing_policy(settings: Any) -> bool:
    """Apply the policy to the whole process; returns whether tracing is allowed."""
    import langsmith

    allowed = bool(settings.langsmith_content_tracing)
    # None: follow the LANGSMITH_* environment. False: off, whatever the environment says.
    langsmith.configure(enabled=None if allowed else False)
    if not allowed and settings.langsmith_tracing:
        logger.info("LangSmith tracing is disabled: set LANGSMITH_CONTENT_TRACING=true to send runs")
    return allowed
