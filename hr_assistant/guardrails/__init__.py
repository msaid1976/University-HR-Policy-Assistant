"""Guardrails used by the chat graph, the chat pre-screen and ingestion."""

from hr_assistant.guardrails.base import GuardResult, Severity, Verdict
from hr_assistant.guardrails.heuristics import contains_injection, suspicious_output
from hr_assistant.guardrails.pipeline import GuardrailPipeline

REFUSAL_MESSAGE = "Sorry, I can't help with that request."

__all__ = [
    "GuardResult",
    "GuardrailPipeline",
    "REFUSAL_MESSAGE",
    "Severity",
    "Verdict",
    "self_harm_message",
]


def self_harm_message(support_contact: str) -> str:
    """The supportive reply for a self-harm signal, with the configured EAP/HR contact."""
    return (
        "I'm really sorry you're going through this, and you don't have to face it alone. "
        f"Please reach out now to {support_contact}. "
        "If you may be in immediate danger, contact your local emergency services."
    )


def check_input(question: str) -> tuple[bool, str]:
    """Deterministic input check only (no model call): ``(allowed, category_or_reason)``."""
    category = contains_injection(question)
    return (category is None, category or "No policy violation detected.")


def check_output(answer: str, trusted_domains: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Deterministic output check only (no model call): ``(allowed, category_or_reason)``."""
    category = suspicious_output(answer, trusted_domains)
    return (category is None, category or "No policy violation detected.")
