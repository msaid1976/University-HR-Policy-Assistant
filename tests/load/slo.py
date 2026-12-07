"""The load test's pass rules (docs/observability/slo.md), free of Locust so they are unit tested."""

from __future__ import annotations

from dataclasses import dataclass

P95_ANSWER_SECONDS = 15.0
P95_CACHED_SECONDS = 2.0
MAX_ERROR_RATE = 0.01
MIN_UNCACHED_ANSWERS = 30  # fewer, and the model's latency and cost were not measured


@dataclass(frozen=True)
class Measured:
    requests: int
    failures: int
    p95_answer: float | None  # seconds
    p95_cached: float | None
    cost_usd: float | None = None
    questions: int = 0
    answers: int = 0  # answered by the model, not from the cache

    @property
    def cost_per_question(self) -> float | None:
        if self.cost_usd is None or not self.questions:
            return None
        return self.cost_usd / self.questions


def breaches(
    measured: Measured, *, p95_answer: float = P95_ANSWER_SECONDS, min_answers: int = MIN_UNCACHED_ANSWERS
) -> list[str]:
    """Why the run does not meet the objectives; empty when it does."""
    if not measured.requests:
        return ["no request was made"]
    found = []
    rate = measured.failures / measured.requests
    if rate > MAX_ERROR_RATE:
        found.append(f"error rate {rate:.1%} is above {MAX_ERROR_RATE:.0%}")
    if measured.p95_answer is None or measured.answers < min_answers:
        found.append(f"only {measured.answers} uncached answers were measured (need {min_answers})")
    if measured.p95_answer is not None and measured.p95_answer > p95_answer:
        found.append(f"p95 answer latency {measured.p95_answer:.1f}s is above {p95_answer:.0f}s")
    if measured.p95_cached is not None and measured.p95_cached > P95_CACHED_SECONDS:
        found.append(f"p95 cached latency {measured.p95_cached:.1f}s is above {P95_CACHED_SECONDS:.0f}s")
    return found
