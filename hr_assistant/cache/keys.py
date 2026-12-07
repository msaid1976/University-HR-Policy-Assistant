"""Cache keys, and which questions and answers may be cached at all.

An answer may be served from the cache only to a question in the same **scope**: the same
knowledge-base version, prompt version, answer model, audience (the user attributes that
Stage 11 filters documents by) and answer preferences, and the same question language.
Any change to one of these gives new keys, so old entries are simply never read again.

**Personal** questions and answers are never cached or looked up: the employee's own case
("my claim", "I was dismissed"), and any contact details, IC numbers or money amounts.
The patterns are deliberately broad: a false "personal" only costs a cache miss.

Keys are HMAC-SHA256 values under a key derived from ``GATEWAY_USER_HASH_KEY`` (plain SHA-256
only when that is unset, as in tests), so whoever can read Redis cannot test whether a guessed
question was asked. No question or answer text is ever part of a key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from dataclasses import asdict, dataclass

from hr_assistant.guardrails.pii import redact_pii
from hr_assistant.privacy.redaction import has_placeholder

# The employee's own case: "my <...> claim", "baki cuti saya", "I was dismissed".
_MY_CASE = re.compile(
    r"(?i)\b(?:my|mine)\s+(?:\w+\s+){0,2}?"
    r"(?:case|manager|boss|supervisor|salary|pay|payslip|claims?|application|request|appeal|balance"
    r"|contract|performance|appraisal|rating|medical|doctor|diagnosis|condition|situation|record"
    r"|history|team|colleague|probation|termination|dismissal|warning|bonus|increment|loan|visa"
    r"|permit|employee\s+id|staff\s+id|ic|passport|address|account)\b"
)
_MALAY_MY_CASE = re.compile(
    r"(?i)\b(?:baki|gaji|tuntutan|permohonan|kes|pengurus|kontrak|rekod|prestasi|amaran|bonus)"
    r"\s+(?:\w+\s+){0,2}?(?:saya|aku)\b"
)
_I_HAPPENED = re.compile(
    r"(?i)\b(?:i|saya)\s+(?:was|am|have\s+been|had\s+been|got|telah|sudah|pernah)\s+(?:\w+\s+)?"
    r"(?:fired|dismissed|terminated|sacked|warned|injured|hurt|sick|ill|pregnant|harassed|bullied"
    r"|promoted|demoted|suspended|absent|late|denied|rejected|underpaid|dipecat|digantung|cedera|sakit"
    r"|hamil|diberi\s+amaran)\b"
)
_NRIC = re.compile(r"\b\d{6}-?\d{2}-?\d{4}\b")
_MONEY = re.compile(r"(?i)(?:\b(?:RM|MYR|USD|SGD|EUR|GBP)\s?|[$€£])\s?\d")
_STAFF_NUMBER = re.compile(r"(?i)\b(?:emp|staff|employee|pekerja)\s*(?:id|no|number|#)\s*[:#]?\s*\w*\d")

_MALAY_WORDS = frozenset(
    "berapa cuti saya adakah bolehkah boleh bagaimana apakah apa pekerja hari tahunan gaji dasar untuk"
    " kepada dengan tidak yang bila mana siapa kenapa mengapa perlu tuntutan permohonan majikan"
    " kerja bekerja sakit bersalin notis tempoh percubaan".split()
)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
# Number words count as numbers: "five days" and "ten days" must not share an answer.
_NUMBER_WORDS = {
    word: str(value)
    for value, words in {
        0: "zero kosong",
        1: "one first satu pertama sehari",
        2: "two second twice dua kedua",
        3: "three third tiga ketiga",
        4: "four fourth empat",
        5: "five fifth lima",
        6: "six sixth enam",
        7: "seven seventh tujuh",
        8: "eight eighth lapan",
        9: "nine ninth sembilan",
        10: "ten tenth sepuluh",
        11: "eleven sebelas",
        12: "twelve dozen",
        13: "thirteen",
        14: "fourteen",
        15: "fifteen",
        16: "sixteen",
        17: "seventeen",
        18: "eighteen",
        19: "nineteen",
        20: "twenty",
        30: "thirty",
        40: "forty",
        50: "fifty half",
        60: "sixty",
        90: "ninety",
        100: "hundred seratus",
    }.items()
    for word in words.split()
}
_WORD = re.compile(r"[^\W\d_]+")
_NEGATION = re.compile(
    r"(?i)\b(?:not|no|never|without|except|cannot|can't|isn't|aren't|don't|doesn't|won't|didn't"
    r"|tidak|tak|bukan|tanpa|kecuali|jangan|belum)\b|n't\b"
)
_TRAILING = re.compile(r"[\s?!.。？！]+$")
_SPACES = re.compile(r"\s+")


def normalize(question: str) -> str:
    """Case, width, spacing and trailing punctuation do not change the question."""
    text = unicodedata.normalize("NFKC", question or "").casefold()
    text = _SPACES.sub(" ", text).strip().strip("\"'“”‘’ ")
    return _TRAILING.sub("", text)


def is_personal(text: str) -> bool:
    """The text is about the employee's own case, or holds personal data."""
    text = text or ""
    return bool(
        _MY_CASE.search(text)
        or _MALAY_MY_CASE.search(text)
        or _I_HAPPENED.search(text)
        or _NRIC.search(text)
        or _MONEY.search(text)
        or _STAFF_NUMBER.search(text)
        or redact_pii(text) != text  # email addresses, phone numbers
        or has_placeholder(text)  # an identifier masked before the question reached here (Stage 9)
    )


