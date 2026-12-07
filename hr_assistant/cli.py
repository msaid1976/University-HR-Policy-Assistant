"""Command-line demo of the HR Policy Assistant (the Stage 5 graph, one conversation).

Run with:  python -m hr_assistant.cli
"""

from __future__ import annotations

import asyncio
import uuid

from hr_assistant.core.container import AppContainer
from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import get_settings
from hr_assistant.evaluation import eval_user
from hr_assistant.observability.logger import configure_logging, get_logger, start_session_logging

logger = get_logger(__name__)

DEMO_QUESTIONS = [
    "How many paid annual leave days do I get?",
    "And how many of those can I carry forward?",
    "Can I work from home every day?",
]


async def run_demo() -> None:
    settings = get_settings()
    container = AppContainer(settings)
    try:
        print("Building the HR policy assistant...")
        service = await container.chat_service()
        print("Assistant ready!\n")
        thread_id = None
        for question in DEMO_QUESTIONS:
            result = await service.chat(
                question,
                user=eval_user(settings),
                request_id=f"cli-{uuid.uuid4().hex[:12]}",
                thread_id=thread_id,
            )
            thread_id = result.thread_id
            print("=" * 60)
            print("QUESTION:", question)
            print("-" * 60)
            print("ANSWER:", result.answer)
            if result.citations:
                print("SOURCES:", ", ".join(citation["title"] for citation in result.citations))
            print()
    finally:
        await container.shutdown()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    session_id = start_session_logging()
    logger.info("Logging this CLI execution under session '%s'", session_id)
    asyncio.run(run_demo(), loop_factory=loop_factory())


if __name__ == "__main__":
    main()
