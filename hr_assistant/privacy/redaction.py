"""Mask direct personal identifiers in employee-written text before it leaves the app.

Where it applies: the employee's chat question (before any model, embedding or reranker
call, and before it is stored in the conversation, the HR review queue or feedback) and the
feedback comment.

What is masked: email addresses, phone numbers, Malaysian IC (NRIC) numbers, payment card
numbers, IBANs, and bank account, passport and staff numbers that are labelled as such.

What is **not** masked, on purpose:

* Names, addresses and free-text health or grievance details: they cannot be found reliably
  with rules, and the question often is about them. This is a known residual risk.
* Money amounts and dates: policy questions depend on them ("can I claim RM 300?").
* Policy documents, model answers and HR-written replies: they carry the company's own
  contact details, which the employee needs.

The rules prefer a missed identifier over a changed policy question: numbers are masked only
when their shape (with a checksum where one exists) or their label says what they are.
"""

from __future__ import annotations

import re
from collections.abc import Callable

EMAIL = "[EMAIL]"
PHONE = "[PHONE]"
ID_NUMBER = "[ID_NUMBER]"
CARD_NUMBER = "[CARD_NUMBER]"
IBAN = "[IBAN]"
BANK_ACCOUNT = "[BANK_ACCOUNT]"
PASSPORT = "[PASSPORT]"
STAFF_ID = "[STAFF_ID]"
PLACEHOLDERS = (EMAIL, PHONE, ID_NUMBER, CARD_NUMBER, IBAN, BANK_ACCOUNT, PASSPORT, STAFF_ID)

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
# Payment cards: unbroken digits, or the printed groups with one separator throughout. A card
# number starts with 3-6 or 22-27, and is not written like a date or a list of times.
_CARD = re.compile(
    r"(?<![\w-])(?=[3-6]|2[2-7])(?:"
    r"(?P<groups>\d{4}(?P<s>[ .\-])\d{4}(?P=s)\d{4}(?P=s)\d{4})(?P<tail>(?P=s)\d{1,3}(?!\d))?"
    r"|3\d{3}(?P<a>[ .\-])\d{6}(?P=a)\d{5}"
    r"|\d{13,19}"
    r")(?!\w)"
)
# Malaysian NRIC: YYMMDD-PB-###G with dashes; with spaces, dots or nothing between the groups,
# only when the first six digits hold a real month and day.
_NRIC = re.compile(
    r"(?<!\d)(?:\d{6} ?[\-\u2013\u2014] ?\d{2} ?[\-\u2013\u2014] ?\d{4}"
    r"|\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[ .]?\d{2}[ .]?\d{4})(?!\d)"
)
# What may stand between a label and its number, in any order: "account no: …", "akaun saya
# ialah …". Possessive (*+), so a long run of these words cannot cause backtracking.
_LINK = r"(?:\s*(?:\b(?:no|number|nombor|num|id|is|ialah|adalah|saya|aku)\b\.?|[:=#(\-]))*+\s*"
_BANK = re.compile(
    rf"(?i)\b((?:bank\s+)?(?:account|acct|acc|a/c)|akaun(?:\s+bank)?)\b{_LINK}"
    r"(\d(?:[ -]?\d){6,18})(?!\d)"
)
_PASSPORT = re.compile(rf"(?i)\b(passport|pasport|paspot)\b{_LINK}([A-Z]{{1,2}}\d{{6,9}})\b")
_STAFF = re.compile(
    r"(?i)\b((?:emp(?:loyee)?|staff|pekerja)\s*(?:id\b|no\b\.?|number\b|nombor\b|#)"
    rf"|(?:no\b\.?|nombor)\s*(?:pekerja|staf|staff|kakitangan)\b){_LINK}"
    # "staff no 1000 and above" is a rule about a range, not somebody's number.
    r"([A-Z]{0,4}-?\d{3,10})\b(?!\s*(?:and (?:above|below)|or (?:above|below)|ke (?:atas|bawah)))"
)
_GAP = r"(?: ?[.\-\u2013] ?| )?"  # between the groups of a phone number
_PHONE = re.compile(
    r"(?<![\w+\-])(?:"
    # a country code, with the next group optionally in brackets
    rf"\+\d{{1,3}}{_GAP}\(?\d{{1,4}}\)?{_GAP}\d{{3,4}}{_GAP}\d{{3,4}}"
    # Malaysia without the "+": 60 and a mobile prefix
    rf"|60{_GAP}1\d{_GAP}\d{{3,4}}{_GAP}\d{{4}}"
    # a trunk 0: mobile 01x, landline 03-07 and 09, then East Malaysia 08x
    rf"|\(?0(?:1\d|[3-79])\)?{_GAP}\d{{3,4}}{_GAP}\d{{4}}"
    rf"|\(?08[2-9]\)?{_GAP}\d{{3}}{_GAP}\d{{3,4}}"
    r")(?!\w)"
)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _iban_ok(text: str) -> bool:
    compact = text.replace(" ", "")
    if not 15 <= len(compact) <= 34:
        return False
    rotated = compact[4:] + compact[:4]
    return int("".join(str(int(char, 36)) for char in rotated)) % 97 == 1


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _card(match: re.Match[str]) -> str:
    if _luhn_ok(_digits(match.group())):
        return CARD_NUMBER
    # "4111 1111 1111 1111 2 times": the last group was not part of the number.
    tail = match.group("tail")
    if tail and _luhn_ok(_digits(match.group("groups"))):
        return CARD_NUMBER + tail
    return match.group()


def _iban(match: re.Match[str]) -> str:
    return IBAN if _iban_ok(match.group()) else match.group()


def _labelled(placeholder: str) -> Callable[[re.Match[str]], str]:
    """Keep the label ("bank account is"), mask only the number."""

    def replace(match: re.Match[str]) -> str:
        start = match.start(2) - match.start()
        return match.group()[:start] + placeholder

    return replace


# Order matters: longer, checksummed shapes first, the broad phone shape last.
_RULES: tuple[tuple[str, re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    ("email", _EMAIL, EMAIL),
    ("iban", _IBAN, _iban),
    ("card", _CARD, _card),
    ("id_number", _NRIC, ID_NUMBER),
    ("bank_account", _BANK, _labelled(BANK_ACCOUNT)),
    ("passport", _PASSPORT, _labelled(PASSPORT)),
    ("staff_id", _STAFF, _labelled(STAFF_ID)),
    ("phone", _PHONE, PHONE),
)


PLACEHOLDERS_BY_KIND = {
    "email": EMAIL,
    "iban": IBAN,
    "card": CARD_NUMBER,
    "id_number": ID_NUMBER,
    "bank_account": BANK_ACCOUNT,
    "passport": PASSPORT,
    "staff_id": STAFF_ID,
    "phone": PHONE,
}


def redact_with_counts(text: str) -> tuple[str, dict[str, int]]:
    """The masked text, and how many identifiers of each kind were masked."""
    counts: dict[str, int] = {}
    for kind, pattern, replacement in _RULES:
        before = text
        text, _ = pattern.subn(replacement, text)
        if text != before:
            placeholder = PLACEHOLDERS_BY_KIND[kind]
            counts[kind] = text.count(placeholder) - before.count(placeholder)
    return text, counts


def redact_identifiers(text: str) -> str:
    return redact_with_counts(text or "")[0]


def has_placeholder(text: str) -> bool:
    """The text had an identifier masked: it is about a person (never cache it)."""
    return any(placeholder in (text or "") for placeholder in PLACEHOLDERS)
