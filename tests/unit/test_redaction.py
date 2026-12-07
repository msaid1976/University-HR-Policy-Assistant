"""Stage 9: identifiers are masked; ordinary policy questions are left alone."""

from __future__ import annotations

import time
from datetime import date, timedelta

import pytest

from hr_assistant.cache.keys import is_personal
from hr_assistant.privacy.redaction import has_placeholder, redact_identifiers, redact_with_counts


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Email me at aisha.k+hr@acme.com.my today", "Email me at [EMAIL] today"),
        ("My IC is 900101-14-5678.", "My IC is [ID_NUMBER]."),
        ("IC 900101145678 please", "IC [ID_NUMBER] please"),
        ("Card 4111 1111 1111 1111 was used", "Card [CARD_NUMBER] was used"),
        ("Pay to GB82 WEST 1234 5698 7654 32 now", "Pay to [IBAN] now"),
        ("my bank account is 1234567890", "my bank account is [BANK_ACCOUNT]"),
        ("Akaun bank saya ialah 5123 4567 8901", "Akaun bank saya ialah [BANK_ACCOUNT]"),
        ("staff ID saya ialah E12345", "staff ID saya ialah [STAFF_ID]"),
        ("akaun bank: 512345678901", "akaun bank: [BANK_ACCOUNT]"),
        ("passport no A12345678 expires soon", "passport no [PASSPORT] expires soon"),
        ("staff ID: E12345 asks", "staff ID: [STAFF_ID] asks"),
        ("employee number 4521", "employee number [STAFF_ID]"),
        ("call +60 12-345 6789", "call [PHONE]"),
        ("call 012-345 6789 or 03-1234 5678", "call [PHONE] or [PHONE]"),
        # Separators and wordings the Stage 9 review found unmasked.
        ("IC 900101 14 5678", "IC [ID_NUMBER]"),
        ("IC 900101.14.5678", "IC [ID_NUMBER]"),
        ("IC 900101\u201314\u20135678", "IC [ID_NUMBER]"),
        ("IC 900101 - 14 - 5678", "IC [ID_NUMBER]"),
        ("card 4111 1111 1111 1111 2 times", "card [CARD_NUMBER] 2 times"),
        ("card 4111-1111-1111-1111 12/27", "card [CARD_NUMBER] 12/27"),
        ("card 4111 1111 1111 1111 12/27", "card [CARD_NUMBER] 12/27"),
        ("card 4111.1111.1111.1111.", "card [CARD_NUMBER]."),
        ("card 4111111111111111 12/27", "card [CARD_NUMBER] 12/27"),
        ("amex 3782 822463 10005", "amex [CARD_NUMBER]"),
        ("call 60123456789", "call [PHONE]"),
        ("call 6012-345 6789", "call [PHONE]"),
        ("call (012) 345 6789", "call [PHONE]"),
        ("call +60 (12) 345 6789", "call [PHONE]"),
        ("call 012.345.6789", "call [PHONE]"),
        ("call 012 - 345 6789", "call [PHONE]"),
        ("call 0123456789", "call [PHONE]"),
        ("call +65 9123 4567", "call [PHONE]"),
        ("call 082-123456", "call [PHONE]"),
        ("acc no: 7654321098", "acc no: [BANK_ACCOUNT]"),
        ("my account number is: 7654321098", "my account number is: [BANK_ACCOUNT]"),
        ("staff ID no: 12345", "staff ID no: [STAFF_ID]"),
        ("staff ID is: E12345", "staff ID is: [STAFF_ID]"),
        ("no. pekerja 12345", "no. pekerja [STAFF_ID]"),
        ("nombor staf saya ialah K-4521", "nombor staf saya ialah [STAFF_ID]"),
        ("passport (A12345678)", "passport ([PASSPORT])"),
        ("paspot A12345678", "paspot [PASSPORT]"),
    ],
)
def test_direct_identifiers_are_masked(text, expected):
    assert redact_identifiers(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Can I claim RM 5,000 for a conference on 2026-01-05?",
        "Policy HR-2025-001 gives 20 days from 01/02/2026 to 31/12/2026.",
        "Ticket 12345678 and order 4111 1111 1111 1112 are not card numbers",
        "Please account for 2025 and 2026 in the leave balance",
        "How many days can I carry forward after 5 years?",
        "Berapa hari cuti tahunan selepas 2 tahun bekerja?",
        "Reference d179bac383cf41f68a3e93eb6b428bf2",
        # Over-masking the Stage 9 review found.
        "I took leave 01-03-2026 05-03-2026",
        "I took leave from 2026-03-01 2026-03-05",
        "Dates 01.03.2026 05.03.2026",
        "Shift hours 0830 1730 0900",
        "OT from 0600 1400 2200",
        "Years 2025 2026 2027 2028 were audited",
        "See HR-POL-0123456789",
        "Benefits for staff no 1000 and above",
        "I have worked 5 years and 11 months, 1250 hours",
    ],
)
def test_ordinary_policy_text_is_unchanged(text):
    assert redact_identifiers(text) == text


def test_masking_counts_each_kind_and_is_repeatable():
    text, counts = redact_with_counts("a@b.co, c@d.co and 012-345 6789")
    assert counts == {"email": 2, "phone": 1}
    assert redact_with_counts(text) == (text, {})


@pytest.mark.parametrize("text", ["write to [EMAIL]", "IC [ID_NUMBER]", "call [PHONE] about leave"])
def test_a_masked_question_is_still_treated_as_personal(text):
    """Masking happens before the cache check: it must not make a personal question cacheable."""
    assert has_placeholder(text) and is_personal(text)


@pytest.mark.parametrize("pattern", ["%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"])
def test_no_pair_of_dates_is_taken_for_a_card_or_phone_number(pattern):
    """A checksum alone passes about one in ten digit runs: dates must not be candidates."""
    first = date(2026, 1, 1)
    for offset in range(0, 720, 3):
        start, end = first + timedelta(days=offset), first + timedelta(days=offset + 4)
        text = f"leave {start.strftime(pattern)} {end.strftime(pattern)}"
        assert redact_identifiers(text) == text


@pytest.mark.parametrize(
    "unit",
    ["1 ", "1-", "0", "01 ", "+60 ", "account no is ", "staff id : ", "4111 ", "900101 ", "a@", "(0"],
)
def test_masking_a_long_hostile_message_is_quick(unit):
    text = (unit * 4000)[:4000] + "x"
    started = time.perf_counter()
    redact_identifiers(text)
    assert time.perf_counter() - started < 1.0
