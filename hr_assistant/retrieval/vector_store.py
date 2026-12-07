"""Async Qdrant repository for the versioned hybrid HR-policy collection.

Qdrant is the single source of truth for document state: every chunk carries
``doc_id``, ``version``, ``sha256`` and ``status``, so idempotency and version
replacement survive restarts and work across workers.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from qdrant_client.models import (
    DatetimeRange,
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    PointIdsList,
    PointStruct,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from hr_assistant.core.settings import Settings

SCROLL_PAGE = 256
VERSION_FIELDS = ["version", "sha256", "status", "effective_from", "effective_to", "held_reason"]
# Stage 9: what retention needs to know about each stored version.
INVENTORY_FIELDS = ["doc_id", "version", "status", "effective_from", "effective_to"]
CATALOGUE_FIELDS = [
    "doc_id",
    "version",
    "title",
    "status",
    "language",
    "effective_from",
    "effective_to",
    "held_reason",
    "audience",
    "sha256",
    "source_name",
]
INVENTORY_FIELDS += ["stored_at", "status_changed_at"]


def utc_today() -> date:
    """The one clock for effective dates: ingestion defaults and the search filter agree."""
    return datetime.now(UTC).date()


class QdrantRepository:
    """Owns the ``hr_policy_v2`` collection without ever deleting it."""

    DENSE_VECTOR = "dense"
    SPARSE_VECTOR = "bm25"
    PAYLOAD_INDEXES = {
        "doc_id": PayloadSchemaType.KEYWORD,
        "version": PayloadSchemaType.INTEGER,
        "status": PayloadSchemaType.KEYWORD,
        "sha256": PayloadSchemaType.KEYWORD,
        "audience.country": PayloadSchemaType.KEYWORD,
        "audience.department": PayloadSchemaType.KEYWORD,
        "audience.grade": PayloadSchemaType.KEYWORD,
        "audience.employment_type": PayloadSchemaType.KEYWORD,
        "effective_from": PayloadSchemaType.DATETIME,
        "effective_to": PayloadSchemaType.DATETIME,
    }

    def __init__(self, client: Any, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self.collection_name = settings.qdrant_v2_collection_name

    async def ensure_collection(self) -> None:
        """Create the collection and payload indexes if absent; never drop data."""
        if not await self._client.collection_exists(self.collection_name):
            await self._client.create_collection(
                collection_name=self.collection_name,
                vectors_config={
                    self.DENSE_VECTOR: VectorParams(
                        size=self._settings.jina_embedding_dimensions, distance=Distance.COSINE
                    )
                },
                sparse_vectors_config={self.SPARSE_VECTOR: SparseVectorParams(modifier=Modifier.IDF)},
            )
        for field_name, field_schema in self.PAYLOAD_INDEXES.items():
            await self._client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field_name,
                field_schema=field_schema,
                wait=True,
            )

    async def upsert(self, points: Sequence[PointStruct]) -> None:
        if points:
            await self._client.upsert(collection_name=self.collection_name, points=list(points), wait=True)

    async def document_versions(self, doc_id: str) -> list[dict[str, Any]]:
        """Distinct ``{version, sha256, status, effective_from, effective_to}`` rows for one document."""
        rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.collection_name,
                scroll_filter=_version_filter(doc_id),
                with_payload=VERSION_FIELDS,
                with_vectors=False,
                limit=SCROLL_PAGE,
                offset=offset,
            )
            for point in points:
                payload = point.payload or {}
                row = {field: payload.get(field) for field in VERSION_FIELDS}
                rows[tuple(row.values())] = row
            if offset is None:
                return list(rows.values())

    async def schedule(self, doc_id: str) -> list[dict[str, Any]]:
        """One row per version with what the publication timeline needs."""
        fields = ["version", "status", "effective_from", "effective_to", "own_effective_to", "end_saved"]
        rows: dict[int, dict[str, Any]] = {}
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.collection_name,
                scroll_filter=_version_filter(doc_id),
                with_payload=fields,
                with_vectors=False,
                limit=SCROLL_PAGE,
                offset=offset,
            )
            for point in points:
                payload = point.payload or {}
                rows[int(payload["version"])] = {field: payload.get(field) for field in fields}
            if offset is None:
                return list(rows.values())

    async def set_schedule(self, doc_id: str, version: int, end: date | None, own_end: date | None) -> None:
        """The version's end on the timeline, keeping its own end date beside it."""
        await self._client.set_payload(
            collection_name=self.collection_name,
            payload={
                "effective_to": end.isoformat() if end else None,
                "own_effective_to": own_end.isoformat() if own_end else None,
                "end_saved": True,
            },
            points=FilterSelector(filter=_version_filter(doc_id, version)),
            wait=True,
        )

    async def version_audience(self, doc_id: str, version: int) -> dict[str, Any] | None:
        """The audience stored with one version, or None."""
        points, _ = await self._client.scroll(
            collection_name=self.collection_name,
            scroll_filter=_version_filter(doc_id, version),
            with_payload=["audience"],
            with_vectors=False,
            limit=1,
        )
        return (points[0].payload or {}).get("audience") if points else None

    async def inventory(self) -> list[dict[str, Any]]:
        """One row per stored document version (Stage 9 retention)."""
        rows: dict[tuple[str, int], dict[str, Any]] = {}
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.collection_name,
                with_payload=INVENTORY_FIELDS,
                with_vectors=False,
                limit=SCROLL_PAGE,
                offset=offset,
            )
            for point in points:
                payload = point.payload or {}
                if payload.get("doc_id") is None or payload.get("version") is None:
                    continue
                row = {field: payload.get(field) for field in INVENTORY_FIELDS}
                rows[(str(row["doc_id"]), int(row["version"]))] = row
            if offset is None:
                return list(rows.values())

    async def catalogue(self) -> list[dict[str, Any]]:
        """One row per stored document version, with what an admin needs to recognise it."""
        rows: dict[tuple[str, int], dict[str, Any]] = {}
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.collection_name,
                with_payload=CATALOGUE_FIELDS,
                with_vectors=False,
                limit=SCROLL_PAGE,
                offset=offset,
            )
            for point in points:
                payload = point.payload or {}
                if payload.get("doc_id") is None or payload.get("version") is None:
                    continue
                row = {field: payload.get(field) for field in CATALOGUE_FIELDS}
                rows[(str(row["doc_id"]), int(row["version"]))] = row
            if offset is None:
                return list(rows.values())

    async def set_status(self, doc_id: str, version: int, status: str) -> None:
        await self._client.set_payload(
            collection_name=self.collection_name,
            payload={"status": status, "status_changed_at": datetime.now(UTC).isoformat()},
            points=FilterSelector(filter=_version_filter(doc_id, version)),
            wait=True,
        )

    async def stamp(self, doc_id: str, version: int, field: str, when: datetime) -> None:
        """Stage 9 retention: date a version that was stored before its dates were recorded."""
        if field not in ("stored_at", "status_changed_at"):
            raise ValueError(f"not a retention date field: {field}")
        await self._client.set_payload(
            collection_name=self.collection_name,
            payload={field: when.isoformat()},
            points=FilterSelector(filter=_version_filter(doc_id, version)),
            wait=True,
        )

    async def set_effective_to(self, doc_id: str, version: int, effective_to: date) -> None:
        await self._client.set_payload(
            collection_name=self.collection_name,
            payload={"effective_to": effective_to.isoformat()},
            points=FilterSelector(filter=_version_filter(doc_id, version)),
            wait=True,
        )

    async def delete_points(self, ids: Sequence[str]) -> None:
        if ids:
            await self._client.delete(
                collection_name=self.collection_name,
                points_selector=PointIdsList(points=list(ids)),
                wait=True,
            )

    async def remove_document_version(self, doc_id: str, version: int) -> None:
        """Remove one version's points only; the collection itself is never removed."""
        await self._client.delete(
            collection_name=self.collection_name,
            points_selector=FilterSelector(filter=_version_filter(doc_id, version)),
            wait=True,
        )

    @staticmethod
    def searchable_filter(today: date | None = None) -> Filter:
        """Published documents whose effective window includes today (UTC)."""
        now = datetime.combine(today or utc_today(), datetime.min.time(), tzinfo=UTC)
        return Filter(
            must=[
                FieldCondition(key="status", match=MatchValue(value="published")),
                FieldCondition(key="effective_from", range=DatetimeRange(lte=now)),
            ],
            must_not=[FieldCondition(key="effective_to", range=DatetimeRange(lt=now))],
        )

    async def query_dense(
        self, vector: Sequence[float], limit: int = 20, extra_filter: Filter | None = None
    ) -> list[Any]:
        result = await self._client.query_points(
            collection_name=self.collection_name,
            query=list(vector),
            using=self.DENSE_VECTOR,
            query_filter=self.combined_filter(extra_filter),
            limit=limit,
            with_payload=True,
        )
        return list(result.points)

    async def query_sparse(
        self,
        indices: Sequence[int],
        values: Sequence[float],
        limit: int = 20,
        extra_filter: Filter | None = None,
    ) -> list[Any]:
        result = await self._client.query_points(
            collection_name=self.collection_name,
            query=SparseVector(indices=list(indices), values=list(values)),
            using=self.SPARSE_VECTOR,
            query_filter=self.combined_filter(extra_filter),
            limit=limit,
            with_payload=True,
        )
        return list(result.points)

    @classmethod
    def combined_filter(cls, extra_filter: Filter | None = None) -> Filter:
        """Searchable filter AND the caller's filter (the user's audience filter)."""
        base = cls.searchable_filter()
        if extra_filter is None:
            return base
        return Filter(must=[*(base.must or []), extra_filter], must_not=base.must_not)


def _version_filter(doc_id: str, version: int | None = None) -> Filter:
    must = [FieldCondition(key="doc_id", match=MatchValue(value=doc_id))]
    if version is not None:
        must.append(FieldCondition(key="version", match=MatchValue(value=version)))
    return Filter(must=must)
