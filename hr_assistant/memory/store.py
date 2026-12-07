"""Opt-in, non-sensitive user preferences on a LangGraph store.

Only the keys in ``ALLOWED`` can be stored, each with a fixed set of values, so the store can
never hold free text, health data or anything else sensitive. Production uses
``AsyncPostgresStore``; development and tests use ``InMemoryStore``
(see ``memory/checkpointer.py``).
"""

from __future__ import annotations

from typing import Any

ALLOWED: dict[str, frozenset[str]] = {
    "language": frozenset({"en", "ms"}),
    "answer_style": frozenset({"brief", "detailed"}),
}
_KEY = "preferences"


class PreferenceStore:
    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _namespace(user_id: str) -> tuple[str, ...]:
        return ("users", user_id, "preferences")

    async def get(self, user_id: str) -> dict[str, str]:
        item = await self._store.aget(self._namespace(user_id), _KEY)
        values = dict(item.value) if item else {}
        return {key: value for key, value in values.items() if value in ALLOWED.get(key, ())}

    async def set(self, user_id: str, preferences: dict[str, str]) -> dict[str, str]:
        """Merge validated preferences; raises ``ValueError`` on an unknown key or value."""
        for key, value in preferences.items():
            if value not in ALLOWED.get(key, ()):
                raise ValueError(f"unsupported preference {key!r}")
        merged = {**await self.get(user_id), **preferences}
        await self._store.aput(self._namespace(user_id), _KEY, merged)
        return merged

    async def clear(self, user_id: str) -> None:
        await self._store.adelete(self._namespace(user_id), _KEY)
