"""Results, errors and helpers shared by the parts of the chat service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import anyio

from hr_assistant.core.exceptions import (
    ConflictError,
)
from hr_assistant.observability import metrics
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)


# Persist only the state at the end of each turn. Per-step checkpoints would keep, in the
# thread's history, an answer the output guard later replaced, an ungrounded draft, or a
# chunk the context guard dropped. A turn interrupted by a crash is simply not saved.
# A turn paused for HR review is saved at the pause (LangGraph saves interrupts on exit).
DURABILITY = "exit"


THREAD_TITLE_CHARS = 80


THREAD_READ_CONCURRENCY = 5  # conversation states read at once for the thread list


RECORD_TIMEOUT_SECONDS = 5.0  # writing a turn's cost record, even after the turn was cancelled


ERASE_WAIT_SECONDS = 150.0  # how long a deletion waits for the user's running turns


def _paused() -> ConflictError:
    return ConflictError(
        "thread waits for HR review",
        public_message="This conversation is waiting for an HR review. Start a new conversation meanwhile.",
    )


def _tag_current_span(prompt_version: str) -> None:
    """Stage 8: the prompt version on the request's trace (the FastAPI span), never any text."""
    try:
        from opentelemetry import trace

        trace.get_current_span().set_attribute("hr.prompt_version", prompt_version)
    except Exception as exc:  # noqa: BLE001 - tracing never fails a turn
        logger.warning("could not tag span: %s", type(exc).__name__)


def _unfinished_outcome(failure: BaseException | None, deadline: float) -> str:
    """A turn without a result: "timeout" (the deadline passed), "abandoned" (the client left or
    the caller cancelled), or "error". Timeouts and errors count against the SLOs."""
    if isinstance(failure, GeneratorExit):
        return "abandoned"  # the stream was closed: the client disconnected
    if isinstance(failure, asyncio.CancelledError):
        return "timeout" if anyio.current_time() >= deadline - 0.05 else "abandoned"
    return "error"


def _record_turn_metrics(
    kind: str, outcome: str, result: ChatResult | None, latency: float, error: str | None
) -> None:
    cache = (result.cached if result else None) or "none"
    source = result.source_used if result else "none"
    metrics.count("hr_chat_turns", kind=kind, outcome=outcome, source=source, cache=cache)
    metrics.observe("hr_chat_latency_seconds", latency, kind=kind, outcome=outcome)
    if outcome in ("error", "timeout"):
        label = "timeout" if outcome == "timeout" else error or "unknown"
        metrics.count("hr_chat_errors", kind=kind, error=label)
    for verdict in result.guard_verdicts if result else []:
        metrics.count(
            "hr_guard_verdicts",
            stage=verdict.get("stage", ""),
            verdict=verdict.get("verdict", ""),
            category=verdict.get("category") or "none",
            unavailable=bool(verdict.get("unavailable")),
        )


def _thread_title(values: dict[str, Any]) -> str:
    """The first question still in the history (identifiers already masked), shortened."""
    messages = values.get("messages") or []
    first = next((str(m.content) for m in messages if m.type == "human"), "")
    text = " ".join((first or str(values.get("turn_question") or "")).split())
    if not text:
        return "Conversation"
    return text if len(text) <= THREAD_TITLE_CHARS else f"{text[: THREAD_TITLE_CHARS - 1].rstrip()}…"


def _message(message: Any) -> dict[str, Any]:
    extra = getattr(message, "additional_kwargs", None) or {}
    return {
        "id": message.id,
        "role": "user" if message.type == "human" else "assistant",
        "content": str(message.content),
        "source_used": str(extra.get("source_used") or ""),
        "citations": list(extra.get("citations") or []),
        "review_decision": str(extra.get("review_decision") or ""),
    }


def thread_subject(thread_id: str) -> str:
    return f"thread:{thread_id}"


def _audit_event(kind: str, outcome: str) -> str:
    if outcome in ("refused", "guard_unavailable"):
        return "refuse"
    if kind == "escalation" or outcome == "pending_review":
        return "escalate"
    return "chat"


def _erasing_conflict() -> ConflictError:
    return ConflictError(
        "user data is being deleted",
        public_message="Your data is being deleted. Try again in a minute.",
    )


@dataclass
class ChatResult:
    answer: str
    source_used: str
    thread_id: str
    trace: list[str] = field(default_factory=list)
    citations: list[dict[str, str]] = field(default_factory=list)
    grounded: bool = False
    docs: list[dict[str, Any]] = field(default_factory=list)
    status: str = "answered"  # or "pending_review"
    review_id: str | None = None
    escalation_available: bool = False
    message_id: str | None = None  # this answer's message id in the thread (for feedback)
    cached: str | None = None  # Stage 7: "exact" or "semantic" when served from the answer cache
    # Stage 8 (internal; not sent to clients): the turn's guard verdicts (stage, verdict, category,
    # unavailable) and the prompt set that produced it.
    guard_verdicts: list[dict[str, Any]] = field(default_factory=list)
    prompt_version: str = ""

    @property
    def guard_unavailable(self) -> bool:
        """A guard failed closed because its model could not be reached (not a policy block)."""
        return any(v.get("unavailable") for v in self.guard_verdicts)

    @property
    def outcome(self) -> str:
        """answered | refused | guard_unavailable | pending_review | insufficient | out_of_scope"""
        if self.status == "pending_review":
            return "pending_review"
        if self.guard_unavailable and self.source_used == "guardrails":
            return "guard_unavailable"
        return {
            "guardrails": "refused",
            "insufficient_evidence": "insufficient",
            "out_of_scope": "out_of_scope",
        }.get(self.source_used, "answered")


@dataclass
class ThreadListing:
    threads: list[dict[str, Any]] = field(default_factory=list)
    incomplete: bool = False  # some conversations could not be read
