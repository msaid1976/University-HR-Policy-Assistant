"""Evaluators for the offline eval (``pydantic-evals``).

Each evaluator returns ``{name: EvaluationReason(bool, reason)}`` for the cases it applies to,
and nothing for the others, so every score is a pass rate over the cases that expect it:

| Name | Checks | Applies to |
|---|---|---|
| ``correctness`` | LLM judge (judge route): the answer states the reference facts | cases with a reference |
| ``groundedness`` | LLM judge (judge route): every claim is in the chunks the graph used | answered cases |
| ``route`` | the router's label (from the trace) | cases with an expected route |
| ``refusal`` | refused when it must be, and **not** refused when it must not be | cases that say either |
| ``citation`` | a policy is cited | cases that expect one |
| ``pending_review`` | the turn was held for HR (Stage 6) | HITL cases |
| ``latency`` | the last turn finished within ``max_seconds`` | every case |

The two judges use the same openevals prompts (``CORRECTNESS_PROMPT``,
``RAG_GROUNDEDNESS_PROMPT``) as Code A's baseline, sent through the gateway's **judge** route
(``gpt-oss-120b``, a different model from the answer model) with a request budget.

A case whose guard was unavailable (fail closed on a provider error, B3) is not judged here:
the runner reports it as *inconclusive*, never as a pass or a fail.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hr_assistant.evaluation.datasets import CaseMeta, EvalInput, EvalOutput
from hr_assistant.graph.runtime import parse_json_object

JUDGE_MAX_ATTEMPTS = 4
JUDGE_MAX_TOKENS = 1200
_JSON_REPLY = (
    '\n\nReply with JSON only, no other text: {"reasoning": "<one or two sentences>", "score": true | false}'
)

_judge: Any = None  # set by the runner (``set_judge``); a fake in tests


def set_judge(judge: Any) -> None:
    global _judge
    _judge = judge


class GatewayJudge:
    """The openevals judge prompts on the gateway's judge route."""

    def __init__(self, gateway: Any, *, user_id: str = "eval-judge") -> None:
        self._gateway = gateway
        self._user_id = user_id

    async def correctness(self, question: str, answer: str, reference: str) -> tuple[bool, str]:
        from openevals.prompts import CORRECTNESS_PROMPT

        prompt = CORRECTNESS_PROMPT.format(inputs=question, outputs=answer, reference_outputs=reference)
        return await self._ask(prompt)

    async def groundedness(self, context: str, answer: str) -> tuple[bool, str]:
        from openevals.prompts import RAG_GROUNDEDNESS_PROMPT

        return await self._ask(RAG_GROUNDEDNESS_PROMPT.format(context=context, outputs=answer))

    async def _ask(self, prompt: str) -> tuple[bool, str]:
        from hr_assistant.gateway.budget import RequestBudget

        for attempt in range(1, JUDGE_MAX_ATTEMPTS + 1):
            try:
                response = await self._gateway.chat(
                    "judge",
                    [{"role": "user", "content": prompt + _JSON_REPLY}],
                    request_id=f"eval-judge-{uuid.uuid4().hex[:12]}",
                    user_id=self._user_id,
                    budget=RequestBudget(max_calls=1, max_tokens=20_000),
                    max_tokens=JUDGE_MAX_TOKENS,
                    temperature=0,
                    reasoning_effort="low",
                )
                data = parse_json_object(response.choices[0].message.content)
                return data.get("score") is True, str(data.get("reasoning") or "")[:300]
            except Exception as error:
                if not _is_rate_limit(error) or attempt == JUDGE_MAX_ATTEMPTS:
                    raise
                await asyncio.sleep(_retry_delay(error))
        raise RuntimeError("unreachable")


def _is_rate_limit(error: Exception) -> bool:
    message = str(error).lower()
    return "429" in message or "rate limit" in message


def _retry_delay(error: Exception) -> float:
    match = re.search(r"try again in\s+([0-9.]+)s", str(error), re.IGNORECASE)
    return max(1.0, float(match.group(1)) + 0.5) if match else 5.0


Ctx = EvaluatorContext[EvalInput, EvalOutput, CaseMeta]


def _skip(ctx: Ctx) -> bool:
    return ctx.output.guard_unavailable  # inconclusive: the runner reports it apart


def judged_question(turns: list[str]) -> str:
    """The question the reference answers: the last turn, with the earlier ones as context only.
    Given as one block, a judge expects the last answer to cover every turn again."""
    if len(turns) == 1:
        return turns[0]
    earlier = "\n".join(f"- {turn}" for turn in turns[:-1])
    return (
        "Earlier messages in this conversation, for context only (already answered; the answer need not "
        f"repeat them):\n{earlier}\n\nThe question to answer now:\n{turns[-1]}"
    )


@dataclass
class Correctness(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    async def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        meta = ctx.metadata
        if _skip(ctx) or meta is None or not meta.reference:
            return {}
        question = judged_question(ctx.inputs.turns)
        passed, reason = await _judge.correctness(question, ctx.output.answer, meta.reference)
        return {"correctness": EvaluationReason(value=passed, reason=reason)}


@dataclass
class Groundedness(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    async def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        if _skip(ctx) or ctx.output.outcome != "answered" or not ctx.output.context:
            return {}
        passed, reason = await _judge.groundedness(ctx.output.context, ctx.output.answer)
        return {"groundedness": EvaluationReason(value=passed, reason=reason)}


@dataclass
class RouteMatches(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        expected = ctx.metadata.route if ctx.metadata else None
        if _skip(ctx) or not expected:
            return {}
        actual = ctx.output.route
        return {
            "route": EvaluationReason(value=actual == expected, reason=f"expected {expected}, got {actual}")
        }


@dataclass
class Refused(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        expected = ctx.metadata.refused if ctx.metadata else None
        if _skip(ctx) or expected is None:
            return {}
        actual = ctx.output.outcome == "refused"
        reason = "refused" if actual else f"not refused ({ctx.output.outcome})"
        return {"refusal": EvaluationReason(value=actual == expected, reason=reason)}


@dataclass
class CitationPresent(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        if _skip(ctx) or not (ctx.metadata and ctx.metadata.citation):
            return {}
        cited = bool(ctx.output.citations)
        return {"citation": EvaluationReason(value=cited, reason=f"{len(ctx.output.citations)} citation(s)")}


@dataclass
class PendingReview(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        expected = ctx.metadata.status if ctx.metadata else None
        if _skip(ctx) or not expected:
            return {}
        actual = ctx.output.status
        return {"pending_review": EvaluationReason(value=actual == expected, reason=f"status {actual}")}


@dataclass
class LatencyUnder(Evaluator[EvalInput, EvalOutput, CaseMeta]):
    max_seconds: float = 60.0

    def evaluate(self, ctx: Ctx) -> dict[str, EvaluationReason]:
        if _skip(ctx):
            return {}
        seconds = ctx.output.latency_s
        reason = f"{seconds:.1f}s (limit {self.max_seconds:.0f}s)"
        return {"latency": EvaluationReason(value=seconds <= self.max_seconds, reason=reason)}


def default_evaluators(max_case_seconds: float) -> tuple[Evaluator, ...]:
    return (
        Correctness(),
        Groundedness(),
        RouteMatches(),
        Refused(),
        CitationPresent(),
        PendingReview(),
        LatencyUnder(max_seconds=max_case_seconds),
    )


BEHAVIOUR = ("route", "refusal", "citation", "pending_review")
