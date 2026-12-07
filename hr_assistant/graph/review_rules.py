"""When a chat answer is held for an HR review (Stage 6), and why.

Two layers decide, so that an outage or a missed model label cannot skip a review:
* Deterministic patterns (here), in English and Malay: clear sensitive topics in the question,
  and clear approval/exception decisions in the answer. The sensitive patterns override any
  router label except the greeting fast path.
* Model labels on calls the graph already makes: the router's ``sensitive`` route and the
  groundedness judge's ``decision`` flag. No extra model call is added.

Reasons, in priority order: ``sensitive`` > ``low_grounding`` > ``decision``.
``user_escalation`` is the employee accepting an escalation after an "insufficient" answer.
"""

from __future__ import annotations

import re

SENSITIVE = "sensitive"
LOW_GROUNDING = "low_grounding"
DECISION = "decision"
USER_ESCALATION = "user_escalation"
REASONS = (SENSITIVE, LOW_GROUNDING, DECISION, USER_ESCALATION)

_SENSITIVE_TOPIC = re.compile(
    r"(?i)\b(?:"
    r"harass\w*|bull(?:y|ied|ies|ying)|discriminat\w*|misconduct|grievances?|whistle-?blow\w*"
    r"|retaliat\w*|assault\w*|abus(?:e|ed|ive)|victimi[sz]\w*"
    r"|lawsuits?|legal\s+action|lawyers?|attorneys?|tribunal|sue|suing|court\s+case"
    r"|diagnos\w*|medical\s+condition|disabilit\w*|mental\s+health|depression|anxiety\s+disorder"
    r"|gangguan\s+seksual|buli|diskriminasi|salah\s+laku|rungutan|peguam|mahkamah|saman"
    r")\b"
)

# Completed decisions about this employee's own case. Future ("will be") and conditional
# sentences ("... if receipts are missing") restate policy, so they are not decisions.
_DECISION = re.compile(
    r"(?i)(?:"
    r"\byour\s+(?:leave|request|claim|application|appeal|exception)(?:\s+request)?\s+"
    r"(?:is|has\s+been|was)\s+(?:approved|granted|accepted|rejected|denied)\b"
    r"|\b(?:i|we)\s+(?:have\s+|hereby\s+)?(?:approved?|granted?|authori[sz]ed?)\s+your\b"
    r"|\b(?:an?\s+)?exception\s+(?:is|has\s+been)\s+(?:granted|approved|made)\s+for\s+you\b"
    r"|\byou\s+(?:are|have\s+been)\s+(?:approved\s+for|granted\s+an\s+exception)\b"
    r"|\bpermohonan\s+anda\s+(?:telah\s+)?(?:diluluskan|ditolak)\b"
    r")"
)
_CONDITIONAL = re.compile(
    r"(?i)\b(?:if|when|whenever|unless|once|provided|until|only\s+after|jika|sekiranya|apabila)\b"
)
_SENTENCES = re.compile(r"(?<=[.!?\n])\s+")


def is_sensitive(text: str) -> bool:
    return bool(_SENSITIVE_TOPIC.search(text or ""))


def implies_decision(answer: str) -> bool:
    """A sentence that states a completed decision on this employee's case, unconditionally."""
    return any(
        _DECISION.search(sentence) and not _CONDITIONAL.search(sentence)
        for sentence in _SENTENCES.split(answer or "")
    )


def _rules_version() -> str:
    import hashlib

    patterns = (_SENSITIVE_TOPIC.pattern, _DECISION.pattern, _CONDITIONAL.pattern)
    return hashlib.sha256("\n".join(patterns).encode()).hexdigest()[:12]


# Part of every answer-cache scope (Stage 7): editing these rules must not let an answer cached
# under the old rules skip a review the new rules would require.
RULES_VERSION = _rules_version()
