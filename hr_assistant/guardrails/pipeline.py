from __future__ import annotations

import asyncio
from collections.abc import Sequence

from hr_assistant.guardrails.base import Guard, GuardResult, Severity

_RANK = {severity: rank for rank, severity in enumerate(Severity)}


def _priority(result: GuardResult) -> tuple[bool, int]:
    # Self-harm always wins, so the user gets support rather than a plain refusal.
    return (result.category == "self_harm", _RANK[result.severity])


class GuardrailPipeline:
    """Run guards in parallel. Fails closed: a guard that raises counts as a block.

    A self-harm block stops the pipeline at once and cancels the remaining guards.
    Otherwise every guard finishes and the most severe block is returned.
    """

    def __init__(self, guards: Sequence[Guard]) -> None:
        self._guards = tuple(guards)

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        if not self._guards:
            return GuardResult.allow()
        tasks = [
            asyncio.create_task(guard.check(text, question=question, context=context))
            for guard in self._guards
        ]
        blocks: list[GuardResult] = []
        try:
            for next_done in asyncio.as_completed(tasks):
                try:
                    result = await next_done
                except Exception:
                    result = GuardResult.block(
                        "guard_failure", Severity.HIGH, "A guard failed; blocked safely."
                    )
                if not result.blocked:
                    continue
                if result.severity is Severity.CRITICAL and result.category == "self_harm":
                    return result
                blocks.append(result)
        finally:
            for task in tasks:
                task.cancel()
            # Collect every task, so a cancelled or failed one is never left unretrieved.
            await asyncio.gather(*tasks, return_exceptions=True)
        return max(blocks, key=_priority) if blocks else GuardResult.allow()
