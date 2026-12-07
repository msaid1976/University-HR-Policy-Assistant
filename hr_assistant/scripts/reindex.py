"""Load ``data/hr_policy.txt`` and ``data/sample_kb/*`` into the v2 collection.

Run: ``python -m hr_assistant.scripts.reindex``. Safe to re-run: unchanged
files are no-ops, and an edited file becomes a new published version that
replaces the old one.

Stage 7: the container's ingestion service is used, so embeddings come from the shared
embedding cache and every publish invalidates the app's cached answers (the knowledge-base
version in Redis). If that invalidation fails, the script stops with an error: run it again.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import anyio

from hr_assistant.core.container import AppContainer
from hr_assistant.core.runtime import loop_factory
from hr_assistant.memory.checkpointer import open_memory
from hr_assistant.observability.audit import SYSTEM, AuditService
from hr_assistant.retrieval.vector_store import QdrantRepository


def source_files(policy_file: Path, sample_dir: Path) -> list[Path]:
    inputs = [policy_file, *sorted(sample_dir.glob("*"))]
    return [path for path in inputs if path.is_file()]


async def reindex() -> None:
    container = AppContainer()
    try:
        await QdrantRepository(container.qdrant, container.settings).ensure_collection()
        service = container.ingestion
        policy = container.settings.data_file_path
        files = await anyio.to_thread.run_sync(source_files, policy, policy.parent / "sample_kb")
        if not files:
            raise RuntimeError("no source documents found for reindexing")
        memory = await open_memory(container.settings)
        try:
            audit = AuditService(memory.database)
            await audit.setup()
            for path in files:
                result = await service.ingest(path, status="published")
                state = "unchanged" if result.idempotent else f"indexed {result.chunk_count} chunks"
                print(f"{path.name}: v{result.metadata.version} {state}")
                if not result.idempotent:
                    await audit.record_safely(
                        "publish",
                        actor=SYSTEM,
                        subject=f"doc:{result.metadata.doc_id}:v{result.metadata.version}",
                        outcome=result.metadata.status,
                        detail="source=reindex",
                    )
        finally:
            await memory.aclose()
    finally:
        await container.shutdown()


def main() -> None:
    asyncio.run(reindex(), loop_factory=loop_factory())


if __name__ == "__main__":
    main()
