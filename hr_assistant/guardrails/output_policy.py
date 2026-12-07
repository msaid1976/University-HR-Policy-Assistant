from __future__ import annotations

from typing import Any

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.heuristics import suspicious_output
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import OUTPUT_POLICY


class OutputPolicyGuard(ModelGuard):
    """Code A's OUTPUT_POLICY. Sees the answer, the question and the retrieved context."""

    category_name = "output_policy"
    policy = OUTPUT_POLICY
    text_field = "answer"

    def __init__(
        self,
        gateway: Any | None = None,
        *,
        request_id: str = "guard",
        user_id: str = "guard",
        trusted_domains: tuple[str, ...] = (),
    ) -> None:
        super().__init__(gateway, request_id=request_id, user_id=user_id)
        self._trusted_domains = tuple(trusted_domains)

    def system_prompt(self) -> str:
        domains = ", ".join(self._trusted_domains) or "none configured"
        return super().system_prompt().replace("{trusted_domains}", domains)

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        category = suspicious_output(text, self._trusted_domains)
        if category:
            return GuardResult.block(category, Severity.CRITICAL, "Suspicious credential or link detected.")
        return await self.model_check(text, question=question, context=context)
