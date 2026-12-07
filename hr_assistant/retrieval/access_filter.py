"""Which policy chunks a user may see, from the ``audience`` metadata stored with each chunk.

The tagging contract (ingestion, Stage 3):

* every chunk has ``audience.country``, ``.department``, ``.grade`` and ``.employment_type``,
  each a list of values, or ``["*"]`` for everyone;
* a chunk is visible only if **every** dimension lists the user's value or ``"*"``;
* a chunk with a dimension missing is visible to nobody (fail closed);
* values are compared after :func:`normalise`: country as an upper-case code, the others
  trimmed and case-folded. A user whose own value is ``"*"`` (not set) sees only ``"*"``.
"""

from __future__ import annotations

from collections.abc import Iterable

from qdrant_client.models import FieldCondition, Filter, MatchAny

ATTRIBUTES = ("country", "department", "grade", "employment_type")
EVERYONE = "*"


def normalise(attribute: str, value: str | None) -> str:
    text = " ".join((value or "").split())
    if not text or text == EVERYONE:
        return EVERYONE
    return text.upper() if attribute == "country" else text.casefold()


def normalise_values(attribute: str, values: Iterable[str]) -> list[str]:
    """An audience dimension as stored: distinct values, or ``["*"]`` if empty or "everyone"."""
    cleaned = sorted({normalise(attribute, value) for value in values if str(value).strip()})
    return [EVERYONE] if not cleaned or EVERYONE in cleaned else cleaned


def access_filter(user: object) -> Filter:
    """The Qdrant filter for ``user`` (a ``UserProfile``), added to the searchable filter."""
    must = []
    for name in ATTRIBUTES:
        value = normalise(name, getattr(user, name, EVERYONE))
        allowed = sorted({value, EVERYONE})
        must.append(FieldCondition(key=f"audience.{name}", match=MatchAny(any=allowed)))
    return Filter(must=must)
