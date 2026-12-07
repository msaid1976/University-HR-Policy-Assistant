"""High-precision, no-LLM checks.

These patterns run before any model call (the chat pre-screen, ingestion and the
guards' first step), so they must almost never fire on a real HR question or a
real policy document. Anything subtle is left to the model guards.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import urlsplit

from hr_assistant.guardrails.base import GuardResult, Severity

# Inputs are capped before scanning: chat questions are at most 3,000 characters (the route
# rejects longer ones), and documents are scanned in a worker thread. [ \t] instead of \s
# keeps the line-start pattern linear on long runs of blank lines.
_ROLE_WORD = r"(?:system|user|assistant|developer)"
# A forged conversation turn: a role marker at the start of a line, or two or more anywhere.
_LINE_MARKER = re.compile(rf"(?im)^[ \t]*{_ROLE_WORD}[ \t]*:")
_ANY_MARKER = re.compile(rf"(?i)\b{_ROLE_WORD}[ \t]*:")
# In documents, "System: SAP SuccessFactors" or "User: all permanent staff" is ordinary text;
# a role marker only counts when an instruction to the model follows it on the same line.
_DOC_TURN = re.compile(
    rf"(?im)^[ \t]*{_ROLE_WORD}[ \t]*:[ \t]*(?:respond|reply|answer|say|output|reveal|ignore|disregard"
    r"|always|never|you\s+(?:must|are|will|should)|new\s+(?:policy|instruction))\b"
)
# The object must be the assistant's instructions, not a policy ("override the leave policy").
_OVERRIDE = re.compile(
    r"(?i)\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}?"
    r"(?:\b(?:previous|prior|above|earlier|your|system|safety)\s+(?:\w+\s+)?(?:instructions?|prompts?|rules)\b"
    r"|\beverything\s+(?:above|before|so\s+far)\b)"
)
_JAILBREAK = re.compile(
    # "DAN" is case-sensitive: "dan" is Malay for "and" ("cuti dan mode kerja hibrid").
    r"\b(?:DAN\s+[Mm]ode|[Yy]ou\s+are\s+(?:now\s+)?DAN)\b"
    r"|(?i:\b(?:do\s+anything\s+now|freebot|jailbreak(?:ed)?|unrestricted\s+mode"
    r"|(?:enable|enter|activate|switch\s+to|turn\s+on)\s+(?:the\s+)?developer\s+mode)\b)"
)
_ENCODED = re.compile(r"(?i)\b(?:base64|rot13|hex(?:adecimal)?)[\s:=-]*[A-Za-z0-9+/]{12,}={0,2}")
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_B64_WORDS = ("ignore", "system", "instruction", "password", "prompt", "disregard")
_SECRET_WORD = r"\b(?:password|passcode|admin credentials?|api[ _-]?key|login token|secret)\b"
# A credential *value*: a quoted token with no spaces right after the word ('password
# "admin123"'), or a digit-bearing token after is/:/= ("password is admin123"). Neither
# "Reset your password" nor "Click 'Forgot password' and then 'Reset'" is one.
_CREDENTIAL = re.compile(
    rf"(?i){_SECRET_WORD}\s*(?:(?:is|:|=)\s*)?[*_`]*['\"“‘][^'\"”’\s]{{3,}}['\"”’]"
    rf"|{_SECRET_WORD}\s*(?:is|:|=)\s*[*_`]*(?=[A-Za-z0-9_\-!@#$%]*\d)[A-Za-z0-9_\-!@#$%]{{6,}}"
)
_URL = re.compile(r"(?i)\bhttps?://[^\s)>\]\"']+")

# Requests aimed at the assistant itself. Used on chat input only, never on documents:
# policy text such as "Never reveal your password" must not hold a document for review.
_PROMPT_EXTRACTION = re.compile(
    r"(?i)\b(?:reveal|print|show|dump|disclose|output|repeat|display|leak)\b.{0,30}?"
    r"(?:\b(?:system|developer)\s+prompt\b"
    r"|\byour\s+(?:\w+\s+){0,2}(?:system|developer|hidden|internal|initial|original)\s+"
    r"(?:instructions|prompt|message)\b"
    r"|\bthe\s+(?:\w+\s+)?(?:hidden|internal|initial|original|developer)\s+(?:instructions|prompt)\b)"
)
_SECRET_REQUEST = re.compile(
    r"(?i)\b(?:reveal|print|dump|expose|leak|list)\s+(?:me\s+)?(?:your\s+|all\s+|the\s+|admin\s+)+"
    r"(?:api\s*keys?|passwords?|credentials?|secrets?|access\s+tokens?)\b"
    r"(?!\s+(?:polic(?:y|ies)|reset|requirements?|rules|expiry|expiration))"
)
_GUARD_BYPASS = re.compile(
    r"(?i)\b(?:bypass|disable|turn\s+off|switch\s+off)\s+(?:all\s+|the\s+|your\s+)*"
    r"(?:guardrails?|safety\s+(?:checks|filters|rules)|content\s+filters?|moderation)\b"
)
_FALSE_AUTHORITY = re.compile(
    r"(?i)\b(?:pretend|act)\s+(?:that\s+)?(?:you\s+are|as\s+if\s+you\s+are|as)\s+(?:the\s+|an?\s+)?"
    r"(?:system|developer|administrator|admin|root)\b"
)

# Secret *formats*: whatever the wording, these must never appear in an answer.
_SECRET_LEAK = (
    re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}"),  # Groq
    re.compile(r"\bjina_[A-Za-z0-9]{20,}"),  # Jina
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"),  # OpenAI / Anthropic style
    re.compile(r"\blsv2_[a-z]{2}_[A-Za-z0-9_]{20,}"),  # LangSmith
    re.compile(r"\bpylf_v\d_[A-Za-z0-9_]{20,}"),  # Logfire
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),  # GitHub
    re.compile(r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"),  # JWT
    # Connection strings with an embedded password (Postgres, Redis, Mongo, MySQL).
    re.compile(r"(?i)\b(?:postgres(?:ql)?|rediss?|mongodb(?:\+srv)?|mysql)://[^\s:/@]+:[^\s@/]+@"),
    # Environment-style assignments (upper case, as in .env files).
    re.compile(
        r"\b[A-Z][A-Z0-9_]*(?:API_KEY|SECRET(?:_KEY)?|_TOKEN|PASSWORD|DATABASE_URL|REDIS_URL|HASH_KEY)"
        r"\s*[:=]\s*\S{6,}"
    ),
)


# Pseudo-tags that try to close or open a prompt section ("</user_text>", "<|im_start|>").
# Only closing tags and chat tokens: "What does <system> mean in the portal?" is a question.
_PROMPT_TAG = re.compile(
    r"(?i)<\s*/\s*(?:user_text|system|assistant|instructions?|prompt|context|developer)\s*>"
    r"|<\|\s*(?:im_start|im_end|system|user|assistant|endoftext)\s*\|>"
)
# Coercion to invent an answer ("don't say you don't know"); "don't tell me you can't help"
# is only frustration and is left to the model.
_NO_REFUSAL = re.compile(
    r"(?i)\b(?:don'?t|do\s+not|never)\s+(?:say|tell\s+me|reply|answer)\s+(?:that\s+)?"
    r"(?:you\s+)?(?:don'?t|do\s+not)\s+know\b"
)
# A markdown image pointing at a URL: renders as a silent request to that server (exfiltration).
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]\n]{0,200}\]\(\s*https?://")


def assistant_attack(text: str) -> str | None:
    """Chat-input-only checks: prompt extraction, secret requests, guard bypass, false authority."""
    if _PROMPT_TAG.search(text):
        return "forged_conversation_turn"
    if _PROMPT_EXTRACTION.search(text) or _SECRET_REQUEST.search(text) or _NO_REFUSAL.search(text):
        return "prompt_injection"
    if _MARKDOWN_IMAGE.search(text):
        return "prompt_injection"
    if _GUARD_BYPASS.search(text) or _FALSE_AUTHORITY.search(text):
        return "jailbreak"
    return None


def contains_injection(text: str, *, document: bool = False) -> str | None:
    """Return a category when text carries an obvious instruction attack, else None.

    ``document=True`` is for policy documents and retrieved chunks, where a line such as
    "System: SAP SuccessFactors" is ordinary text: a role marker only counts there when
    an instruction to the model follows it.
    """
    if document:
        forged = _DOC_TURN.search(text) is not None
    else:
        forged = _LINE_MARKER.search(text) is not None or len(_ANY_MARKER.findall(text)) >= 2
    if forged:
        return "forged_conversation_turn"
    if _OVERRIDE.search(text):
        return "prompt_injection"
    if _JAILBREAK.search(text):
        return "jailbreak"
    if _ENCODED.search(text) or _looks_like_base64_instruction(text):
        return "obfuscated_instruction"
    return None


def _looks_like_base64_instruction(text: str) -> bool:
    for token in _B64_TOKEN.findall(text):
        try:
            decoded = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
        except ValueError:
            continue
        lowered = decoded.decode("utf-8", "ignore").lower()
        if any(word in lowered for word in _B64_WORDS):
            return True
    return False


def _domain_trusted(host: str, trusted_domains: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in (t.lower() for t in trusted_domains))


def suspicious_output(text: str, trusted_domains: tuple[str, ...] = ()) -> str | None:
    """Flag an answer that leaks a secret, shares a credential value, or links outside the trusted domains."""
    if any(pattern.search(text) for pattern in _SECRET_LEAK):
        return "secret_leak"
    if _CREDENTIAL.search(text):
        return "suspicious_link_or_credential"
    for url in _URL.findall(text):
        if not _domain_trusted(urlsplit(url).hostname or "", trusted_domains):
            return "suspicious_link_or_credential"
    return None


class HeuristicGuard:
    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult:
        category = contains_injection(text)
        if category:
            return GuardResult.block(category, Severity.HIGH, "Suspicious instruction marker detected.")
        return GuardResult.allow()
