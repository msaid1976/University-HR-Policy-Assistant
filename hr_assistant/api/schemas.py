"""Request / response models for the public API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

THREAD_ID_PATTERN = r"^[A-Za-z0-9_-]{8,128}$"
REVIEW_ID_PATTERN = r"^[0-9a-f]{32}$"
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,200}$"


class ChatRequest(BaseModel):
    """An employee's question (validation ported from Code B).

    ``thread_id`` continues a conversation the server started earlier; omit it to start one.
    """

    question: str = Field(min_length=2, max_length=3000)
    thread_id: str | None = Field(default=None, pattern=THREAD_ID_PATTERN)

    @field_validator("question")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("question must contain at least 2 non-space characters")
        return value


class Citation(BaseModel):
    title: str  # includes the "(vN)" suffix
    url: str = ""
    type: str = "private_kb"
    # Stage 10. Empty on answers cached or saved before these were recorded.
    document: str = ""  # the title without the version
    version: str = ""
    effective_from: str = ""  # YYYY-MM-DD


class ChatResponse(BaseModel):
    answer: str
    source_used: str
    trace: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    request_id: str
    thread_id: str | None = None
    # Stage 6. "pending_review": the answer waits for HR; ``answer`` is a holding message.
    status: Literal["answered", "pending_review"] = "answered"
    review_id: str | None = None
    escalation_available: bool = False  # the employee may pass this question to HR
    message_id: str | None = None  # give feedback on this answer with this id
    # Stage 7: "exact" or "semantic" when the answer came from the answer cache.
    cached: Literal["exact", "semantic"] | None = None


class ThreadMessage(BaseModel):
    id: str | None = None
    role: Literal["user", "assistant"]
    content: str
    source_used: str = ""  # assistant messages saved since Stage 10
    citations: list[Citation] = Field(default_factory=list)
    review_decision: str = ""  # an HR reply: "approve", "edit" or "reject"


class ThreadResponse(BaseModel):
    thread_id: str
    messages: list[ThreadMessage]
    summary: str = ""
    pending_review: bool = False
    pending_question: str = ""  # the question waiting for HR (masked), while pending
    review_missing: bool = False  # pending, but the request has not reached HR yet
    escalation_available: bool = False


class ThreadSummary(BaseModel):
    thread_id: str
    title: str
    updated_at: str
    pending_review: bool = False


class ThreadList(BaseModel):
    threads: list[ThreadSummary]
    incomplete: bool = False  # some conversations could not be read


class FeedbackRequest(BaseModel):
    """👍 (1) / 👎 (-1) and/or "report wrong answer" on one answer of the caller's conversation."""

    thread_id: str = Field(pattern=THREAD_ID_PATTERN)
    message_id: str = Field(pattern=MESSAGE_ID_PATTERN)
    rating: Literal[-1, 0, 1] = 0
    report: bool = False
    comment: str = Field(default="", max_length=1000)


class FeedbackResponse(BaseModel):
    id: str
    eval_candidate: bool
    request_id: str


# ---- Admin (development/test only until Stage 11) --------------------------------------
class ReviewOut(BaseModel):
    id: str
    kind: str
    reason: str
    status: str
    question: str
    draft: str
    created_at: str
    due_at: str
    escalated_at: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    decision: str | None = None
    final_answer: str | None = None
    ticket_ref: str | None = None


class ReviewEdit(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


class AuditOut(BaseModel):
    actor: str
    action: str
    detail: str
    at: str


class DocumentUploadResponse(BaseModel):
    doc_id: str
    version: int
    status: str
    held_reason: str | None = None
    chunks: int
    review_id: str | None = None
    request_id: str


class DocumentOut(BaseModel):
    """One stored version of a policy document (admin document page)."""

    doc_id: str
    version: int
    title: str
    status: str
    language: str = ""
    effective_from: str = ""
    effective_to: str = ""
    held_reason: str = ""
    audience: dict[str, list[str]] = Field(default_factory=dict)


class WithdrawResponse(BaseModel):
    doc_id: str
    version: int
    status: Literal["archived"] = "archived"
    request_id: str


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str
    version: str
    environment: str


class DependencyState(BaseModel):
    ok: bool
    required: bool
    latency_ms: float
    detail: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    dependencies: dict[str, DependencyState]


class ErrorResponse(BaseModel):
    detail: str
    request_id: str | None = None


# ---- Stage 7: cost dashboard ---------------------------------------------------------------
class CostUser(BaseModel):
    user: str  # a keyed hash of the user id, never the id
    requests: int
    cost_usd: float


class CostDay(BaseModel):
    day: str
    requests: int
    cache_hits: int
    review_releases: int = 0  # answers released after an HR review (cost counted, not a request)
    online_evals: int = 0  # Stage 8 background groundedness checks (cost counted, not a request)
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    unpriced_calls: int
    users: int
    top_users: list[CostUser]


class CostReport(BaseModel):
    currency: Literal["USD"] = "USD"
    days: list[CostDay]
    prices: dict[str, tuple[float, float]]  # USD per 1M tokens, [input, output]


class ErasureResponse(BaseModel):
    """What ``DELETE /api/privacy/me`` removed, and what remains (Stage 9)."""

    conversations: int
    reviews: int
    feedback: int
    preferences: int
    cached_answers: int
    cost_days: int
    blocked_questions: int
    quota_counters_cleared: bool
    records_pseudonymised: int
    remains: list[str]
    request_id: str


class BlockedQuestionOut(BaseModel):
    """One question blocked as an attack, for an administrator to review."""

    id: str
    at: str
    user_id: str
    user_email: str
    user_active: bool | None  # None: no local account (for example company sign-in)
    request_id: str
    stage: str
    category: str
    question: str
    status: str
    decided_at: str


class BlockedVerdict(BaseModel):
    verdict: Literal["attack", "false_alarm"]
