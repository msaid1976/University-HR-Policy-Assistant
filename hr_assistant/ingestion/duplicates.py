"""Does an upload look like a new copy of a document that already exists?

A document is identified by its file name, so "Leave Policy 2027.pdf" beside
"leave_policy.pdf" would become a second document, and chat could then quote both the old and
the new policy. Titles are compared without years, version numbers and words such as "final".
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_NOISE = re.compile(r"^(?:v\d+|\d+|final|updated|update|new|copy|revised|revision|rev|draft|version)$")
_SEPARATORS = re.compile(r"[\W_]+")
LIVE = ("published", "pending")


def title_key(title: str) -> str:
    words = [word for word in _SEPARATORS.split(title.casefold()) if word and not _NOISE.match(word)]
    return " ".join(words)


def similar_documents(
    title: str, doc_id: str, catalogue: Iterable[dict[str, Any]], *, name: str = "", digest: str = ""
) -> list[str]:
    """Titles of other live documents that look like the same policy: a similar title, a file
    name already used for one of its versions, or identical content."""
    key, name = title_key(title), name.casefold()
    return sorted(
        {
            str(row.get("title") or "Untitled")
            for row in catalogue
            if str(row.get("doc_id")) != doc_id
            and row.get("status") in LIVE
            and (
                (key and title_key(str(row.get("title") or "")) == key)
                or (name and row.get("source_name") == name)
                or (digest and row.get("sha256") == digest)
            )
        }
    )


def base_version(versions: list[dict[str, Any]], digest: str) -> dict[str, Any] | None:
    """The stored version a new upload takes its defaults from: one with identical content,
    else the published one, else a pending one. A rejected or withdrawn version decides only
    when nothing else exists."""

    def rank(row: dict[str, Any]) -> tuple[bool, int, int]:
        status = {"published": 2, "pending": 1}.get(str(row.get("status")), 0)
        return (bool(digest) and row.get("sha256") == digest, status, int(row.get("version") or 0))

    return max(versions, key=rank, default=None)


def widened(new: dict[str, list[str]], current: dict[str, list[str]] | None) -> list[str]:
    """The audience dimensions in which ``new`` lets in people ``current`` does not."""
    if not current:
        return []
    out = []
    for name, before in current.items():
        after = new.get(name) or ["*"]
        if before != ["*"] and (after == ["*"] or set(after) - set(before)):
            out.append(name)
    return out
