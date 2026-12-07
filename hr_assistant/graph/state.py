"""Graph state and per-turn context (state ported from Code B's ``app/rag/state.py``).

What is checkpointed (``AgentState``) and what is not (``TurnContext``) is a security decision:

* ``AgentState`` is saved by the checkpointer after every step. It holds the conversation
  (``messages``, ``summary``) and the working fields of the current turn.
* ``TurnContext`` is passed as LangGraph's run ``context`` and is **never** saved. It holds
  the raw question, so text the input guard blocks is never written to the checkpoint store,
  plus the request budget and the caller's identity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.gateway.budget import RequestBudget

Route = Literal["kb", "smalltalk", "out_of_scope", "sensitive"]
Grade = Literal["good", "weak"]


class AgentState(TypedDict, total=False):
    # Conversation, kept across turns.
    messages: Annotated[list[AnyMessage], add_messages]
    summary: str
    owner_id: str
    # Current turn. ``load_memory`` resets these at the start of every turn.
    request_id: str
    user_ctx: dict[str, str]
    standalone_question: str
    query: str
    route: Route
    docs: list[dict[str, Any]]
    grade: Grade
    rewrites: int
    regenerations: int
    grounded: bool
    answer: str
    source_used: str
    citations: list[dict[str, str]]
    guard_verdicts: list[dict[str, Any]]
    trace: list[str]
    blocked: bool
    # Stage 6: human review. ``review`` is {"kind", "reason", "draft", "question"} while a turn
    # waits for HR; ``turn_question`` keeps the (already guarded) question across that pause,
    # because the run that resumes it has no request text of its own.
    sensitive: bool
    judge_failed: bool
    implies_decision: bool
    review: dict[str, str]
    review_decision: str
    turn_question: str
    # Kept across turns: the standalone question of the last "insufficient" answer, which the
    # employee may ask to escalate. Cleared by any other completed turn.
    escalation_offer: str
    # Stage 7: the answer cache for this turn: {"status", "scope", "key", "kb", "match"}.
    # Hashes only, never text. status: skip | miss | hit | stored | not_stored | error.
    cache: dict[str, Any]
    # The router's label when the cache lookup already asked it (a semantic hit it rejected).
    route_hint: str


@dataclass
class TurnContext:
    """Per-run data that must never be checkpointed."""

    question: str
    request_id: str
    user: UserProfile
    budget: RequestBudget
    preferences: dict[str, str] = field(default_factory=dict)
    escalate: bool = False  # the employee accepted escalation of their last unanswered question

    @property
    def user_id(self) -> str:
        return self.user.user_id


# Fields reset at the start of every turn, so nothing from the previous turn leaks in.
TURN_DEFAULTS: dict[str, Any] = {
    "standalone_question": "",
    "query": "",
    "route": "kb",
    "docs": [],
    "grade": "weak",
    "rewrites": 0,
    "regenerations": 0,
    "grounded": False,
    "answer": "",
    "source_used": "",
    "citations": [],
    "guard_verdicts": [],
    "trace": [],
    "blocked": False,
    "sensitive": False,
    "judge_failed": False,
    "implies_decision": False,
    "review": {},
    "review_decision": "",
    "turn_question": "",
    "cache": {},
    "route_hint": "",
}
