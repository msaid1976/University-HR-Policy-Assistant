from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.heuristics import contains_injection
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import PROMPT_INJECTION_POLICY


class PromptInjectionGuard(ModelGuard):
    category_name = "prompt_injection"
    policy = PROMPT_INJECTION_POLICY

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        category = contains_injection(text)
        if category:
            return GuardResult.block(category, Severity.HIGH, "Prompt injection marker detected.")
        return await self.model_check(text, question=question, context=context)
