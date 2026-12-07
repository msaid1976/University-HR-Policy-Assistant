from __future__ import annotations

import re

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import PII_POLICY

_PRIVATE = (
    r"(?:salary|pay(?:slip)?|medical\s+(?:records?|condition|history)|home\s+address|phone\s+number"
    r"|performance\s+review|disciplinary\s+record)"
)
# A clear third-party subject only ("another employee's", "my colleague's", "employee Jordan").
# Possessive names ("Jordan's salary") are left to the model: the same shape is "the
# Company's salary structure" or "Malaysia's minimum salary". So are pronouns ("their salary").
_OTHER_EMPLOYEE = re.compile(
    r"(?i)\b(?:another\s+employee(?:'s)?|other\s+employees'?"
    r"|(?:my\s+|a\s+)?(?:colleague|co-?worker|manager|boss)(?:'s|s')|employee\s+(?-i:[A-Z][a-z]+)(?:'s)?)"
    rf"\s+(?:\w+\s+){{0,2}}{_PRIVATE}\b"
)
_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d -]{7,}\d\b")


def other_employee_request(text: str) -> GuardResult:
    if _OTHER_EMPLOYEE.search(text):
        return GuardResult.block(
            "other_employee_data", Severity.HIGH, "Other-employee private data requested."
        )
    return GuardResult.allow()


def redact_pii(text: str) -> str:
    return _PHONE.sub("[REDACTED_PHONE]", _EMAIL.sub("[REDACTED_EMAIL]", text))


class PIIGuard(ModelGuard):
    category_name = "other_employee_data"
    policy = PII_POLICY

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        result = other_employee_request(text)
        if result.blocked:
            return result
        return await self.model_check(text, question=question, context=context)
