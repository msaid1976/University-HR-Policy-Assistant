"""Admin approval of new or flagged policy documents, as a small paused LangGraph run.

An uploaded document is stored as ``pending`` (never searchable). A run of this graph pauses
at ``await_approval`` and the review service opens a ``document`` review. Approve publishes the
version (which retires the version it replaces); reject archives it. A document the
ingestion scan held (``held_reason``) can only be released this way.

Each upload's run has its own thread id (``doc-…``), separate from conversation threads:
conversation routes only serve threads that have an ``owner_id``, which these never have.
"""

from __future__ import annotations

from typing import Any, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from hr_assistant.hitl.service import ReviewRequest, StaleReviewError, paused_checkpoint
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

DURABILITY = "exit"


class DocumentReviewState(TypedDict, total=False):
    doc_id: str
    version: int
    title: str
    held_reason: str
    decision: str
    status: str


def document_subject(doc_id: str, version: int) -> str:
    return f"doc:{doc_id}:v{version}"


def build_document_graph(ingestion: Any, *, checkpointer: Any) -> Any:
    async def await_approval(state: DocumentReviewState) -> dict:
        decision = interrupt(
            {
                "kind": "document",
                "doc_id": state["doc_id"],
                "version": state["version"],
                "held_reason": state.get("held_reason") or "",
            }
        )
        action = decision.get("action") if isinstance(decision, dict) else None
        return {"decision": "approve" if action == "approve" else "reject"}

    async def apply(state: DocumentReviewState) -> dict:
        if state["decision"] == "approve":
            publish = getattr(ingestion, "publish_approved", ingestion.publish)
            try:
                await publish(state["doc_id"], state["version"])
            except ValueError as exc:
                if type(exc).__name__ != "WithdrawnVersionError":
                    raise
                raise StaleReviewError("the version was withdrawn") from exc
            return {"status": "published"}
        await ingestion.archive(state["doc_id"], state["version"])
        return {"status": "archived"}

    graph = StateGraph(DocumentReviewState)
    graph.add_node("await_approval", await_approval)
    graph.add_node("apply", apply)
    graph.add_edge(START, "await_approval")
    graph.add_edge("await_approval", "apply")
    graph.add_edge("apply", END)
    return graph.compile(checkpointer=checkpointer)


class DocumentApprovals:
    def __init__(self, graph: Any, reviews: Any, audit: Any = None) -> None:
        self._graph = graph
        self._reviews = reviews
        self._audit = audit  # Stage 9: records each publish or withdrawal

    async def submit(self, result: Any, *, actor: str, request_id: str, note: str = "") -> Any:
        """Open an approval for a stored ``pending`` version (one open review per version)."""
        meta = result.metadata
        subject = document_subject(meta.doc_id, meta.version)
        existing = await self._reviews.open_for(subject)
        if existing is not None:
            return existing
        thread_id = f"doc-{uuid4().hex}"
        config = {"configurable": {"thread_id": thread_id}}
        await self._graph.ainvoke(
            {
                "doc_id": meta.doc_id,
                "version": meta.version,
                "title": meta.title,
                "held_reason": result.held_reason or "",
            },
            config,
            durability=DURABILITY,
        )
        state = await self._graph.aget_state(config)
        pause = state.interrupts[0]
        return await self._reviews.open(
            ReviewRequest(
                kind="document",
                reason=result.held_reason or "new_document",
                thread_id=thread_id,
                subject=subject,
                owner_id=actor,
                interrupt_id=pause.id,
                # What the approver decides on, including who will see it.
                question=f"{meta.title} (version {meta.version}, {meta.language}){note}",
                draft="",
                request_id=request_id,
            )
        )

    async def resume(self, review: Any, decision: dict[str, Any]) -> str | None:
        """The review service's resumer for document reviews."""
        config = {"configurable": {"thread_id": review.thread_id}}
        paused = await paused_checkpoint(self._graph, config, review.interrupt_id)
        if paused is None:
            raise StaleReviewError("document approval is not waiting")
        await self._graph.ainvoke(Command(resume=decision), paused.config, durability=DURABILITY)
        if self._audit is not None:
            await self._audit.record_safely(
                "publish",
                actor=review.decided_by or "",
                subject=review.subject,
                request_id=review.request_id,
                outcome="published" if decision.get("action") == "approve" else "archived",
            )
        logger.info("document review applied review_id=%s action=%s", review.id, decision.get("action"))
        return None
