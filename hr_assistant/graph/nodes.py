"""Graph nodes and edge decisions (adapted from Code B's ``app/rag/workflow.py``).

Changes from Code B, by Plan decision or for safety:
* No web fallback: weak evidence leads to a query rewrite (at most ``graph_max_rewrites``)
  and then to ``insufficient``.
* The input guard runs before any other model sees the question, and the raw question is
  read from the run context, so blocked text is never checkpointed.
* Retrieved chunks pass the context guard; answers pass a groundedness check (one
  regeneration) and the output guard before they are released or saved.

Stage 6 (human review, ``HITL_ENABLED``): a turn that needs HR (see ``review_rules``) goes to
``request_review`` and pauses at ``human_review`` (LangGraph ``interrupt()``). The service
opens a review; an HR decision resumes the run with ``Command(resume=…)``. An approved or
edited answer still passes the output guard; a rejection gives a fixed reply.

Stage 7 (answer cache): ``cache_lookup`` runs after the input guard and contextualization; a
hit goes straight to ``save_memory``. ``cache_store`` runs after the output guard and stores
only answers that meet every rule in :meth:`GraphNodes.cache_skip_reason`.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from hr_assistant.cache.keys import is_personal
from hr_assistant.core.exceptions import BudgetExceededError, DependencyUnavailableError
from hr_assistant.core.settings import Settings
from hr_assistant.graph import review_rules
from hr_assistant.graph.runtime import Assessment, GraphAdapters
from hr_assistant.graph.state import TURN_DEFAULTS, AgentState, TurnContext
from hr_assistant.guardrails import REFUSAL_MESSAGE, GuardResult, self_harm_message
from hr_assistant.guardrails.model_guard import FAILED_CLOSED_RATIONALE
from hr_assistant.memory import conversation
from hr_assistant.observability.logger import get_logger
from hr_assistant.prompts.registry import PromptSet, active_prompts

logger = get_logger(__name__)

# Messages that clearly need no retrieval and no router call (English and Malay).
_SMALLTALK = re.compile(
    r"(?i)^\s*(?:hi|hello|hey|hai|helo|good\s+(?:morning|afternoon|evening)|selamat\s+(?:pagi|petang|malam)"
    r"|thanks?(?:\s+you)?|thank\s+you(?:\s+so\s+much)?|terima\s+kasih|ok(?:ay)?|bye|goodbye)[\s!.,]*$"
)


def _verdict(stage: str, result: GuardResult) -> dict[str, Any]:
    """What is kept about a guard verdict: never the rationale (it may quote the text).

    ``unavailable`` marks a block because the guard model could not be reached (fail closed),
    as opposed to a policy block: monitoring and the eval count the two apart (Stage 8).
    """
    return {
        "stage": stage,
        "verdict": result.verdict.value,
        "category": result.category,
        "unavailable": result.blocked and result.rationale == FAILED_CLOSED_RATIONALE,
        **({"assumed": True} if result.category_assumed else {}),
    }


def _iso_date(value: Any) -> str:
    """``YYYY-MM-DD`` from a stored date or timestamp, or "" if it is not one."""
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _citations(docs: list[dict[str, Any]]) -> list[dict[str, str]]:
    """One citation per document version. ``title`` keeps the "(vN)" suffix for text clients;
    ``document``, ``version`` and ``effective_from`` let the UI show each on its own (Stage 10)."""
    seen: set[tuple[str, Any]] = set()
    citations = []
    for doc in docs:
        key = (doc.get("doc_id") or doc.get("title"), doc.get("version"))
        if key in seen:
            continue
        seen.add(key)
        name = doc.get("title") or "HR policy"
        number = str(doc.get("version") or "")
        citations.append(
            {
                "title": f"{name} (v{number})" if number else name,
                "url": "",
                "type": "private_kb",
                "document": name,
                "version": number,
                "effective_from": _iso_date(doc.get("effective_from")),
            }
        )
    return citations


class GraphNodes:
    def __init__(self, adapters: GraphAdapters, settings: Settings, prompts: PromptSet | None = None) -> None:
        self.rt = adapters
        self.settings = settings
        self.p = prompts or active_prompts(settings)  # fixed replies of the selected prompt set

    # ---- 1. memory and input --------------------------------------------------
    async def load_memory(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        ctx = runtime.context
        update: dict[str, Any] = {
            **{
                key: (type(value)(value) if isinstance(value, list | dict) else value)
                for key, value in TURN_DEFAULTS.items()
            },
            "request_id": ctx.request_id,
            "user_ctx": ctx.user.model_dump(),
            "owner_id": state.get("owner_id") or ctx.user_id,
            "trace": ["Load memory"],
        }
        offer = state.get("escalation_offer") or ""
        if ctx.escalate and offer and self.settings.hitl_enabled:
            # The employee accepted the escalation offered after an "insufficient" answer.
            # The fixed request text needs no input guard; the offered question passed it.
            update.update(
                standalone_question=offer,
                query=offer,
                review={"reason": review_rules.USER_ESCALATION},
                trace=["Load memory", "Escalation to HR requested"],
            )
        return update

    def after_load(self, state: AgentState) -> str:
        if (state.get("review") or {}).get("reason") == review_rules.USER_ESCALATION:
            return "request_review"
        return "input_guardrails"

    async def input_guardrails(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        ctx = runtime.context
        result = await self.rt.input_check(ctx)
        update: dict[str, Any] = {
            "guard_verdicts": [_verdict("input", result)],
            "trace": [*state["trace"], "Input guard"],
        }
        if result.blocked:
            logger.warning("input guard blocked category=%s request_id=%s", result.category, ctx.request_id)
            self_harm = result.category == "self_harm"
            update.update(
                blocked=True,
                answer=self_harm_message(self.settings.support_contact) if self_harm else REFUSAL_MESSAGE,
                source_used="guardrails",
            )
        return update

    def after_input(self, state: AgentState) -> str:
        return "blocked" if state.get("blocked") else "contextualize"

    async def contextualize(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        ctx = runtime.context
        history = state.get("messages") or []
        # Nothing to resolve on a first turn; and "Thanks!" must stay small talk, not be
        # rewritten into an HR question from the history.
        if not history or _SMALLTALK.match(ctx.question):
            return {"standalone_question": ctx.question, "query": ctx.question}
        try:
            standalone = await self.rt.contextualize(
                ctx.question, conversation.recent_history(history), state.get("summary", ""), ctx
            )
            label = "Contextualize follow-up"
        except Exception as exc:  # noqa: BLE001 - a failed rewrite falls back to the raw question
            logger.warning("contextualize failed: %s request_id=%s", type(exc).__name__, ctx.request_id)
            standalone, label = ctx.question, "Contextualize skipped"
        return {"standalone_question": standalone, "query": standalone, "trace": [*state["trace"], label]}

    # ---- 1b. answer cache (Stage 7) ------------------------------------------------------
    def _cache_bypass(self, state: AgentState, ctx: TurnContext) -> str:
        """Why this turn must not use the answer cache at all, or ""."""
        if not self.settings.answer_cache_enabled:
            return "disabled"
        question = state.get("standalone_question") or ""
        texts = (question, ctx.question)
        if _SMALLTALK.match(question):
            return "smalltalk"
        if self.settings.hitl_enabled and any(review_rules.is_sensitive(text) for text in texts):
            return "sensitive"  # held for HR review, never answered from the cache
        if any(is_personal(text) for text in texts):
            return "personal"
        return ""

    async def cache_lookup(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        """Serve an earlier answer to the same (or a near-identical) question, if any.

        Runs after the input guard and before routing: a cached answer skips the router,
        retrieval, generation, the groundedness judge and the context and output guards. It is
        safe to skip them because the cached answer passed all of them for this same question
        in the same scope (knowledge-base version, prompts, model, audience, language).
        """
        ctx = runtime.context
        bypass = self._cache_bypass(state, ctx)
        if bypass:
            return {"cache": {"status": "skip", "reason": bypass}}
        try:
            hit, ref = await self.rt.cache_get(state["standalone_question"], ctx)
        except Exception as exc:  # noqa: BLE001 - a cache outage costs latency, never the answer
            logger.warning("answer cache lookup failed: %s request_id=%s", type(exc).__name__, ctx.request_id)
            return {"cache": {"status": "error"}, "trace": [*state["trace"], "Answer cache: unavailable"]}
        if ref is None:
            return {"cache": {"status": "skip", "reason": "disabled"}}
        if hit is None:
            return {"cache": ref.as_state(), "trace": [*state["trace"], "Answer cache: miss"]}
        if hit.match == "semantic":
            # A reworded question is a different question: the router must still agree it is an
            # ordinary knowledge-base question (not sensitive, small talk or out of scope), so a
            # rewording that needs HR review never gets the cached answer. Exact hits are the
            # same normalised question in the same scope, so they keep the stored routing.
            try:
                label = await self.rt.route(state["standalone_question"], ctx)
            except BudgetExceededError:
                raise
            except Exception as exc:  # noqa: BLE001 - unverified: answer normally, the route node retries
                logger.warning("router failed on a semantic cache hit: %s", type(exc).__name__)
                label = ""
            if label != "kb":
                ref.status = "miss"
                trace = [*state["trace"], "Answer cache: similar answer not used"]
                return {"cache": ref.as_state(), "route_hint": label, "trace": trace}
        logger.info("answer cache hit (%s) request_id=%s", hit.match, ctx.request_id)
        return {
            "cache": {**ref.as_state(), "entry": hit.key},
            "route": "kb",
            "answer": hit.answer,
            "citations": hit.citations,
            "docs": hit.docs,
            "grounded": True,
            "source_used": "private_kb",
            "trace": [*state["trace"], f"Answer cache: hit ({hit.match})"],
        }

    def after_cache(self, state: AgentState) -> str:
        return "save_memory" if (state.get("cache") or {}).get("status") == "hit" else "route"

    def cache_skip_reason(self, state: AgentState) -> str:
        """Why a finished answer must not be stored, or "" (store it).

        Only grounded, non-personal answers from the knowledge base that passed every guard,
        with no HR review and no personal decision, generated without conversation context.
        """
        verdicts = state.get("guard_verdicts") or []
        checks = (
            ((state.get("cache") or {}).get("status") != "miss", "not looked up"),
            (state.get("route") != "kb" or state.get("source_used") != "private_kb", "not a KB answer"),
            (not state.get("grounded"), "not grounded"),
            (bool(state.get("review_decision")) or bool(state.get("review")), "HR review"),
            (bool(state.get("sensitive")) or bool(state.get("implies_decision")), "sensitive"),
            (any(v.get("verdict") != "allow" for v in verdicts), "guard verdict"),
            (not any(v.get("stage") == "output" for v in verdicts), "no output check"),
            (not state.get("citations"), "no citations"),
            (bool(state.get("summary")), "conversation context"),
            (is_personal(state.get("answer") or ""), "personal"),
        )
        return next((reason for failed, reason in checks if failed), "")

    async def cache_store(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        cache = dict(state.get("cache") or {})
        if cache.get("status") != "miss":
            return {}
        reason = self.cache_skip_reason(state)
        if reason:
            return {"cache": {**cache, "status": "not_stored", "reason": reason}}
        try:
            await self.rt.cache_put(
                cache,
                state["standalone_question"],
                state["answer"],
                list(state.get("citations") or []),
                list(state.get("docs") or []),
            )
        except Exception as exc:  # noqa: BLE001 - the answer is delivered; caching is optional
            logger.warning("answer cache write failed: %s", type(exc).__name__)
            return {"cache": {**cache, "status": "error"}}
        stored = {**cache, "status": "stored", "entry": cache.get("key", "")}
        return {"cache": stored, "trace": [*state["trace"], "Answer cache: stored"]}

    # ---- 2. routing -------------------------------------------------------------
    async def route(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        question = state["standalone_question"]
        if _SMALLTALK.match(question):
            route = "smalltalk"
        elif state.get("route_hint"):
            route = state["route_hint"]  # the cache lookup already asked the router
        else:
            try:
                route = await self.rt.route(question, runtime.context)
            except BudgetExceededError:
                raise
            except Exception as exc:  # noqa: BLE001 - Plan: a parse error defaults to kb
                logger.warning("router failed: %s; defaulting to kb", type(exc).__name__)
                route = "kb"
        # A sensitive question is answered from the knowledge base, then held for HR review.
        # The deterministic patterns override any model label (a router that calls it small
        # talk or out of scope must not skip the review); only the greeting fast path is exempt.
        sensitive = False
        if self.settings.hitl_enabled and not _SMALLTALK.match(question):
            sensitive = route == "sensitive" or review_rules.is_sensitive(question)
            sensitive = sensitive or review_rules.is_sensitive(runtime.context.question)
        if sensitive or route == "sensitive":
            route = "kb"
        label = f"Route: {route}" + (" (sensitive)" if sensitive else "")
        return {"route": route, "sensitive": sensitive, "trace": [*state["trace"], label]}

    def after_route(self, state: AgentState) -> str:
        return {"smalltalk": "smalltalk", "out_of_scope": "out_of_scope"}.get(
            state["route"], "hybrid_retrieve"
        )

    # ---- 3. retrieval, context guard, evidence ---------------------------------
    async def hybrid_retrieve(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        docs = await self.rt.retrieve(state["query"], runtime.context)
        return {"docs": docs, "trace": [*state["trace"], f"Hybrid search + rerank: {len(docs)} chunks"]}

    async def context_guard(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        docs = state.get("docs") or []
        if not docs:
            return {"trace": [*state["trace"], "Context guard: nothing to check"]}
        kept, verdict = await self.rt.context_check(docs, state["standalone_question"], runtime.context)
        verdicts = list(state.get("guard_verdicts", []))
        if verdict is not None:
            verdicts.append(_verdict("context", verdict))
        label = f"Context guard: {len(kept)}/{len(docs)} chunks kept"
        return {"docs": kept, "guard_verdicts": verdicts, "trace": [*state["trace"], label]}

    async def grade_evidence(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        docs = state.get("docs") or []
        if not docs:
            grade = "weak"
        else:
            try:
                grade = await self.rt.grade(state["standalone_question"], docs, runtime.context)
            except BudgetExceededError:
                grade = "weak"
            except Exception as exc:  # noqa: BLE001 - groundedness and the output guard still check
                logger.warning("evidence grader failed: %s; continuing", type(exc).__name__)
                grade = "good"
        return {"grade": grade, "trace": [*state["trace"], f"Evidence: {grade}"]}

    def after_grade(self, state: AgentState) -> str:
        if state["grade"] == "good":
            return "generate"
        if state.get("rewrites", 0) < self.settings.graph_max_rewrites:
            return "rewrite"
        return "request_review" if self.review_reason(state) else "insufficient"

    async def rewrite(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        try:
            query = await self.rt.rewrite(state["standalone_question"], runtime.context)
        except Exception as exc:  # noqa: BLE001 - retry once more with the original question
            logger.warning("query rewrite failed: %s", type(exc).__name__)
            query = state["standalone_question"]
        return {
            "query": query,
            "rewrites": state.get("rewrites", 0) + 1,
            "trace": [*state["trace"], "Rewrite search query"],
        }

    # ---- 4. answer ----------------------------------------------------------------
    async def generate(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        strict = state.get("regenerations", 0) > 0
        try:
            answer = await self.rt.generate(
                state["standalone_question"],
                state["docs"],
                state.get("summary", ""),
                runtime.context,
                strict=strict,
            )
        except BudgetExceededError:
            return {"answer": "", "trace": [*state["trace"], "Generate: budget exhausted"]}
        return {
            "answer": answer,
            "trace": [*state["trace"], "Regenerate answer" if strict else "Generate answer"],
        }

    async def check_groundedness(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        answer = state.get("answer", "")
        assessment = Assessment(grounded=False)
        judge_failed = False
        if answer:
            try:
                assessment = await self.rt.assess(answer, state["docs"], runtime.context)
            except Exception as exc:  # noqa: BLE001 - an unverified answer is treated as ungrounded
                logger.warning("groundedness check failed: %s", type(exc).__name__)
                judge_failed = True
        grounded = assessment.grounded
        update: dict[str, Any] = {
            "grounded": grounded,
            "judge_failed": judge_failed,
            "implies_decision": bool(assessment.decision) or review_rules.implies_decision(answer),
            "trace": [*state["trace"], f"Groundedness: {'pass' if grounded else 'fail'}"],
        }
        if not grounded:
            update["regenerations"] = state.get("regenerations", 0) + 1
        return update

    def after_groundedness(self, state: AgentState) -> str:
        if state.get("grounded"):
            return "request_review" if self.review_reason(state) else "output_guardrails"
        if state.get("answer") and state.get("regenerations", 0) <= self.settings.graph_max_regenerations:
            return "generate"
        return "request_review" if self.review_reason(state) else "insufficient"

    # ---- 4b. human review (Stage 6) ------------------------------------------------------
    def review_reason(self, state: AgentState) -> str:
        """Why this turn needs HR, or "" (see ``review_rules`` for the priority order)."""
        if not self.settings.hitl_enabled:
            return ""
        requested = (state.get("review") or {}).get("reason")
        if requested == review_rules.USER_ESCALATION:
            return requested
        if state.get("sensitive"):
            return review_rules.SENSITIVE
        answer = state.get("answer") or ""
        if state.get("grounded"):
            return review_rules.DECISION if state.get("implies_decision") else ""
        # A draft the judge found ungrounded after the last regeneration. A judge outage is
        # not a grounding verdict, so it ends as "insufficient" rather than filling the queue.
        if answer and not state.get("judge_failed"):
            return review_rules.LOW_GROUNDING
        return ""

    async def request_review(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        reason = self.review_reason(state) or review_rules.USER_ESCALATION
        draft = "" if reason == review_rules.USER_ESCALATION else (state.get("answer") or "")
        return {
            "review": {
                "kind": "chat",
                "reason": reason,
                "draft": draft,
                "question": state.get("standalone_question") or "",
            },
            "turn_question": runtime.context.question,
            "trace": [*state["trace"], f"HR review requested: {reason}"],
        }

    async def human_review(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        review = state.get("review") or {}
        # Pauses the run until an HR decision resumes it. Nothing before this line has side
        # effects: LangGraph re-runs the node from the start when it resumes.
        decision = interrupt(
            {
                "kind": "chat",
                "reason": review.get("reason", ""),
                "question": review.get("question", ""),
                "draft": review.get("draft", ""),
            }
        )
        action = decision.get("action") if isinstance(decision, dict) else None
        edited = str(decision.get("answer") or "").strip() if isinstance(decision, dict) else ""
        if action == "approve" and review.get("draft"):
            answer = review["draft"]
        elif action == "edit" and edited:
            answer = edited[:4000]
        else:
            action, answer = "reject", self.p.REVIEW_REJECTED_ANSWER
        return {
            "answer": answer,
            # The draft stays in the review queue for the audit; the finished turn drops it.
            "review": {**review, "draft": ""},
            "review_decision": action,
            "source_used": "hr_review",
            "grounded": action == "approve" and bool(state.get("grounded")),
            "citations": [],
            "trace": [*state["trace"], f"HR review: {action}"],
        }

    def after_review(self, state: AgentState) -> str:
        return "save_memory" if state.get("review_decision") == "reject" else "output_guardrails"

    async def smalltalk(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        answer = await self.rt.smalltalk(state["standalone_question"], runtime.context)
        return {"answer": answer, "source_used": "direct", "trace": [*state["trace"], "Small talk"]}

    async def out_of_scope(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        return {
            "answer": self.p.OUT_OF_SCOPE_ANSWER,
            "source_used": "out_of_scope",
            "trace": [*state["trace"], "Out of scope"],
        }

    async def insufficient(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        return {
            "answer": self.p.INSUFFICIENT_ANSWER,
            "source_used": "insufficient_evidence",
            "grounded": False,
            "citations": [],
            "trace": [*state["trace"], "Insufficient evidence"],
        }

    async def output_guardrails(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        ctx = runtime.context
        docs = (state.get("docs") or []) if state.get("route") == "kb" else []
        result = await self.rt.output_check(state["answer"], state["standalone_question"], docs, ctx)
        verdicts = [*state.get("guard_verdicts", []), _verdict("output", result)]
        if result.blocked and state.get("review_decision") and result.rationale == FAILED_CLOSED_RATIONALE:
            # The guard model is unreachable while releasing an HR-reviewed answer. Replacing
            # HR's answer with a refusal would close the review for nothing: fail the resume
            # instead, so the review reopens and HR can retry (the review service returns 503).
            raise DependencyUnavailableError("output guard unavailable while releasing a reviewed answer")
        if result.blocked:
            logger.warning("output guard blocked category=%s request_id=%s", result.category, ctx.request_id)
            return {
                "answer": REFUSAL_MESSAGE,
                "source_used": "guardrails",
                "grounded": False,
                "citations": [],
                "guard_verdicts": verdicts,
                "trace": [*state["trace"], "Output guard: blocked"],
            }
        update: dict[str, Any] = {"guard_verdicts": verdicts, "trace": [*state["trace"], "Output guard"]}
        decision = state.get("review_decision")
        if decision:
            # Reviewed by HR: cite the policies only when HR approved the drafted answer.
            update.update(
                source_used="hr_review", citations=_citations(docs) if decision == "approve" else []
            )
        elif state.get("route") == "kb":
            update.update(source_used="private_kb", citations=_citations(docs))
        return update

    # ---- 5. memory -------------------------------------------------------------------
    async def save_memory(self, state: AgentState, runtime: Runtime[TurnContext]) -> dict:
        ctx = runtime.context
        # After an HR review the resuming run has no request text: the paused turn's question
        # was kept in ``turn_question``.
        question = state.get("turn_question") or ctx.question
        # A cached or newly cached answer remembers its cache entry (a hash), so a "wrong answer"
        # report can remove it from the cache for everyone (Stage 7).
        entry = (state.get("cache") or {}).get("entry")
        extra: dict[str, Any] = {"cache_entry": entry} if entry else {}
        # Kept with the answer so a reopened conversation shows its sources again (Stage 10).
        extra["source_used"] = state.get("source_used") or ""
        extra["citations"] = [dict(item) for item in state.get("citations") or []]
        if state.get("review_decision"):
            extra["review_decision"] = state["review_decision"]
        new = [
            HumanMessage(content=question),
            AIMessage(content=state.get("answer", ""), additional_kwargs=extra),
        ]
        stored = [*(state.get("messages") or []), *new]
        offer = ""
        if self.settings.hitl_enabled and state.get("source_used") == "insufficient_evidence":
            offer = state.get("standalone_question") or ""
        update: dict[str, Any] = {
            "messages": new,
            "escalation_offer": offer,
            "trace": [*state["trace"], "Save memory"],
        }
        budget = self.settings.memory_max_history_tokens
        trim = conversation.plan_trim(stored, budget)
        if not trim.needed:
            return update
        try:
            summary = await self.rt.summarize(
                state.get("summary", ""), conversation.transcript(trim.dropped), ctx
            )
        except Exception as exc:  # noqa: BLE001 - keep the history and retry the summary next turn
            logger.warning("summarizer failed: %s", type(exc).__name__)
            # Never drop turns silently. Only past a hard cap (3x the budget) is the history
            # trimmed without a summary, so a summarizer outage cannot grow it without bound.
            hard = conversation.plan_trim(stored, budget * 3)
            if hard.needed:
                update["messages"] = [*hard.removals(), *new]
            return update
        update["messages"] = [*trim.removals(), *new]
        update["summary"] = summary
        return update
