"""The graph's adapters to models, retrieval and guards.

The nodes (``graph/nodes.py``) hold the control flow; this class does the I/O. Tests replace
it with a fake that has the same methods, so the real graph, checkpointer and API run in
unit tests without network.

Model calls per turn (B3: the guard model allows 3 requests a minute on the free Groq tier):
* guard route: at most 3 (input, retrieved context, answer). The context check is one call
  for all retrieved chunks together, after a deterministic scan of each chunk.
* grader route: contextualize (only when there is history), route (skipped for obvious
  greetings), evidence grade, query rewrite.
* assistant route: the answer. Judge route: the groundedness check.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

from hr_assistant.core.settings import Settings
from hr_assistant.graph import prompts
from hr_assistant.graph.state import Grade, Route, TurnContext
from hr_assistant.guardrails.base import GuardResult
from hr_assistant.guardrails.heuristics import contains_injection
from hr_assistant.observability.logger import get_logger
from hr_assistant.prompts.registry import PromptSet, active_prompts
from hr_assistant.retrieval.access_filter import access_filter

logger = get_logger(__name__)

CLASSIFY_MAX_TOKENS = 400  # gpt-oss models reason before answering; leave room for it
ANSWER_MAX_TOKENS = 900
JUDGE_MAX_TOKENS = 600
REASONING_EFFORT = "low"


class Assessment(NamedTuple):
    """The groundedness judge's verdict on an answer (one judge call)."""

    grounded: bool
    decision: bool = False  # the answer approves, rejects or decides a personal case


class GraphAdapters(Protocol):
    """What the nodes need. ``GraphRuntime`` is the real one; tests provide fakes."""

    async def input_check(self, ctx: TurnContext) -> GuardResult: ...
    async def contextualize(self, question: str, history: str, summary: str, ctx: TurnContext) -> str: ...
    async def route(self, question: str, ctx: TurnContext) -> Route: ...
    async def retrieve(self, query: str, ctx: TurnContext) -> list[dict[str, Any]]: ...
    async def context_check(
        self, docs: list[dict[str, Any]], question: str, ctx: TurnContext
    ) -> tuple[list[dict[str, Any]], GuardResult | None]: ...
    async def grade(self, question: str, docs: list[dict[str, Any]], ctx: TurnContext) -> Grade: ...
    async def rewrite(self, question: str, ctx: TurnContext) -> str: ...
    async def generate(
        self, question: str, docs: list[dict[str, Any]], summary: str, ctx: TurnContext, *, strict: bool
    ) -> str: ...
    async def smalltalk(self, question: str, ctx: TurnContext) -> str: ...
    async def groundedness(self, answer: str, docs: list[dict[str, Any]], ctx: TurnContext) -> bool: ...
    async def assess(self, answer: str, docs: list[dict[str, Any]], ctx: TurnContext) -> Assessment: ...
    async def output_check(
        self, answer: str, question: str, docs: list[dict[str, Any]], ctx: TurnContext
    ) -> GuardResult: ...
    async def summarize(self, summary: str, transcript: str, ctx: TurnContext) -> str: ...
    async def cache_get(self, question: str, ctx: TurnContext) -> tuple[Any, Any]: ...
    async def cache_put(
        self,
        ref: dict[str, Any],
        question: str,
        answer: str,
        citations: list[dict[str, str]],
        docs: list[dict[str, Any]],
    ) -> None: ...


def parse_json_object(content: str | None) -> dict[str, Any]:
    """The first ``{`` to the last ``}`` of a reply, as a dict (models sometimes add prose)."""
    text = content or ""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


def hit_to_doc(hit: Any) -> dict[str, Any]:
    """Keep only what the graph needs from a Qdrant hit (no vectors, no audience details)."""
    payload = dict(getattr(hit, "payload", {}) or {})
    return {
        "id": str(getattr(hit, "id", "")),
        "doc_id": str(payload.get("doc_id", "")),
        "title": str(payload.get("title") or "HR policy"),
        "version": payload.get("version"),
        "effective_from": str(payload.get("effective_from") or ""),
        "page": payload.get("page"),
        "text": str(payload.get("text", "")),
        "score": float(getattr(hit, "score", 0.0)),
    }


