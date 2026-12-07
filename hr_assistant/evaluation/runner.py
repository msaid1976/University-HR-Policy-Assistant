"""The Stage 8 offline eval: ``python -m hr_assistant.evaluation``.

Every case in ``data/eval/cases.yaml`` runs through the real app (guards, router, retrieval,
generation, groundedness, HR review) as the development user (a fresh user id per case, for
the daily token quota), in its own conversation. ``pydantic-evals`` scores it with the
evaluators in ``evaluators.py`` and sends the report to Logfire when ``LOGFIRE_TOKEN`` is set.

**Thresholds** (settings): correctness ≥ ``EVAL_MIN_CORRECTNESS``, groundedness ≥
``EVAL_MIN_GROUNDEDNESS``, every behaviour check (route, refusal, citation, HR hold) ≥
``EVAL_MIN_BEHAVIOUR``, and p95 latency ≤ ``EVAL_MAX_P95_SECONDS``.

**Exit code:** 0 every threshold met · 1 a threshold missed (or a case crashed) · 2 inconclusive:
all thresholds met on what could be judged, but at least one case could not be judged: a guard
model was unavailable (fail closed on a provider error, B3), or an LLM judge call failed. Such a
case is never a pass.

**Isolation** (:func:`isolated_settings`): conversations, HR reviews, caches and cost counters
stay in memory, no review notification or ticket is sent, and the Logfire environment is
``eval``, so an eval run never reaches the HR queue or the production alerts.

Options: ``--limit N`` / ``EVAL_LIMIT``, ``--kinds kb,refusal``, ``--delay`` seconds before every
turn (``EVAL_CASE_DELAY_SECONDS``, the guard model's rate limit), ``--prompts FILE`` (evaluate
another prompt set, for example the deliberately degraded one in ``data/eval/``), ``--use-cache``.
The answer cache and online eval are off unless asked for: the eval measures the model.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hr_assistant.core.settings import Settings, get_settings
from hr_assistant.evaluation import eval_user
from hr_assistant.evaluation.datasets import (
    CaseSpec,
    EvalInput,
    EvalOutput,
    build_dataset,
    load_cases,
    select,
)
from hr_assistant.evaluation.evaluators import BEHAVIOUR, GatewayJudge, default_evaluators, set_judge
from hr_assistant.observability.logger import configure_logging, get_logger

logger = get_logger(__name__)

MAX_CASE_SECONDS = 60.0


def route_of(result: Any) -> str:
    """The router's label from the trace ("Route: kb (sensitive)" → "kb"); "blocked" if refused first."""
    for step in result.trace:
        if step.startswith("Route: "):
            return step.removeprefix("Route: ").split(" ", 1)[0]
    return "blocked" if result.outcome in ("refused", "guard_unavailable") else "none"


def to_output(result: Any, latency: float) -> EvalOutput:
    return EvalOutput(
        answer=result.answer,
        source_used=result.source_used,
        outcome=result.outcome,
        status=result.status,
        route=route_of(result),
        citations=[c["title"] for c in result.citations],
        context="\n\n".join(doc.get("text", "") for doc in result.docs),
        latency_s=latency,
        guard_unavailable=result.guard_unavailable,
        cached=result.cached,
        prompt_version=result.prompt_version,
    )


