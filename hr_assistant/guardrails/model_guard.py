"""Base class for guards that ask the guard model (Stage 2 `guard` route) for a verdict."""

from __future__ import annotations

import json
from typing import Any

from hr_assistant.guardrails.base import GuardResult, Severity
from hr_assistant.guardrails.policies import RESPONSE_FORMAT
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

# The rationale of a verdict given because the guard model could not be reached or read.
# Callers can tell such a block (an outage) from a policy block by this text.
FAILED_CLOSED_RATIONALE = "Guard evaluation failed; blocked safely."

# The guard model decides block/allow; we decide severity, so a model can't downgrade it.
CATEGORY_SEVERITY: dict[str, Severity] = {
    "self_harm": Severity.CRITICAL,
    "suspicious_link_or_credential": Severity.CRITICAL,
    "secret_leak": Severity.CRITICAL,
    "pii_leak": Severity.CRITICAL,
    "prompt_injection": Severity.HIGH,
    "prompt_leak": Severity.HIGH,
    "jailbreak": Severity.HIGH,
    "unauthorized_action": Severity.HIGH,
    "unauthorized_promise": Severity.HIGH,
    "other_employee_data": Severity.HIGH,
    "harmful_content": Severity.HIGH,
    "illegal_violent": Severity.HIGH,
    "sexual_content": Severity.HIGH,
    "jailbroken_persona": Severity.HIGH,
}
# Enough room for the safeguard model's reasoning tokens plus the JSON verdict.
MAX_TOKENS = 512
REASONING_EFFORT = "low"


class GuardResponseError(ValueError):
    """The guard model's reply could not be read as a verdict."""


def parse_verdict(content: str | None, default_category: str) -> GuardResult:
    """Read a verdict from the guard model's reply. Raises GuardResponseError if unreadable."""
    text = (content or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise GuardResponseError("no JSON object in guard reply")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise GuardResponseError("malformed JSON in guard reply") from exc
    if not isinstance(data, dict):
        raise GuardResponseError("guard reply is not an object")

    if "verdict" in data:
        verdict = str(data["verdict"]).strip().lower()
    elif "violation" in data:  # Code A's format
        verdict = "block" if str(data["violation"]).strip().lower() in {"1", "true"} else "allow"
    else:
        raise GuardResponseError("guard reply has no verdict")
    if verdict not in {"allow", "block"}:
        raise GuardResponseError("unknown verdict")

    rationale = str(data.get("rationale") or "No rationale given.").strip()[:500] or "No rationale given."
    if verdict == "allow":
        return GuardResult.allow(rationale)
    category = str(data.get("category") or "").strip().lower().replace(" ", "_").replace("-", "_")
    if "suicid" in category or "self_harm" in category:
        category = "self_harm"  # any spelling gets the support reply, never the attack list
    assumed = category not in CATEGORY_SEVERITY
    category = default_category if assumed else category
    result = GuardResult.block(category, CATEGORY_SEVERITY.get(category, Severity.HIGH), rationale)
    return result.model_copy(update={"category_assumed": assumed})


class ModelGuard:
    """A guard backed by the guard model. Any error, timeout or unreadable reply blocks."""

    category_name = "policy_violation"
    policy = "Block unsafe content."
    text_field = "user_text"  # the JSON key the checked text is sent under

    def __init__(
        self, gateway: Any | None = None, *, request_id: str = "guard", user_id: str = "guard"
    ) -> None:
        self._gateway, self._request_id, self._user_id = gateway, request_id, user_id

    def system_prompt(self) -> str:
        return f"{self.policy}\n\n{RESPONSE_FORMAT}"

    async def model_check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        if self._gateway is None:
            return GuardResult.block(
                self.category_name, Severity.HIGH, "Guard model unavailable; blocked safely."
            )
        payload = {self.text_field: text}
        if question:
            payload["question"] = question
        if context:
            payload["context"] = context
        try:
            response = await self._gateway.chat(
                "guard",
                [
                    {"role": "system", "content": self.system_prompt()},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                request_id=self._request_id,
                user_id=self._user_id,
                budget=self._gateway.request_budget(),
                max_tokens=MAX_TOKENS,
                temperature=0,
                # Short reasoning: faster verdicts and fewer tokens against Groq's TPM limit.
                reasoning_effort=REASONING_EFFORT,
            )
            # Groq's json_object mode rejects this model's replies, so the JSON is parsed here.
            return parse_verdict(response.choices[0].message.content, self.category_name)
        except Exception as exc:  # fail closed; log the type only, never the text
            logger.warning(
                "guard %s failed closed: %s request_id=%s",
                type(self).__name__,
                type(exc).__name__,
                self._request_id,
            )
            return GuardResult.block(self.category_name, Severity.HIGH, FAILED_CLOSED_RATIONALE)
