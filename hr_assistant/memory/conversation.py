"""Conversation memory: a token budget for the stored history plus a rolling summary.

The thread keeps its newest messages within ``memory_max_history_tokens``. Older
messages are folded into ``summary`` (via the summarizer route) and removed from the
checkpointed state, so a long conversation never grows without bound.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from langchain_core.messages import AnyMessage, RemoveMessage
from langchain_core.messages.utils import count_tokens_approximately

HISTORY_TURNS_FOR_CONTEXT = 6  # messages shown to the contextualizer (3 question/answer pairs)


def count_tokens(messages: Sequence[AnyMessage]) -> int:
    return count_tokens_approximately(list(messages))


@dataclass(frozen=True)
class TrimPlan:
    """Which stored messages to fold into the summary and remove."""

    dropped: list[AnyMessage]

    @property
    def needed(self) -> bool:
        return bool(self.dropped)

    def removals(self) -> list[RemoveMessage]:
        return [RemoveMessage(id=message.id) for message in self.dropped if message.id]


def plan_trim(messages: Sequence[AnyMessage], max_tokens: int) -> TrimPlan:
    """Drop the oldest messages, a question/answer pair at a time, until the rest fit."""
    kept = list(messages)
    dropped: list[AnyMessage] = []
    while len(kept) > 2 and count_tokens(kept) > max_tokens:
        dropped.extend(kept[:2])
        kept = kept[2:]
    return TrimPlan(dropped)


def transcript(messages: Sequence[AnyMessage]) -> str:
    """Plain "Employee:/Assistant:" lines for prompts (the content is wrapped in tags by the caller)."""
    lines = []
    for message in messages:
        speaker = "Employee" if message.type == "human" else "Assistant"
        lines.append(f"{speaker}: {message.content}")
    return "\n".join(lines)


def recent_history(messages: Sequence[AnyMessage]) -> str:
    return transcript(list(messages)[-HISTORY_TURNS_FOR_CONTEXT:])