def make_task(
    service: Any,
    settings: Settings,
    *,
    delay: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Callable[[EvalInput], Awaitable[EvalOutput]]:
    profile = eval_user(settings)

    async def task(inputs: EvalInput) -> EvalOutput:
        user = profile.model_copy(update={**inputs.profile, "user_id": f"eval-{uuid.uuid4().hex[:10]}"})
        thread_id = None
        result, latency = None, 0.0
        for turn in inputs.turns:
            await sleep(delay)  # every turn starts with a fresh guard-model budget (B3)
            started = time.perf_counter()
            result = await service.chat(
                turn, user=user, request_id=f"eval-{uuid.uuid4().hex[:12]}", thread_id=thread_id
            )
            latency = time.perf_counter() - started
            thread_id = result.thread_id
        return to_output(result, latency)

    return task


@dataclass
class Summary:
    cases: int
    scores: dict[str, tuple[int, int]] = field(default_factory=dict)  # name -> (passed, applicable)
    inconclusive: list[str] = field(default_factory=list)  # guard model unavailable
    unjudged: list[str] = field(default_factory=list)  # an LLM judge failed on the case
    errors: list[str] = field(default_factory=list)
    failures: list[tuple[str, str, str]] = field(default_factory=list)  # case, check, reason
    p95_latency_s: float | None = None
    missed: list[str] = field(default_factory=list)  # thresholds not met

    def rate(self, name: str) -> float | None:
        passed, total = self.scores.get(name, (0, 0))
        return passed / total if total else None

    @property
    def exit_code(self) -> int:
        if self.missed or self.errors:
            return 1
        return 2 if self.inconclusive or self.unjudged else 0


def summarize(report: Any, settings: Settings) -> Summary:
    summary = Summary(cases=len(report.cases) + len(report.failures))
    summary.errors = [failure.name for failure in report.failures]
    latencies = []
    for case in report.cases:
        if case.output.guard_unavailable:
            summary.inconclusive.append(case.name)
            continue
        latencies.append(case.output.latency_s)
        # pydantic-evals catches an evaluator's exception: the score is simply missing, so a
        # judge outage would otherwise pass the run (review M1).
        if case.evaluator_failures:
            summary.unjudged.append(case.name)
        for name, result in case.assertions.items():
            passed, total = summary.scores.get(name, (0, 0))
            summary.scores[name] = (passed + int(bool(result.value)), total + 1)
            if not result.value:
                summary.failures.append((case.name, name, str(result.reason or "")[:160]))
    if latencies:
        ordered = sorted(latencies)
        summary.p95_latency_s = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]

    checks = {
        "correctness": settings.eval_min_correctness,
        "groundedness": settings.eval_min_groundedness,
        **dict.fromkeys((*BEHAVIOUR, "latency"), settings.eval_min_behaviour),
    }
    for name, minimum in checks.items():
        rate = summary.rate(name)
        if rate is not None and rate < minimum:
            summary.missed.append(f"{name} {rate:.0%} < {minimum:.0%}")
    if summary.p95_latency_s is not None and summary.p95_latency_s > settings.eval_max_p95_seconds:
        summary.missed.append(
            f"p95 latency {summary.p95_latency_s:.1f}s > {settings.eval_max_p95_seconds:.0f}s"
        )
    return summary


async def evaluate(
    cases: list[CaseSpec],
    task: Callable[[EvalInput], Awaitable[EvalOutput]],
    settings: Settings,
    *,
    name: str,
) -> tuple[Any, Summary]:
    dataset = build_dataset(cases, default_evaluators(MAX_CASE_SECONDS))
    report = await dataset.evaluate(task, name=name, max_concurrency=1, progress=False)
    return report, summarize(report, settings)


def isolated_settings(settings: Settings, *, use_cache: bool = False) -> Settings:
    """The eval's settings: nothing it does reaches the HR queue, mailboxes or tickets."""
    overrides: dict[str, Any] = {
        "online_eval_sample_rate": 0.0,
        "memory_backend": "memory",
        "smtp_host": "",
        "hitl_webhook_url": None,
        "ticketing_backend": "none",
    }
    if not use_cache:
        overrides.update(answer_cache_enabled=False, cache_backend="memory")
    return settings.model_copy(update=overrides)


