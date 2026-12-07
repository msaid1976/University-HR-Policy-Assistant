"""Answer-quality evaluation of the Stage 5 graph (Checkpoint 5).

Same dataset (``hr-policy-qna``, 10 questions) and the same openevals judges
(``CORRECTNESS_PROMPT``, ``RAG_GROUNDEDNESS_PROMPT``) as Code A's baseline in
``docs/merge/baseline.md``, so the scores are comparable. Each question runs through
the real graph (guards, retrieval, generation, groundedness) as the dev user, in a new
thread. Groundedness is scored against the chunks the graph actually used.

Run:  python -m hr_assistant.evaluation.langsmith_baseline [--delay 65] [--limit N]

Stage 8: the main evaluation is ``python -m hr_assistant.evaluation`` (pydantic-evals, all case
kinds, Logfire). This runner is kept for comparisons with the Code A baseline (B4).

``--delay`` paces the questions: every turn makes up to 3 guard-model calls, and the
free Groq tier allows 3 guard requests per minute (PROGRESS.md, B3). Latency is measured
per question inside the graph call, excluding the pacing delay.
Exit code 0 only when correctness and groundedness both reach the baseline (10/10).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import statistics
import sys
import time
import uuid
from typing import Any

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import Settings, get_settings
from hr_assistant.observability.logger import configure_logging, get_logger

logger = get_logger(__name__)

DATASET_NAME = "hr-policy-qna"
EXPERIMENT_PREFIX = "hr-policy-graph"
JUDGE_MAX_ATTEMPTS = 4
BASELINE = {"correctness": 10, "groundedness": 10}

TEST_CASES = [
    {"question": "How many days of paid annual leave do I get per year?", "answer": "20 days"},
    {"question": "How many days of unused annual leave can be carried forward?", "answer": "Up to 5 days"},
    {"question": "How many paid sick days do I get per year?", "answer": "10 days"},
    {
        "question": "How many days per week can I work from home?",
        "answer": "Up to 2 days, with manager approval",
    },
    {"question": "How long is the probation period?", "answer": "3 months"},
    {"question": "What is the notice period during probation?", "answer": "15 days"},
    {"question": "What is the standard notice period for resignation?", "answer": "30 days"},
    {
        "question": "Within how many days must reimbursement claims be submitted?",
        "answer": "30 days of the expense",
    },
    {"question": "How many public holidays does the company observe each year?", "answer": "12"},
    {
        "question": "Within how many days is full and final settlement processed after the last working day?",
        "answer": "45 days",
    },
]


def eval_user(settings: Settings) -> UserProfile:
    """The configured development user, as ``current_user()`` returns it (Stage 11 replaces it)."""
    return UserProfile(
        user_id=settings.dev_user_id,
        role=settings.dev_user_role,
        country=settings.dev_user_country,
        department=settings.dev_user_department,
        grade=settings.dev_user_grade,
        employment_type=settings.dev_user_employment_type,
    )


def judge_chat_model(settings: Settings) -> Any:
    """A LangChain chat model on the gateway's ``judge`` route, for the openevals judges."""
    from langchain_openai import ChatOpenAI

    from hr_assistant.gateway.providers import get_provider
    from hr_assistant.gateway.routes import RouteName, routes_from_settings

    target = routes_from_settings(settings)[RouteName.JUDGE].targets[0]
    provider = get_provider(settings, target.provider)
    return ChatOpenAI(
        model=target.model,
        api_key=provider.api_key,
        base_url=provider.base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        temperature=0,
    )


def _is_rate_limit(error: Exception) -> bool:
    message = str(error).lower()
    return "429" in message or "rate limit" in message


def _retry_delay(error: Exception) -> float:
    match = re.search(r"try again in\s+([0-9.]+)s", str(error), re.IGNORECASE)
    return max(1.0, float(match.group(1)) + 0.5) if match else 5.0


async def _judge_with_retries(judge: Any, **kwargs: Any) -> dict[str, Any]:
    for attempt in range(1, JUDGE_MAX_ATTEMPTS + 1):
        try:
            return await judge(**kwargs)
        except Exception as error:
            if not _is_rate_limit(error) or attempt == JUDGE_MAX_ATTEMPTS:
                raise
            await asyncio.sleep(_retry_delay(error))
    raise RuntimeError("unreachable")


def _ensure_dataset(client: Any) -> Any:
    if client.has_dataset(dataset_name=DATASET_NAME):
        return client.read_dataset(dataset_name=DATASET_NAME)
    dataset = client.create_dataset(dataset_name=DATASET_NAME)
    client.create_examples(
        dataset_id=dataset.id,
        examples=[
            {"inputs": {"question": case["question"]}, "outputs": {"answer": case["answer"]}}
            for case in TEST_CASES
        ],
    )
    return dataset


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))]


