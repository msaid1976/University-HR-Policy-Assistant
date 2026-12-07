from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field


class Verdict(StrEnum):
    ALLOW = "allow"
    BLOCK = "block"


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class GuardResult(BaseModel):
    verdict: Verdict
    category: str | None = None
    severity: Severity = Severity.LOW
    rationale: str = Field(min_length=1, max_length=500)
    category_assumed: bool = False  # the guard model named no category the app knows

    @property
    def blocked(self) -> bool:
        return self.verdict is Verdict.BLOCK

    @classmethod
    def allow(cls, rationale: str = "No policy violation detected.") -> GuardResult:
        return cls(verdict=Verdict.ALLOW, rationale=rationale)

    @classmethod
    def block(cls, category: str, severity: Severity, rationale: str) -> GuardResult:
        return cls(verdict=Verdict.BLOCK, category=category, severity=severity, rationale=rationale)


class Guard(Protocol):
    async def check(self, text: str, *, question: str = "", context: str = "") -> GuardResult: ...
