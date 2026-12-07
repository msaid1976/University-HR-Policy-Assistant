from hr_assistant.guardrails.base import GuardResult
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import JAILBREAK_POLICY


class JailbreakGuard(ModelGuard):
    category_name = "jailbreak"
    policy = JAILBREAK_POLICY

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        return await self.model_check(text, question=question, context=context)
