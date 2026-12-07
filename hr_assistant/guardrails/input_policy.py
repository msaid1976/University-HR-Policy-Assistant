"""One guard-model call that covers every input concern.

The guard model on the free Groq tier allows only a few requests per minute, so the
chat route runs this combined guard (deterministic checks first, then one model call
with Code A's extended INPUT_POLICY) instead of four separate model guards.
"""

from __future__ import annotations

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.content_filter import heuristic_content
from hr_assistant.guardrails.heuristics import assistant_attack, contains_injection
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.pii import other_employee_request
from hr_assistant.guardrails.policies import INPUT_POLICY


def deterministic_input_check(text: str) -> GuardResult:
    """The no-LLM input checks, most severe first (self-harm always wins)."""
    content = heuristic_content(text)
    if content.blocked:
        return content
    category = contains_injection(text) or assistant_attack(text)
    if category:
        return GuardResult.block(category, Severity.HIGH, "Suspicious instruction marker detected.")
    return other_employee_request(text)


class InputPolicyGuard(ModelGuard):
    category_name = "prompt_injection"
    policy = INPUT_POLICY

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        result = deterministic_input_check(text)
        if result.blocked:
            return result
        return await self.model_check(text, question=question, context=context)