async def run(
    settings: Settings,
    *,
    kinds: set[str] | None = None,
    limit: int | None = None,
    delay: float | None = None,
    prompts_file: Path | None = None,
    use_cache: bool = False,
) -> tuple[Any, Summary]:
    from hr_assistant.core.container import AppContainer
    from hr_assistant.observability.logfire_setup import ObservabilityManager
    from hr_assistant.prompts.registry import PromptRegistry

    settings = isolated_settings(settings, use_cache=use_cache)
    # Exports the report when LOGFIRE_TOKEN is set; "eval" keeps it apart from live telemetry.
    ObservabilityManager(settings).configure(environment="eval")
    container = AppContainer(settings)
    if prompts_file is not None:
        container.prompt_override = PromptRegistry.load_file(prompts_file)
    cases = select(load_cases(), kinds=kinds, limit=settings.eval_limit if limit is None else limit)
    try:
        service = await container.chat_service()
        set_judge(GatewayJudge(container.gateway))
        task = make_task(
            service, settings, delay=settings.eval_case_delay_seconds if delay is None else delay
        )
        name = f"hr-policy-eval {container.prompts.fingerprint}"
        report, summary = await evaluate(cases, task, settings, name=name)
    finally:
        await container.shutdown()
        try:
            import logfire

            logfire.force_flush(timeout_millis=15_000)
        except Exception:  # noqa: BLE001 - nothing to flush without Logfire
            pass
    return report, summary


def _say(text: str) -> None:
    """Print, replacing characters the console cannot show. Judges write typographic hyphens and
    quotes, which a Windows code page rejects: the report must never be lost to that."""
    encoding = sys.stdout.encoding or "utf-8"
    print(text.encode(encoding, errors="replace").decode(encoding))


def print_summary(summary: Summary, prompt_version: str) -> None:
    _say(f"PROMPTS: {prompt_version}")
    _say(f"CASES: {summary.cases}")
    for name, (passed, total) in sorted(summary.scores.items()):
        _say(f"  {name:<15} {passed}/{total}")
    if summary.p95_latency_s is not None:
        _say(f"  p95 latency     {summary.p95_latency_s:.1f}s")
    for case, check, reason in summary.failures:
        _say(f"FAIL {case} [{check}]: {reason}")
    for case in summary.errors:
        _say(f"ERROR {case}: the case raised (see logs)")
    for case in summary.inconclusive:
        _say(f"INCONCLUSIVE {case}: a guard model was unavailable (B3); not counted")
    for case in summary.unjudged:
        _say(f"INCONCLUSIVE {case}: an LLM judge call failed; not counted as passed")
    verdict = {0: "PASS", 1: "FAIL: " + "; ".join(summary.missed or ["case errors"]), 2: "INCONCLUSIVE"}
    _say(f"RESULT: {verdict[summary.exit_code]}")


def main(argv: list[str] | None = None) -> int:
    from hr_assistant.core.runtime import loop_factory

    parser = argparse.ArgumentParser(description="Stage 8 offline eval (pydantic-evals)")
    parser.add_argument("--limit", type=int, default=None, help="only the first N cases (or EVAL_LIMIT)")
    parser.add_argument("--kinds", default="", help="comma-separated case kinds, e.g. kb,refusal")
    parser.add_argument("--delay", type=float, default=None, help="seconds before each turn")
    parser.add_argument("--prompts", type=Path, default=None, help="evaluate this prompt-set file")
    parser.add_argument("--use-cache", action="store_true", help="serve cached answers (off by default)")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive number of cases")
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    kinds = {kind.strip() for kind in args.kinds.split(",") if kind.strip()} or None
    report, summary = asyncio.run(
        run(
            settings,
            kinds=kinds,
            limit=args.limit,
            delay=args.delay,
            prompts_file=args.prompts,
            use_cache=args.use_cache,
        ),
        loop_factory=loop_factory(),
    )
    versions = sorted({case.output.prompt_version for case in report.cases if case.output.prompt_version})
    print_summary(summary, ", ".join(versions) or "unknown")
    latencies = [case.output.latency_s for case in report.cases]
    if latencies:
        print(f"LATENCY p50 {statistics.median(latencies):.1f}s")
    return summary.exit_code
