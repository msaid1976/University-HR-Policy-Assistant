"""Delete data older than its retention period (``privacy/retention.py``).

    python -m hr_assistant.scripts.retention_job                    # dry run: counts only
    python -m hr_assistant.scripts.retention_job --apply            # delete
    python -m hr_assistant.scripts.retention_job --apply --skip-documents
    python -m hr_assistant.scripts.retention_job --reindex          # rebuild the thread index

Run it daily (Stage 12 schedules it). In the Docker stack:
``docker compose exec app python -m hr_assistant.scripts.retention_job``.

The periods are the ``RETENTION_*`` settings. Exit code 0: every category ran; 1: at least
one failed (the others still ran).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from hr_assistant.core.container import AppContainer
from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import Settings, get_settings
from hr_assistant.observability.logfire_setup import ObservabilityManager
from hr_assistant.observability.logger import configure_logging


def job_settings(settings: Settings) -> Settings:
    """The job builds the app's services but must not act as the app: no online eval, and no
    overdue-review check (which escalates reviews and notifies HR, even during a dry run)."""
    return settings.model_copy(update={"online_eval_sample_rate": 0.0, "hitl_enabled": False})


async def run(
    settings: Settings, *, apply: bool, documents: bool, reindex: bool = False, container: Any = None
) -> Any:
    container = container or AppContainer(job_settings(settings))
    try:
        service = await container.retention_service()
        return await service.run(dry_run=not apply, include_documents=documents, reindex=reindex)
    finally:
        await container.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Delete data older than its retention period")
    parser.add_argument("--apply", action="store_true", help="delete (the default only counts)")
    parser.add_argument("--skip-documents", action="store_true", help="leave the knowledge base alone")
    parser.add_argument(
        "--reindex", action="store_true", help="read every checkpoint again to rebuild the thread index"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    ObservabilityManager(settings).configure()
    report = asyncio.run(
        run(settings, apply=args.apply, documents=not args.skip_documents, reindex=args.reindex),
        loop_factory=loop_factory(),
    )
    print(json.dumps(report.as_dict(), indent=2))
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
