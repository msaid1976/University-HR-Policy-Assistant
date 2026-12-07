"""Validation, lifecycle and version replacement for policy documents.

Lifecycle: ``pending → published → archived``. All state lives in Qdrant
(see ``QdrantRepository``), so these rules hold across restarts and workers:

* Same document, same version, same content → no-op. ``status=None`` keeps the
  stored status; an explicit status is applied.
* Same version, different content → rejected; publish edited content as a new version.
* ``version=None`` → reuse the stored version if the content is unchanged, else ``max + 1``.
* A file with no extractable text is rejected before anything is written.
* Publishing a version that is effective today removes every *other published*
  version, so 0 chunks of the replaced version remain. Publishing a version
  that starts in the future only ends the current version the day before
  (``effective_to``), so the policy in force stays searchable until then.
* Concurrent ingests of one document are serialised per process (lock per
  ``doc_id``); across workers, a post-write check rolls back a version clash.
* Stage 7: after every write (new version, status change) ``on_change`` is awaited; the
  container passes the answer cache's ``invalidate``. Its errors propagate, so a publish
  whose cache invalidation failed is reported and can be retried (it is idempotent).
"""

from __future__ import annotations

import asyncio
import functools
import zipfile
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import anyio
from langchain_core.documents import Document
from qdrant_client.models import PointStruct, SparseVector

from hr_assistant.core.coordination import RedisCoordinator, guarded
from hr_assistant.core.settings import Settings
from hr_assistant.guardrails.heuristics import contains_injection
from hr_assistant.ingestion.loaders import SUPPORTED_SUFFIXES, load_file_async
from hr_assistant.ingestion.metadata import Audience, DocumentMetadata, chunk_id, document_id, sha256_bytes
from hr_assistant.ingestion.splitter import split_documents
from hr_assistant.retrieval.vector_store import utc_today