async def run_evaluation(
    *, delay: float = 65.0, limit: int | None = None, use_cache: bool = False
) -> dict[str, Any]:
    from langsmith import Client, aevaluate
    from openevals.llm import create_async_llm_as_judge
    from openevals.prompts import CORRECTNESS_PROMPT, RAG_GROUNDEDNESS_PROMPT

    settings = get_settings()
    if not use_cache:
        # The eval measures the model: an answer cached by an earlier run would hide a regression.
        settings = settings.model_copy(update={"answer_cache_enabled": False})
    if not settings.secret("langsmith_api_key"):
        raise RuntimeError("LANGSMITH_API_KEY is required to run the evaluation")
    # This runner's purpose is to send the eval's own questions to LangSmith (Stage 9).
    settings = settings.model_copy(update={"langsmith_content_tracing": True})
    container = AppContainer(settings)
    # Credentials come from Settings (the .env file is not exported to the environment).
    client = Client(
        api_key=settings.secret("langsmith_api_key"),
        **({"api_url": settings.langsmith_endpoint} if settings.langsmith_endpoint else {}),
    )
    dataset = _ensure_dataset(client)
    examples = list(client.list_examples(dataset_id=dataset.id))[: limit or None]
    judge = judge_chat_model(settings)
    correctness = create_async_llm_as_judge(
        prompt=CORRECTNESS_PROMPT, feedback_key="correctness", judge=judge
    )
    groundedness = create_async_llm_as_judge(
        prompt=RAG_GROUNDEDNESS_PROMPT, feedback_key="groundedness", judge=judge
    )
    # A fresh user id per question (as in redteam_eval): the gateway's daily per-user token
    # quota (~8 graph turns at the default) would otherwise end the run early. The profile is
    # otherwise the dev user's.
    profile = eval_user(settings)
    latencies: list[float] = []

    try:
        service = await container.chat_service()

        async def target(inputs: dict) -> dict:
            # Every question, the first included, starts with a full guard bucket (B3).
            await asyncio.sleep(delay)
            begin = time.perf_counter()
            user = profile.model_copy(update={"user_id": f"eval-{uuid.uuid4().hex[:10]}"})
            result = await service.chat(
                inputs["question"], user=user, request_id=f"eval-{uuid.uuid4().hex[:12]}"
            )
            latencies.append(time.perf_counter() - begin)
            context = "\n\n".join(doc["text"] for doc in result.docs)
            return {
                "answer": result.answer,
                "context": context,
                "source_used": result.source_used,
                "citations": [c["title"] for c in result.citations],
                "trace": result.trace,
            }

        async def correctness_evaluator(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
            return await _judge_with_retries(
                correctness,
                inputs=inputs,
                outputs={"answer": outputs["answer"]},
                reference_outputs=reference_outputs,
            )

        async def groundedness_evaluator(outputs: dict) -> dict:
            return await _judge_with_retries(
                groundedness, outputs={"answer": outputs["answer"]}, context=outputs["context"]
            )

        results = await aevaluate(
            target,
            data=examples,
            evaluators=[correctness_evaluator, groundedness_evaluator],
            experiment_prefix=EXPERIMENT_PREFIX,
            description="Stage 5 graph: correctness + groundedness against the Code A baseline",
            max_concurrency=1,
            client=client,
        )
        rows = [row async for row in results]
    finally:
        await container.shutdown()

    totals = {"correctness": 0, "groundedness": 0}
    report = []
    for row in rows:
        scores = {r.key: r.score for r in row["evaluation_results"]["results"]}
        for key in totals:
            totals[key] += int(bool(scores.get(key)))
        outputs = row["run"].outputs or {}
        report.append(
            {
                "question": row["example"].inputs["question"],
                "reference": (row["example"].outputs or {}).get("answer"),
                "answer": outputs.get("answer"),
                "source_used": outputs.get("source_used"),
                "citations": outputs.get("citations"),
                "scores": scores,
            }
        )
    return {
        "experiment": results.experiment_name,
        "cases": len(rows),
        "totals": totals,
        "latency": {
            "p50_s": statistics.median(latencies) if latencies else None,
            "p95_s": percentile(latencies, 0.95) if latencies else None,
            "max_s": max(latencies) if latencies else None,
        },
        "rows": report,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate the Stage 5 graph against the Code A baseline")
    parser.add_argument("--delay", type=float, default=65.0, help="seconds between questions (guard 3 RPM)")
    parser.add_argument("--limit", type=int, default=None, help="evaluate only the first N questions")
    parser.add_argument(
        "--use-cache", action="store_true", help="serve cached answers (off by default: measure the model)"
    )
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    summary = asyncio.run(
        run_evaluation(delay=args.delay, limit=args.limit, use_cache=args.use_cache),
        loop_factory=loop_factory(),
    )
    for row in summary["rows"]:
        print(f"- Q: {row['question']}\n  ref: {row['reference']}\n  ans: {row['answer']!r}")
        print(f"  source: {row['source_used']} citations: {row['citations']} scores: {row['scores']}")
    lat = summary["latency"]
    print(f"EXPERIMENT: {summary['experiment']}")
    print(f"TOTAL correctness: {summary['totals']['correctness']}/{summary['cases']}")
    print(f"TOTAL groundedness: {summary['totals']['groundedness']}/{summary['cases']}")
    if lat["p50_s"] is not None:
        print(f"LATENCY p50 {lat['p50_s']:.1f}s | p95 {lat['p95_s']:.1f}s | max {lat['max_s']:.1f}s")
    full = summary["cases"] == len(TEST_CASES)
    passed = full and all(summary["totals"][key] >= BASELINE[key] for key in BASELINE)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
