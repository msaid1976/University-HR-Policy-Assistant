"""Scripted graph adapters: the real graph, checkpointer, service and API run on top of these.

Only the I/O (models, retrieval) is faked. Guard calls go to the container's guard
factories, so a test can make the input or output guard block by replacing
``container.input_guardrails`` / ``container.output_guard``, exactly as for the real app.
The deterministic context scan is the real one.
"""

from __future__ import annotations

from typing import Any

from hr_assistant.graph.runtime import Assessment
from hr_assistant.guardrails.base import GuardResult
from hr_assistant.guardrails.heuristics import contains_injection

LEAVE_DOC = {
    "id": "c1",
    "doc_id": "leave-policy",
    "title": "Leave Policy",
    "version": 2,
    "effective_from": "2026-01-01",
    "page": None,
    "text": "Employees get 20 days of paid annual leave. Up to 5 unused days can be carried forward.",
    "score": 0.92,
}

LEAVE_CITATION = {
    "title": "Leave Policy (v2)",
    "url": "",
    "type": "private_kb",
    "document": "Leave Policy",
    "version": "2",
    "effective_from": "2026-01-01",
}


class FakeAdapters:
    def __init__(self, container: Any = None) -> None:
        self.container = container
        self.answer = "You get 20 days of paid annual leave per year."
        self.docs: list[dict[str, Any]] = [dict(LEAVE_DOC)]
        self.route_result: str | Exception = "kb"
        self.grades: list[str] = []  # consumed in order; "good" when empty
        self.grounded: list[bool] = []  # consumed in order; True when empty
        self.decisions: list[bool] = []  # judge's "decision" flag, consumed in order; False when empty
        self.contextualized: str | None = None  # None: return the question unchanged
        self.context_verdict: GuardResult | None = None
        self.generate_error: Exception | None = None
        self.retrieve_error: Exception | None = None
        self.calls: list[tuple[str, Any]] = []

    # The questions the answer model was asked (what most API tests assert on).
    @property
    def questions(self) -> list[str]:
        return [args for name, args in self.calls if name == "generate"]

    def called(self, name: str) -> list[Any]:
        return [args for call, args in self.calls if call == name]

    async def input_check(self, ctx):
        self.calls.append(("input_check", ctx.question))
        pipeline = self.container.input_guardrails(request_id=ctx.request_id, user_id=ctx.user_id)
        return await pipeline.check(ctx.question)

    async def contextualize(self, question, history, summary, ctx):
        self.calls.append(("contextualize", {"question": question, "history": history, "summary": summary}))
        return self.contextualized or question

    async def route(self, question, ctx):
        self.calls.append(("route", question))
        if isinstance(self.route_result, Exception):
            raise self.route_result
        return self.route_result

    async def retrieve(self, query, ctx):
        self.calls.append(("retrieve", query))
        if self.retrieve_error:
            raise self.retrieve_error
        return [dict(doc) for doc in self.docs]

    async def context_check(self, docs, question, ctx):
        self.calls.append(("context_check", len(docs)))
        kept = [doc for doc in docs if not contains_injection(doc["text"], document=True)]
        if self.context_verdict is not None and self.context_verdict.blocked:
            return [], self.context_verdict
        return kept, self.context_verdict

    async def grade(self, question, docs, ctx):
        self.calls.append(("grade", question))
        return self.grades.pop(0) if self.grades else "good"

    async def rewrite(self, question, ctx):
        self.calls.append(("rewrite", question))
        return f"{question} HR policy"

    async def generate(self, question, docs, summary, ctx, *, strict):
        self.calls.append(("generate", question))
        self.calls.append(("generate_strict", strict))
        if self.generate_error:
            raise self.generate_error
        return self.answer

    async def smalltalk(self, question, ctx):
        self.calls.append(("smalltalk", question))
        return "Hello! How can I help with HR policy today?"

    async def groundedness(self, answer, docs, ctx):
        self.calls.append(("groundedness", answer))
        return self.grounded.pop(0) if self.grounded else True

    async def assess(self, answer, docs, ctx):
        """The node's judge call: ``groundedness`` (so tests can replace it) plus the decision flag."""
        grounded = await self.groundedness(answer, docs, ctx)
        return Assessment(grounded=grounded, decision=self.decisions.pop(0) if self.decisions else False)

    async def output_check(self, answer, question, docs, ctx):
        self.calls.append(("output_check", {"answer": answer, "question": question, "docs": len(docs)}))
        guard = self.container.output_guard(request_id=ctx.request_id, user_id=ctx.user_id)
        context = "\n\n".join(doc["text"] for doc in docs)
        return await guard.check(answer, question=question, context=context)

    async def summarize(self, summary, transcript, ctx):
        self.calls.append(("summarize", transcript))
        return "Earlier: the employee asked about leave."

    # The answer cache is the real one (in memory) when the container provides it; graph tests
    # built without a container run with no cache (the node then skips it).
    def _answer_cache(self):
        if self.container is None or not hasattr(self.container, "answer_cache"):
            return None
        return self.container.answer_cache

    async def cache_get(self, question, ctx):
        cache = self._answer_cache()
        if cache is None:
            return None, None
        return await cache.lookup(question, user=ctx.user, preferences=ctx.preferences)

    async def cache_put(self, ref, question, answer, citations, docs):
        from hr_assistant.cache.response_cache import CacheRef

        await self._answer_cache().store(
            CacheRef(scope=ref["scope"], key=ref["key"], kb=ref["kb"]),
            question=question,
            answer=answer,
            citations=citations,
            docs=docs,
        )


