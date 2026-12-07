"""Module-level pieces shared by the parts of AppContainer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from hr_assistant.observability.logger import get_logger

if TYPE_CHECKING:
    from hr_assistant.core.container import AppContainer


logger = get_logger(__name__)


ReadinessCheck = Callable[[], Awaitable[None]]


@dataclass
class DependencyStatus:
    name: str
    ok: bool
    latency_ms: float
    detail: str = ""
    required: bool = True


@dataclass
class ReadinessReport:
    dependencies: list[DependencyStatus] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return all(dep.ok for dep in self.dependencies if dep.required)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "ready" if self.ready else "not_ready",
            "dependencies": {
                dep.name: {
                    "ok": dep.ok,
                    "required": dep.required,
                    "latency_ms": round(dep.latency_ms, 1),
                    "detail": dep.detail,
                }
                for dep in self.dependencies
            },
        }


class _IngestionRef:
    """Lets the document-approval graph reach the lazily built ingestion service."""

    def __init__(self, container: AppContainer) -> None:
        self._container = container

    async def publish(self, doc_id: str, version: int) -> None:
        await self._container.ingestion.publish(doc_id, version)

    async def publish_approved(self, doc_id: str, version: int) -> None:
        await self._container.ingestion.publish_approved(doc_id, version)

    async def archive(self, doc_id: str, version: int) -> None:
        await self._container.ingestion.archive(doc_id, version)


class _DocumentStore:
    """Retention's view of the knowledge base: list stored versions, delete expired ones."""

    def __init__(self, container: AppContainer) -> None:
        self._container = container

    async def inventory(self) -> list[dict[str, Any]]:
        from hr_assistant.retrieval.vector_store import QdrantRepository

        return await QdrantRepository(self._container.qdrant, self._container.settings).inventory()

    async def purge_version(self, doc_id: str, version: int) -> None:
        await self._container.ingestion.purge_version(doc_id, version)

    async def stamp_version(self, doc_id: str, version: int, field: str, when: datetime) -> None:
        from hr_assistant.retrieval.vector_store import QdrantRepository

        repository = QdrantRepository(self._container.qdrant, self._container.settings)
        await repository.stamp(doc_id, version, field, when)
