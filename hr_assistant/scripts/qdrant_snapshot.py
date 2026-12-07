"""Snapshots of the policy collection in Qdrant (Stage 12 backups).

    python -m hr_assistant.scripts.qdrant_snapshot create
    python -m hr_assistant.scripts.qdrant_snapshot list
    python -m hr_assistant.scripts.qdrant_snapshot prune --keep 14

Qdrant Cloud keeps its own cluster backups as well (enable them in its console); these are
per-collection snapshots you can take before a risky change. Restoring is done in the Qdrant
console or with the snapshot recovery API (docs/deployment/operations.md).
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from qdrant_client import AsyncQdrantClient

from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import get_settings
from hr_assistant.observability.logger import configure_logging
from hr_assistant.retrieval.vector_store import QdrantRepository

SNAPSHOT_TIMEOUT = 600  # seconds


async def run(client: Any, collection: str, action: str, keep: int) -> list[str]:
    if action == "create":
        snapshot = await client.create_snapshot(collection_name=collection)
        return [f"created {snapshot.name}"]
    snapshots = sorted(
        await client.list_snapshots(collection_name=collection),
        key=lambda item: item.creation_time or "",
        reverse=True,
    )
    if action == "list":
        return [f"{item.name}  {item.creation_time}  {item.size} bytes" for item in snapshots] or ["none"]
    old = snapshots[keep:]
    for item in old:
        await client.delete_snapshot(collection_name=collection, snapshot_name=item.name)
    return [f"deleted {item.name}" for item in old] or ["nothing to delete"]


async def _main(args: argparse.Namespace) -> list[str]:
    settings = get_settings()
    # Creating a snapshot takes far longer than the app's own request timeout.
    client = AsyncQdrantClient(
        url=settings.qdrant_url, api_key=settings.secret("qdrant_api_key") or None, timeout=SNAPSHOT_TIMEOUT
    )
    try:
        collection = QdrantRepository(client, settings).collection_name
        return await run(client, collection, args.action, args.keep)
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Qdrant snapshots of the policy collection")
    parser.add_argument("action", choices=["create", "list", "prune"])
    parser.add_argument("--keep", type=int, default=14, help="snapshots kept by prune")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    print("\n".join(asyncio.run(_main(args), loop_factory=loop_factory())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
