"""Online eval (Stage 8): judge the groundedness of a sample of live answers, in the background.

* ``ONLINE_EVAL_SAMPLE_RATE`` of the answers given from the knowledge base (0 turns it off).
  Skipped: cache hits (already judged when stored), refusals, HR-reviewed or held turns, small
  talk and out-of-scope replies: there is nothing to ground.
* The check runs after the response is sent, in a tracked task, at most
  ``ONLINE_EVAL_MAX_CONCURRENCY`` at a time, with its own small budget, as a system user (it is
  not charged to the employee's daily quota). It never delays or fails the employee's turn;
  pending checks are drained at shutdown.
* The judge is **independent of the graph's own check**: the openevals RAG groundedness prompt
  (the offline eval's judge) on the judge route, a different model from the answer model, against
  the chunks the answer used. Re-running the in-graph check would only repeat a verdict every
  sampled answer already passed.
* At most four times the concurrency limit may wait; further samples are dropped and counted.
* Recorded: the ``hr_online_groundedness`` metric (1 grounded, 0 not) and an ``online eval``
  event with the request id, the verdict and the prompt version: never question or answer text.
  The groundedness-drop alert reads them (``docs/observability/alerts.md``).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from typing import Any

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.gateway.budget import RequestBudget
from hr_assistant.graph.state import TurnContext
from hr_assistant.observability import costs, metrics
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

SYSTEM_USER = UserProfile(user_id="system-online-eval", role="system")
JUDGE_BUDGET_TOKENS = 12_000
MAX_QUEUE_PER_WORKER = 4


class OnlineEvaluator:
    def __init__(
        self,
        settings: Any,
        assess: Callable[..., Any],
        *,
        rng: Callable[[], float] = random.random,
        cost_recorder: Any = None,
    ) -> None:
        self._settings = settings
        self._costs = cost_recorder  # the judge's cost goes on the dashboard as "online_evals"
        self._assess = assess  # (answer, docs, ctx) -> Assessment (``container.online_judge``)
        self._rng = rng
        self._limit = asyncio.Semaphore(settings.online_eval_max_concurrency)
        self._tasks: set[asyncio.Task[None]] = set()

    @staticmethod
    def eligible(result: Any) -> bool:
        return (
            result.outcome == "answered"
            and result.source_used == "private_kb"
            and not result.cached
            and bool(result.docs)
            and bool(result.answer)
        )

    def maybe_schedule(self, result: Any, *, request_id: str) -> bool:
        """Sample this turn; if chosen, judge it in the background. Never raises."""
        try:
            rate = self._settings.online_eval_sample_rate
            if rate <= 0 or not self.eligible(result) or self._rng() >= rate:
                return False
            if len(self._tasks) >= self._settings.online_eval_max_concurrency * MAX_QUEUE_PER_WORKER:
                metrics.count("hr_online_eval_dropped")
                return False
            task = asyncio.create_task(self._judge(result, request_id), name="online-eval")
        except Exception as exc:  # noqa: BLE001 - sampling must never affect the turn
            logger.warning("online eval not scheduled: %s", type(exc).__name__)
            return False
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _judge(self, result: Any, request_id: str) -> None:
        async with self._limit:
            # Its own metering: the judge's cost is not added to the employee's finished turn.
            with costs.metering() as usage:
                ctx = TurnContext(
                    question="",
                    request_id=f"online-eval-{request_id}"[:120],
                    user=SYSTEM_USER,
                    budget=RequestBudget(max_calls=1, max_tokens=JUDGE_BUDGET_TOKENS),
                )
                try:
                    assessment = await self._assess(result.answer, result.docs, ctx)
                except Exception as exc:  # noqa: BLE001 - a judge failure is only logged
                    logger.warning("online eval failed: %s request_id=%s", type(exc).__name__, request_id)
                    metrics.count("hr_online_eval_errors", error=type(exc).__name__)
                    assessment = None
            if self._costs is not None:
                await self._costs.record_turn(
                    user_id=SYSTEM_USER.user_id,
                    request_id=ctx.request_id,
                    usage=usage,
                    kind="online_eval",
                    cache=None,
                    outcome="online_eval",
                )
        if assessment is None:
            return
        grounded = bool(assessment.grounded)
        version = getattr(result, "prompt_version", "")
        metrics.observe("hr_online_groundedness", 1.0 if grounded else 0.0, prompt_version=version)
        metrics.event("online eval", request_id=request_id, grounded=grounded, prompt_version=version)
        if not grounded:
            logger.warning("online eval: answer judged ungrounded request_id=%s", request_id)

    async def drain(self, grace_seconds: float = 10.0) -> None:
        if not self._tasks:
            return
        done, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)  # let the cancellations finish
