"""Context guard: scans retrieved chunks and uploaded documents for planted instructions."""

from __future__ import annotations

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.heuristics import contains_injection
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import CONTEXT_POLICY


class ContextGuard(ModelGuard):
    """Deterministic markers always; the guard model too when a gateway is given.

    Ingestion uses the deterministic layer (`contains_injection`) to hold documents.
    The Stage 5 graph passes the gateway, so disguised instructions in retrieved
    chunks are caught as well.
    """

    category_name = "prompt_injection"
    policy = CONTEXT_POLICY
    text_field = "context"

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        category = contains_injection(text, document=True)
        if category:
            return GuardResult.block(category, Severity.HIGH, "Instruction marker found in document text.")
        if self._gateway is None:
            return GuardResult.allow("Deterministic document scan passed.")
        return await self.model_check(text, question=question)
