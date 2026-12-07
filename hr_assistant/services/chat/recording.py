"""What is recorded about a turn: metrics, audit, blocked questions, cost."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio

from hr_assistant.observability import costs
from hr_assistant.services.chat.common import (
    RECORD_TIMEOUT_SECONDS,
    ChatResult,
    _audit_event,
    _record_turn_metrics,
    _tag_current_span,
    _unfinished_outcome,
    thread_subject,
)


class RecordingMixin:
    """What is recorded about a turn: metrics, audit, blocked questions, cost."""

    @asynccontextmanager
    async def _metered(
        self, user_id: str, request_id: str, kind: str, thread_id: str, question: str = ""
    ) -> AsyncIterator[dict[str, Any]]:
        """Collect the cost of every model call made in this turn and record it at the end.

        The record is written even when the turn was cancelled by its deadline (the costliest
        turns): shielded from the cancellation, but bounded by its own short timeout.
        """
        meter: dict[str, Any] = {"result": None}
        _tag_current_span(self._p.fingerprint)
        started = time.perf_counter()
        # The caller's deadline (the route's ``fail_after``), to tell a timeout from a client
        # that went away: both arrive here as a cancellation.
        deadline = anyio.current_effective_deadline()
        failure: BaseException | None = None
        with costs.metering() as usage:
            try:
                yield meter
            except BaseException as exc:
                failure = exc
                raise
            finally:
                result: ChatResult | None = meter["result"]
                outcome = result.outcome if result is not None else _unfinished_outcome(failure, deadline)
                error = type(failure).__name__ if failure is not None else None
                latency = time.perf_counter() - started
                _record_turn_metrics(kind, outcome, result, latency, error)
                if result is not None and error is None and self._online_eval is not None:
                    self._online_eval.maybe_schedule(result, request_id=request_id)
                if self._audit is not None and kind != "review_release":
                    # (A release is recorded as the HR "review" event.)
                    await self._audit.record_safely(  # shielded and bounded by the service
                        _audit_event(kind, outcome),
                        actor=user_id,
                        subject=thread_subject(thread_id),
                        request_id=request_id,
                        outcome=outcome,
                        question=question,
                        detail=f"kind={kind} prompt={self._p.fingerprint}",
                        trace=result.trace if result else (),
                    )
                await self._keep_blocked(result, kind, user_id, request_id, question)
                if self._costs is not None:
                    with anyio.CancelScope(shield=True), anyio.move_on_after(RECORD_TIMEOUT_SECONDS):
                        await self._costs.record_turn(
                            user_id=user_id,
                            request_id=request_id,
                            usage=usage,
                            kind=kind,
                            cache=result.cached if result else None,
                            outcome=outcome,
                            latency_s=latency,
                            prompt_version=self._p.fingerprint,
                            guard_blocked=result is not None
                            and any(v.get("verdict") == "block" for v in result.guard_verdicts),
                            guard_unavailable=result is not None and result.guard_unavailable,
                        )

    async def _keep_blocked(
        self, result: ChatResult | None, kind: str, user_id: str, request_id: str, question: str
    ) -> None:
        """A question the input guard blocked is kept for admin review. Not when the guard was
        unreachable: that is an outage, not a judgement about the question."""
        if self._blocked is None or result is None or kind not in ("chat", "stream"):
            return
        for verdict in result.guard_verdicts:
            if verdict.get("stage") != "input" or verdict.get("verdict") != "block":
                continue
            if verdict.get("unavailable") or verdict.get("assumed"):
                continue
            with anyio.CancelScope(shield=True), anyio.move_on_after(RECORD_TIMEOUT_SECONDS):
                await self._blocked.record_safely(
                    user_id=user_id,
                    request_id=request_id,
                    stage="input",
                    category=verdict.get("category"),
                    question=question,
                )