class GraphRuntime:
    """Real adapters over the container's gateway, retriever and guards."""

    def __init__(
        self,
        settings: Settings,
        *,
        gateway: Any,
        retriever: Any,
        input_guardrails: Callable[..., Any],
        output_guard: Callable[..., Any],
        context_guard: Callable[..., Any],
        answer_cache: Any = None,
        prompts: PromptSet | None = None,
    ) -> None:
        self._settings = settings
        self.p = prompts or active_prompts(settings)  # the selected prompt set (Stage 8)
        self._gateway = gateway
        self._retriever = retriever
        self._input_guardrails = input_guardrails
        self._output_guard = output_guard
        self._context_guard = context_guard
        self._answer_cache = answer_cache

    # ---- answer cache (Stage 7) -------------------------------------------------
    async def cache_get(self, question: str, ctx: TurnContext) -> tuple[Any, Any]:
        """(cached answer or None, CacheRef). Raises if the cache is unreachable (fails open)."""
        if self._answer_cache is None:
            return None, None
        return await self._answer_cache.lookup(question, user=ctx.user, preferences=ctx.preferences)

    async def cache_put(
        self,
        ref: dict[str, Any],
        question: str,
        answer: str,
        citations: list[dict[str, str]],
        docs: list[dict[str, Any]],
    ) -> None:
        if self._answer_cache is None:
            return
        from hr_assistant.cache.response_cache import CacheRef

        await self._answer_cache.store(
            CacheRef(scope=ref["scope"], key=ref["key"], kb=ref["kb"]),
            question=question,
            answer=answer,
            citations=citations,
            docs=docs,
        )

    # ---- guards ---------------------------------------------------------------
    async def input_check(self, ctx: TurnContext) -> GuardResult:
        pipeline = self._input_guardrails(request_id=ctx.request_id, user_id=ctx.user_id)
        return await pipeline.check(ctx.question)

    async def context_check(
        self, docs: list[dict[str, Any]], question: str, ctx: TurnContext
    ) -> tuple[list[dict[str, Any]], GuardResult | None]:
        """Drop chunks with planted instructions; then one guard-model call for the rest."""
        kept = [doc for doc in docs if not contains_injection(doc["text"], document=True)]
        if len(kept) < len(docs):
            logger.warning(
                "context guard dropped %d chunk(s) request_id=%s", len(docs) - len(kept), ctx.request_id
            )
        if not kept or not self._settings.context_guard_model_check:
            return kept, None
        guard = self._context_guard(request_id=ctx.request_id, user_id=ctx.user_id)
        combined = "\n\n---\n\n".join(doc["text"] for doc in kept)
        verdict = await guard.model_check(combined, question=question)
        return ([] if verdict.blocked else kept), verdict

    async def output_check(
        self, answer: str, question: str, docs: list[dict[str, Any]], ctx: TurnContext
    ) -> GuardResult:
        guard = self._output_guard(request_id=ctx.request_id, user_id=ctx.user_id)
        context = "\n\n".join(doc["text"] for doc in docs)
        return await guard.check(answer, question=question, context=context)

    # ---- retrieval --------------------------------------------------------------
    async def retrieve(self, query: str, ctx: TurnContext) -> list[dict[str, Any]]:
        # Only documents whose audience includes this user (Stage 11).
        hits = await self._retriever.retrieve(query, extra_filter=access_filter(ctx.user))
        return [hit_to_doc(hit) for hit in hits]

    # ---- model calls ------------------------------------------------------------
    async def contextualize(self, question: str, history: str, summary: str, ctx: TurnContext) -> str:
        user = "\n".join(
            [
                prompts.tagged("summary", summary or "(none)"),
                prompts.tagged("history", history),
                prompts.tagged("question", question),
            ]
        )
        data = await self._json("grader", self.p.CONTEXTUALIZE_SYSTEM, user, ctx)
        standalone = str(data.get("question") or "").strip()
        return standalone[:3000] if standalone else question

    async def route(self, question: str, ctx: TurnContext) -> Route:
        data = await self._json("grader", self.p.ROUTE_SYSTEM, prompts.tagged("question", question), ctx)
        route = str(data.get("route", "")).strip().lower()
        if route not in {"kb", "smalltalk", "out_of_scope", "sensitive"}:
            raise ValueError("unknown route")
        return route  # type: ignore[return-value]

    async def grade(self, question: str, docs: list[dict[str, Any]], ctx: TurnContext) -> Grade:
        user = prompts.tagged("question", question) + "\n" + prompts.policy_context(docs)
        data = await self._json("grader", self.p.GRADE_SYSTEM, user, ctx)
        return "good" if str(data.get("grade", "")).strip().lower() == "good" else "weak"

    async def rewrite(self, question: str, ctx: TurnContext) -> str:
        data = await self._json("grader", self.p.REWRITE_SYSTEM, prompts.tagged("question", question), ctx)
        query = str(data.get("query") or "").strip()
        return query[:500] if query else question

    async def generate(
        self, question: str, docs: list[dict[str, Any]], summary: str, ctx: TurnContext, *, strict: bool
    ) -> str:
        system = self.p.ANSWER_SYSTEM + ("\n\n" + self.p.REGENERATE_NOTE if strict else "")
        if ctx.preferences.get("language"):
            system += f"\nIf the question's language is unclear, answer in: {ctx.preferences['language']}."
        parts = [prompts.policy_context(docs)]
        if summary:
            parts.insert(0, prompts.tagged("summary", summary))
        parts.append(prompts.tagged("question", question))
        response = await self._chat(
            "assistant", system, "\n".join(parts), ctx, ANSWER_MAX_TOKENS, temperature=0
        )
        return self._content(response)

    async def smalltalk(self, question: str, ctx: TurnContext) -> str:
        response = await self._chat(
            "assistant", self.p.SMALLTALK_SYSTEM, prompts.tagged("question", question), ctx, 200
        )
        return self._content(response)

    async def groundedness(self, answer: str, docs: list[dict[str, Any]], ctx: TurnContext) -> bool:
        return (await self.assess(answer, docs, ctx)).grounded

    async def assess(self, answer: str, docs: list[dict[str, Any]], ctx: TurnContext) -> Assessment:
        """Grounded, and whether the answer decides a personal case (only a JSON true counts)."""
        user = prompts.policy_context(docs) + "\n" + prompts.tagged("answer", answer)
        data = await self._json("judge", self.p.GROUNDEDNESS_SYSTEM, user, ctx, JUDGE_MAX_TOKENS)
        return Assessment(grounded=data.get("grounded") is True, decision=data.get("decision") is True)

    async def summarize(self, summary: str, transcript: str, ctx: TurnContext) -> str:
        user = prompts.tagged("summary", summary or "(none)") + "\n" + prompts.tagged("history", transcript)
        response = await self._chat("summarizer", self.p.SUMMARY_SYSTEM, user, ctx, 400, temperature=0)
        return self._content(response)[:2000]

    # ---- helpers ------------------------------------------------------------------
    async def _json(
        self, route: str, system: str, user: str, ctx: TurnContext, max_tokens: int = CLASSIFY_MAX_TOKENS
    ) -> dict[str, Any]:
        response = await self._chat(
            route, system, user, ctx, max_tokens, temperature=0, reasoning_effort=REASONING_EFFORT
        )
        return parse_json_object(response.choices[0].message.content)

    async def _chat(
        self, route: str, system: str, user: str, ctx: TurnContext, max_tokens: int, **kwargs: Any
    ) -> Any:
        return await self._gateway.chat(
            route,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            request_id=ctx.request_id,
            user_id=ctx.user_id,
            budget=ctx.budget,
            max_tokens=max_tokens,
            **kwargs,
        )

    @staticmethod
    def _content(response: Any) -> str:
        content = (response.choices[0].message.content or "").strip()
        if not content:
            raise ValueError("empty model reply")
        return content
