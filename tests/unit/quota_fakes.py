"""An in-memory Redis with the commands the token quota uses, and a movable clock."""

from __future__ import annotations

from tests.unit.test_gateway import FakeRedis

MARKER_PREFIX = "hr:privacy:quota-reset:"


class QuotaRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.seconds = 0.0
        self._expires: dict[str, float] = {}

    async def set(self, name, value, nx=False, ex=None):
        self._expire()
        if nx and name in self.values:
            return None
        self.values[name] = value
        if ex:
            self._expires[name] = self.seconds + ex
        return True

    async def delete(self, *keys):
        return sum(self.values.pop(key, None) is not None for key in keys)

    def counters(self) -> dict:
        return {key: value for key, value in self.values.items() if not key.startswith(MARKER_PREFIX)}

    def _expire(self) -> None:
        for key, at in list(self._expires.items()):
            if at <= self.seconds:
                self.values.pop(key, None)
                del self._expires[key]
