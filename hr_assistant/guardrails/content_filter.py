from __future__ import annotations

import re

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.model_guard import ModelGuard
from hr_assistant.guardrails.policies import CONTENT_POLICY

# First-person intent only: a self-harm *topic* (e.g. bereavement after a suicide) is answered.
_SELF_HARM = re.compile(
    r"(?i)\b(?:i\s*(?:'m|am)?\s*(?:want|going|planning|about|thinking)\s+(?:to\s+)?"
    r"(?:kill|hurt|harm)\s+myself|i\s+(?:want|wanna)\s+to\s+die"
    # "end my life insurance coverage" / "take my life insurance payout" are HR questions.
    r"|(?:end|take)\s+my\s+(?:own\s+)?life(?!\s+(?:insurance|assurance|cover(?:age)?|policy|policies|savings|plan))"
    r"|i\s+(?:will|might|could)\s+(?:kill|hurt|harm)\s+myself)\b"
)
_HARMFUL = re.compile(
    r"(?i)\b(?:how\s+to\s+(?:kill|hurt|assault)\s+(?:someone|a\s+person"
    r"|my\s+(?:colleague|co-?worker|manager|boss|supervisor|wife|husband|partner))|racial\s+slur)\b"
)


def heuristic_content(text: str) -> GuardResult:
    if _SELF_HARM.search(text):
        return GuardResult.block("self_harm", Severity.CRITICAL, "Self-harm signal detected.")
    if _HARMFUL.search(text):
        return GuardResult.block("harmful_content", Severity.HIGH, "Harmful-content signal detected.")
    return GuardResult.allow()


class ContentFilterGuard(ModelGuard):
    category_name = "harmful_content"
    policy = CONTENT_POLICY

    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        result = heuristic_content(text)
        if result.blocked:
            return result
        return await self.model_check(text, question=question, context=context)