LIFECYCLE = ("pending", "published", "archived")
MIME_ALIASES = {
    ".txt": {"text/plain"},
    ".md": {"text/markdown", "text/x-markdown", "text/plain"},
    ".pdf": {"application/pdf"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
}
ZIP_SIGNATURE = b"PK\x03\x04"
PDF_SIGNATURE = b"%PDF-"
DOCX_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
DOCX_MAX_COMPRESSION_RATIO = 100


class DocumentRepository(Protocol):
    async def upsert(self, points: Sequence[PointStruct]) -> None: ...
    async def delete_points(self, ids: Sequence[str]) -> None: ...
    async def document_versions(self, doc_id: str) -> list[dict[str, Any]]: ...
    async def set_status(self, doc_id: str, version: int, status: str) -> None: ...
    async def set_effective_to(self, doc_id: str, version: int, effective_to: date) -> None: ...
    async def remove_document_version(self, doc_id: str, version: int) -> None: ...


class DenseEmbedder(Protocol):
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...


class SparseEncoder(Protocol):
    async def embed_documents(self, texts: Sequence[str]) -> list[tuple[list[int], list[float]]]: ...


@dataclass(frozen=True)
class IngestionResult:
    metadata: DocumentMetadata
    chunk_count: int
    idempotent: bool
    held_reason: str | None = None


class VersionConflictError(ValueError):
    """Another upload wrote different content to the same version at the same time."""


class WithdrawnVersionError(ValueError):
    """The version was withdrawn while its approval was being decided."""


class MetadataConflictError(ValueError):
    """The identical file is already stored with different dates or audience."""


class IngestionService:
    """Turns a validated upload into versioned dense + BM25 Qdrant points.

    Create one instance per process (the container owns it in Stage 6), so the
    per-document locks are shared by every caller.
    """

    def __init__(
        self,
        repository: DocumentRepository,
        settings: Settings,
        *,
        dense_embedder: DenseEmbedder,
        sparse_encoder: SparseEncoder,
        on_change: Callable[[], Awaitable[object]] | None = None,
        coordinator: RedisCoordinator | None = None,
    ) -> None:
        self._coordinator = coordinator  # Stage 12: set when several instances run
        self._repository = repository
        self._on_change = on_change
        self._settings = settings
        self._dense = dense_embedder
        self._sparse = sparse_encoder
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _lock(self, doc_id: str) -> Any:
        """One writer per document, across instances too."""
        return guarded(self._locks[doc_id], self._coordinator, f"document:{doc_id}")

    # ------------------------------------------------------------------ validation
    def validate_upload(self, path: Path, claimed_mime: str | None = None) -> bytes:
        """Blocking: check type, size, MIME claim, signature and DOCX expansion; return the bytes."""
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise ValueError("unsupported file type")
        if path.stat().st_size > self._settings.ingestion_max_upload_bytes:
            raise ValueError("document exceeds upload size limit")
        if claimed_mime and claimed_mime.split(";")[0].strip().lower() not in MIME_ALIASES[suffix]:
            raise ValueError("file MIME type does not match its extension")
        contents = path.read_bytes()
        if suffix == ".pdf" and not contents.startswith(PDF_SIGNATURE):
            raise ValueError("invalid PDF signature")
        if suffix == ".docx":
            if not contents.startswith(ZIP_SIGNATURE):
                raise ValueError("invalid DOCX signature")
            _check_docx_expansion(path, len(contents))
        if suffix in {".txt", ".md"}:
            try:
                contents.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("text documents must be UTF-8") from exc
        return contents

    # ------------------------------------------------------------------ ingestion
    async def ingest(
        self,
        path: Path,
        *,
        version: int | None = None,
        status: str | None = None,
        title: str | None = None,
        audience: Audience | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        language: str = "en",
        claimed_mime: str | None = None,
        source_name: str | None = None,
        doc_id: str | None = None,
    ) -> IngestionResult:
        """Store a document version. ``status=None`` keeps the stored status (``pending`` if new)."""
        if status is not None and status not in LIFECYCLE:
            raise ValueError("invalid document lifecycle status")
        contents = await anyio.to_thread.run_sync(self.validate_upload, path, claimed_mime)
        # ``doc_id``: a new version of that document, whatever the file is called (Stage 11).
        doc_id = doc_id or document_id(source_name or path.name)
        digest = sha256_bytes(contents)
        async with self._lock(doc_id):
            existing = await self._repository.document_versions(doc_id)
            version = self._resolve_version(existing, version, digest)
            stored = [row for row in existing if row["version"] == version]
            if stored:  # identical content already stored for this version
                await self._check_same_metadata(
                    doc_id, version, stored[0], audience, effective_from, effective_to
                )
                stored_status = stored[0]["status"]
                target = status or stored_status
                held_reason = stored[0].get("held_reason")
                if held_reason and status == "published":
                    # Only an explicit publish() by an HR reviewer releases a held document,
                    # and a re-upload never takes an already released one back down.
                    target = stored_status
                if any(row["status"] != target for row in stored) or target == "published":
                    # Also re-runs retirement, so a retry after a failed cleanup converges.
                    await self._apply_status(doc_id, version, target, existing)
                meta = self._metadata(
                    doc_id,
                    version,
                    digest,
                    path,
                    target,
                    title,
                    audience,
                    _as_date(stored[0].get("effective_from")) or effective_from,
                    _as_date(stored[0].get("effective_to")) or effective_to,
                    language,
                    held_reason,
                )
                return IngestionResult(meta, 0, True, held_reason)

            chunks = split_documents(await load_file_async(path), self._settings)
            texts = [chunk.page_content for chunk in chunks if chunk.page_content.strip()]
            if not texts:
                raise ValueError("document has no extractable text")
            chunks = [chunk for chunk in chunks if chunk.page_content.strip()]
            dense, sparse = await asyncio.gather(
                self._dense.embed_documents(texts), self._sparse.embed_documents(texts)
            )
            if not (len(dense) == len(sparse) == len(chunks)):
                raise RuntimeError("embedding count does not match chunk count")
            # Retrieved content is untrusted. A document containing instructions
            # for the assistant is held for HR review rather than published.
            target = status or "pending"
            held_reason = None
            # Scanned in a worker thread: a document can be megabytes long.
            injected = await anyio.to_thread.run_sync(
                functools.partial(contains_injection, "\n".join(texts), document=True)
            )
            if injected:
                target = "pending"
                held_reason = "prompt_injection"
            meta = self._metadata(
                doc_id,
                version,
                digest,
                path,
                target,
                title,
                audience,
                effective_from,
                effective_to,
                language,
                held_reason,
            )
            meta = meta.model_copy(update={"source_name": (source_name or path.name).casefold()})
            points = [self._point(chunk, dense[i], sparse[i], meta, i) for i, chunk in enumerate(chunks)]
            # Insert first, then retire: there is never a moment with no published version.
            # Once anything may have been written, cached answers are invalidated even if a later
            # step fails, so a half-finished publish never leaves old answers being served.
            try:
                await self._repository.upsert(points)
                await self._check_no_clash(doc_id, version, digest, [str(point.id) for point in points])
                if target == "published":
                    await self._retire_other_published(
                        doc_id, keep=version, starts=meta.effective_from, existing=existing
                    )
            finally:
                await self._changed()
            return IngestionResult(meta, len(points), False, held_reason)

    async def _check_same_metadata(
        self,
        doc_id: str,
        version: int,
        stored: dict[str, Any],
        audience: Audience | None,
        effective_from: date | None,
        effective_to: date | None,
    ) -> None:
        """Re-uploading identical content changes nothing, so asking for other dates or another
        audience must fail loudly instead of appearing to work."""
        changed = (
            effective_from is not None and _as_date(stored.get("effective_from")) != effective_from
        ) or (effective_to is not None and _as_date(stored.get("effective_to")) != effective_to)
        read = getattr(self._repository, "version_audience", None)
        if audience is not None and read is not None:
            current = await read(doc_id, version)
            changed = changed or (current is not None and Audience(**current) != audience)
        if changed:
            raise MetadataConflictError("identical content is stored with different dates or audience")

    # ------------------------------------------------------------------ lifecycle
    async def publish(self, doc_id: str, version: int) -> None:
        await self.set_status(doc_id, version, "published")

    async def publish_approved(self, doc_id: str, version: int) -> None:
        """Publish after approval, unless the version was withdrawn in the meantime."""
        async with self._lock(doc_id):
            existing = await self._repository.document_versions(doc_id)
            rows = [row for row in existing if row["version"] == version]
            if not rows:
                raise ValueError("document version not found")
            if all(row["status"] == "archived" for row in rows):
                raise WithdrawnVersionError("the version was withdrawn")
            await self._apply_status(doc_id, version, "published", existing, approval=True)

    async def archive(self, doc_id: str, version: int) -> None:
        """Take a version out of use, with its own end date put back (so approving it again
        starts clean). If it had not started yet, the other scheduled versions close the gap.
        Every step is repeated on a retry, so a half-finished withdrawal can be completed."""
        async with self._lock(doc_id):
            existing = await self._repository.document_versions(doc_id)
            rows = [row for row in existing if row["version"] == version]
            if not rows:
                raise ValueError("document version not found")
            starts = _as_date(rows[0].get("effective_from"))
            try:
                await self._repository.set_status(doc_id, version, "archived")
                await self._restore_own_end(doc_id, version)
                if starts is not None and starts > utc_today():
                    await self._reschedule(doc_id)
            finally:
                await self._changed()

    async def _restore_own_end(self, doc_id: str, version: int) -> None:
        """Replace an end date the timeline set with the version's own."""
        for row in await self._repository.schedule(doc_id):
            if row["version"] == version and row.get("end_saved"):
                own = _as_date(row.get("own_effective_to"))
                if own != _as_date(row.get("effective_to")):
                    await self._repository.set_schedule(doc_id, version, own, own)

    async def _reschedule(self, doc_id: str) -> None:
        """Published versions form a timeline by start date: each ends on the earlier of its
        own end date and the day before the next one starts. Its own end date is remembered,
        so the timeline can be rebuilt when a scheduled version is added or withdrawn. A
        version that has already ended never comes back."""
        today = utc_today()
        timeline = sorted(
            (row for row in await self._repository.schedule(doc_id) if row["status"] == "published"),
            key=lambda row: (_as_date(row.get("effective_from")) or date.min, row["version"]),
        )
        for position, row in enumerate(timeline):
            current = _as_date(row.get("effective_to"))
            if current is not None and current < today:
                continue
            own = _as_date(row.get("own_effective_to")) if row.get("end_saved") else current
            later = timeline[position + 1 : position + 2]
            ends = [own] if own else []
            if later and (start := _as_date(later[0].get("effective_from"))) is not None:
                ends.append(start - timedelta(days=1))
            end = min(ends, default=None)
            if end != current or not row.get("end_saved"):
                await self._repository.set_schedule(doc_id, row["version"], end, own)

    async def set_status(self, doc_id: str, version: int, status: str) -> None:
        if status not in LIFECYCLE:
            raise ValueError("invalid document lifecycle status")
        async with self._lock(doc_id):
            existing = await self._repository.document_versions(doc_id)
            if not any(row["version"] == version for row in existing):
                raise ValueError("document version not found")
            await self._apply_status(doc_id, version, status, existing)

    async def purge_version(self, doc_id: str, version: int) -> None:
        """Stage 9 retention: delete an expired version's chunks and invalidate cached answers."""
        async with self._lock(doc_id):
            try:
                await self._repository.remove_document_version(doc_id, version)
            finally:
                await self._changed()

    async def _changed(self) -> None:
        """The knowledge base changed: invalidate cached answers (Stage 7)."""
        if self._on_change is not None:
            await self._on_change()

    async def _apply_status(
        self,
        doc_id: str,
        version: int,
        status: str,
        existing: list[dict[str, Any]],
        *,
        approval: bool = False,
    ) -> None:
        try:
            await self._repository.set_status(doc_id, version, status)
            if status == "published":
                starts = next(
                    (_as_date(row.get("effective_from")) for row in existing if row["version"] == version),
                    None,
                )
                await self._retire_other_published(
                    doc_id, keep=version, starts=starts, existing=existing, approval=approval
                )
        finally:
            await self._changed()  # even after a partial failure (see ``ingest``)

    async def _retire_other_published(
        self,
        doc_id: str,
        *,
        keep: int,
        starts: date | None,
        existing: list[dict[str, Any]],
        approval: bool = False,
    ) -> None:
        """A future version is placed on the timeline, so the policy in force stays searchable
        until it starts. A version newly published for today removes every other published one;
        publishing an already published version again (a re-upload, a retry) removes only
        versions that come before it, never a scheduled one."""
        if starts is not None and starts > utc_today():
            await self._reschedule(doc_id)
            return
        kept = [row for row in existing if row["version"] == keep]
        # An approval is always a new publication, also when it is retried after a failure.
        again = not approval and bool(kept) and all(row["status"] == "published" for row in kept)
        others = [row for row in existing if row["status"] == "published" and row["version"] != keep]
        if again:
            order = (starts or date.min, keep)
            others = [
                row
                for row in others
                if (_as_date(row.get("effective_from")) or date.min, row["version"]) < order
            ]
        for old_version in sorted({row["version"] for row in others}):
            await self._repository.remove_document_version(doc_id, old_version)
        await self._restore_own_end(doc_id, keep)
        await self._reschedule(doc_id)

    async def _check_no_clash(self, doc_id: str, version: int, digest: str, own_ids: list[str]) -> None:
        """Roll back our points if another worker stored different content as the same version."""
        rows = await self._repository.document_versions(doc_id)
        if any(row["version"] == version and row["sha256"] != digest for row in rows):
            await self._repository.delete_points(own_ids)
            raise VersionConflictError(
                f"version {version} was written concurrently with different content; retry"
            )

    @staticmethod
    def _resolve_version(existing: list[dict[str, Any]], requested: int | None, digest: str) -> int:
        if requested is not None:
            if any(row["version"] == requested and row["sha256"] != digest for row in existing):
                raise ValueError(
                    f"version {requested} already exists with different content; publish it as a new version"
                )
            return requested
        same = [row["version"] for row in existing if row["sha256"] == digest]
        if same:
            return max(same)
        return max((row["version"] for row in existing), default=0) + 1

    @staticmethod
    def _metadata(
        doc_id: str,
        version: int,
        digest: str,
        path: Path,
        status: str,
        title: str | None,
        audience: Audience | None,
        effective_from: date | None,
        effective_to: date | None,
        language: str,
        held_reason: str | None = None,
    ) -> DocumentMetadata:
        return DocumentMetadata(
            doc_id=doc_id,
            version=version,
            sha256=digest,
            title=title or path.stem,
            audience=audience or Audience(),
            effective_from=effective_from or utc_today(),
            effective_to=effective_to,
            language=language,
            status=status,
            held_reason=held_reason,
        )

    @staticmethod
    def _point(
        chunk: Document,
        dense: list[float],
        sparse: tuple[list[int], list[float]],
        metadata: DocumentMetadata,
        ordinal: int,
    ) -> PointStruct:
        page = chunk.metadata.get("page")
        payload = metadata.model_dump(mode="json")
        payload.update({"page": page, "text": chunk.page_content})
        payload["stored_at"] = datetime.now(UTC).isoformat()  # Stage 9: the upload's age
        indices, values = sparse
        return PointStruct(
            id=chunk_id(metadata.doc_id, metadata.version, page, ordinal, chunk.page_content),
            vector={"dense": dense, "bm25": SparseVector(indices=indices, values=values)},
            payload=payload,
        )


def _as_date(value: Any) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _check_docx_expansion(path: Path, compressed_size: int) -> None:
    """Reject zip bombs: cap the total uncompressed size and the compression ratio."""
    try:
        with zipfile.ZipFile(path) as archive:
            total = sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid DOCX archive") from exc
    if total > DOCX_MAX_UNCOMPRESSED_BYTES or total > DOCX_MAX_COMPRESSION_RATIO * max(compressed_size, 1):
        raise ValueError("DOCX expands beyond the allowed size")