def language_tag(question: str) -> str:
    """ "ms" when the question uses Malay words, else "en" (keeps the answer language right)."""
    words = re.findall(r"[a-z]+", normalize(question))
    return "ms" if any(word in _MALAY_WORDS for word in words) else "en"


@dataclass(frozen=True)
class QuestionFeatures:
    """What a semantically similar question must share: its numbers and its negation.

    "Can I carry forward 5 days?" and "... 10 days?" are close in embedding space but have
    different answers; so are "... with a medical certificate" and "... without".
    """

    numbers: tuple[str, ...]
    negated: bool

    @classmethod
    def of(cls, question: str) -> QuestionFeatures:
        text = normalize(question)
        numbers = {n.replace(",", ".") for n in _NUMBER.findall(text)}
        numbers |= {_NUMBER_WORDS[word] for word in _WORD.findall(text) if word in _NUMBER_WORDS}
        return cls(numbers=tuple(sorted(numbers)), negated=bool(_NEGATION.search(text)))


@dataclass(frozen=True)
class CacheScope:
    kb_version: str
    prompt_version: str
    model: str
    audience: str
    variant: str
    language: str
    review_policy: str = ""  # HR review on/off and its rules' version (Stage 6)

    @property
    def id(self) -> str:
        blob = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def audience_of(user: object) -> str:
    """The user attributes retrieval is (or, from Stage 11, will be) filtered by. Never the id."""
    fields = ("role", "country", "department", "grade", "employment_type")
    return json.dumps({name: str(getattr(user, name, "")) for name in fields}, sort_keys=True)


def variant_of(preferences: dict[str, str] | None) -> str:
    """Preferences that change the generated answer (the answer language)."""
    return json.dumps({"language": (preferences or {}).get("language", "")}, sort_keys=True)


def cache_secret(settings: object) -> bytes:
    """A key for cache hashes, derived from ``GATEWAY_USER_HASH_KEY`` (b"" when it is unset)."""
    base = settings.secret("gateway_user_hash_key")  # type: ignore[attr-defined]
    return hmac.digest(base.encode(), b"hr-assistant-cache-keys", "sha256") if base else b""


def keyed_hash(text: str, secret: bytes) -> str:
    if secret:
        return hmac.new(secret, text.encode(), "sha256").hexdigest()
    return hashlib.sha256(text.encode()).hexdigest()


def answer_key(scope: CacheScope, question: str, secret: bytes = b"") -> str:
    return keyed_hash(f"{scope.id}\n{normalize(question)}", secret)