class FakeEmbedder:
    """Deterministic offline embeddings: a hashed bag of words (64 dimensions).

    Questions that share almost all their words are close (cosine near 1), as with a real
    model, so the semantic cache can be tested without network.
    """

    DIMENSIONS = 64

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.documents: list[str] = []

    @classmethod
    def vector(cls, text: str) -> list[float]:
        import hashlib
        import re

        vector = [0.0] * cls.DIMENSIONS
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % cls.DIMENSIONS] += 1.0
        return vector

    async def embed_query(self, text):
        self.queries.append(text)
        return self.vector(text)

    async def embed_documents(self, texts):
        self.documents.extend(texts)
        return [self.vector(text) for text in texts]


class FakeIngestion:
    """Stands in for ``IngestionService``: records uploads and lifecycle changes, no Qdrant."""

    def __init__(self) -> None:
        self.ingested: list[dict[str, Any]] = []
        self.published: list[tuple[str, int]] = []
        self.archived: list[tuple[str, int]] = []
        self.status = "pending"  # the status the next ingest reports
        self.held_reason: str | None = None
        self.ingest_error: Exception | None = None
        self.publish_error: Exception | None = None

    async def ingest(
        self, path, *, title=None, language="en", claimed_mime=None, source_name=None, audience=None, **_
    ):
        from datetime import date

        from hr_assistant.ingestion.metadata import DocumentMetadata, document_id
        from hr_assistant.ingestion.service import IngestionResult

        if self.ingest_error:
            raise self.ingest_error
        self.ingested.append(
            {"name": source_name, "bytes": path.read_bytes(), "title": title, "mime": claimed_mime}
        )
        meta = DocumentMetadata(
            doc_id=document_id(source_name or path.name),
            version=1,
            sha256="0" * 64,
            **({"audience": audience} if audience else {}),
            title=title or "doc",
            effective_from=date(2026, 1, 1),
            language=language,
            status=self.status,
            held_reason=self.held_reason,
        )
        return IngestionResult(meta, 3, False, self.held_reason)

    async def publish(self, doc_id, version):
        if self.publish_error:
            raise self.publish_error
        self.published.append((doc_id, version))

    async def publish_approved(self, doc_id, version):
        await self.publish(doc_id, version)

    async def archive(self, doc_id, version):
        self.archived.append((doc_id, version))
