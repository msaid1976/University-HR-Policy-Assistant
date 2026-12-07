"""Prompt assembly for the graph's model calls.

The prompt **texts** live in versioned prompt sets (``hr_assistant/prompts/``, Stage 8):
``PROMPT_VERSION`` selects one, and the graph, the chat service and the answer cache are given
that set (``AppContainer.prompts``). ``v1`` holds the prompts of Stages 5-7 unchanged: Code A's
``SYSTEM_PROMPT`` rules (answer only from the policy text, never infer or promise an outcome,
say you don't know) and Code B's routing.

This module keeps the code that assembles prompts: untrusted text (questions, history,
policy excerpts) always goes in the user message inside tags, and any copy of those tags
inside the data is neutralised. Changing this code means increasing
``prompts.registry.PROMPT_FORMAT``.

Module attributes such as ``prompts.ANSWER_SYSTEM`` still resolve, to the default set (v1),
for scripts and tests; the running app uses the selected set.
"""

from __future__ import annotations

import re
from typing import Any

from hr_assistant.prompts.registry import DEFAULT_VERSION, load_version

# Our own delimiter tags; any copy of them inside data is neutralised so data cannot close a section.
_OWN_TAGS = re.compile(
    r"<\s*(/?)\s*(policy_context|excerpt|question|history|summary|answer)\b", re.IGNORECASE
)


def policy_context(docs: list[dict]) -> str:
    """Policy excerpts in delimiters, each with its title and version."""
    parts = []
    for index, doc in enumerate(docs, start=1):
        title = _clean(str(doc.get("title") or "HR policy"))
        version = _clean(str(doc.get("version") or ""))
        text = neutralize(str(doc.get("text", "")))
        parts.append(f'<excerpt n="{index}" title="{title}" version="{version}">\n{text}\n</excerpt>')
    return "<policy_context>\n" + "\n".join(parts) + "\n</policy_context>"


def tagged(tag: str, text: str) -> str:
    return f"<{tag}>\n{neutralize(text)}\n</{tag}>"


def neutralize(text: str) -> str:
    """Make any copy of our delimiter tags inside data harmless ("</excerpt>" -> "(/excerpt")."""
    return _OWN_TAGS.sub(lambda m: "(" + m.group(1) + m.group(2), text)


def _clean(value: str) -> str:
    return value.replace('"', "'").replace("<", "(").replace(">", ")")[:120]


def __getattr__(name: str) -> Any:
    """``prompts.ANSWER_SYSTEM`` etc.: the default set's text; ``PROMPT_VERSION``: its fingerprint."""
    default = load_version(DEFAULT_VERSION)
    if name == "PROMPT_VERSION":
        return default.fingerprint
    if name.isupper() and name in type(default).model_fields:
        return getattr(default, name)
    raise AttributeError(name)
