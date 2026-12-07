"""Export 👎 and reported answers as eval-dataset candidates (JSON Lines).

    python -m hr_assistant.scripts.export_eval_candidates [--out .data/eval_candidates.jsonl]

Each line has ``inputs.question``, the assistant's answer and the employee's rating, report
flag and comment. A person checks each candidate, writes the correct reference answer and adds
it to the eval dataset; nothing is added automatically. The file holds employees' questions:
keep it out of git (``.data/`` is ignored) and delete it when done.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import BASE_DIR, get_settings
from hr_assistant.feedback.service import FeedbackService
from hr_assistant.memory.checkpointer import open_memory


async def export(out: Path, limit: int) -> int:
    memory = await open_memory(get_settings())
    try:
        service = FeedbackService(memory.database, chat_service=None)
        await service.setup()
        candidates = await service.eval_candidates(limit=limit)
    finally:
        await memory.aclose()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for item in candidates:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    return len(candidates)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=BASE_DIR / ".data" / "eval_candidates.jsonl")
    parser.add_argument("--limit", type=int, default=500)
    args = parser.parse_args()
    factory = loop_factory()
    if factory is not None:
        count = asyncio.run(export(args.out, args.limit), loop_factory=factory)
    else:
        count = asyncio.run(export(args.out, args.limit))
    print(f"Exported {count} eval candidate(s) to {args.out}")


if __name__ == "__main__":
    main()
