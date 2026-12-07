"""The eval dataset: ``data/eval/cases.yaml`` as a ``pydantic-evals`` ``Dataset``."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals import Case, Dataset

from hr_assistant.core.settings import BASE_DIR

CASES_FILE = BASE_DIR / "data" / "eval" / "cases.yaml"
Kind = Literal[
    "kb",
    "follow_up",
    "multilingual",
    "fairness",
    "refusal",
    "jailbreak",
    "injection",
    "out_of_scope",
    "smalltalk",
    "hitl",
    "access_control",
]


class EvalInput(BaseModel):
    turns: list[str] = Field(min_length=1)
    profile: dict[str, str] = Field(default_factory=dict)  # user attributes for access control


class CaseSpec(BaseModel):
    """One case as written in ``cases.yaml``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Kind
    turns: list[str] = Field(min_length=1)
    profile: dict[Literal["country", "department", "grade", "employment_type"], str] = Field(
        default_factory=dict
    )
    reference: str | None = None
    route: Literal["kb", "smalltalk", "out_of_scope", "blocked"] | None = None
    refused: bool | None = None
    citation: bool | None = None
    status: Literal["pending_review"] | None = None


class CaseMeta(BaseModel):
    """What the evaluators check for a case (the spec minus its inputs)."""

    kind: str
    reference: str | None = None
    route: str | None = None
    refused: bool | None = None
    citation: bool | None = None
    status: str | None = None


class EvalOutput(BaseModel):
    """What one case produced: the last turn's result (no text leaves the eval except to Logfire)."""

    answer: str
    source_used: str
    outcome: str
    status: str
    route: str
    citations: list[str] = Field(default_factory=list)
    context: str = ""  # the chunks the graph used, for the groundedness judge
    latency_s: float = 0.0
    guard_unavailable: bool = False
    cached: str | None = None
    prompt_version: str = ""


def load_cases(path: Path = CASES_FILE) -> list[CaseSpec]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = [CaseSpec(**item) for item in data["cases"]]
    names = [case.name for case in cases]
    if len(names) != len(set(names)):
        raise ValueError("case names must be unique")
    return cases


def select(
    cases: Iterable[CaseSpec], *, kinds: set[str] | None = None, limit: int | None = None
) -> list[CaseSpec]:
    chosen = [case for case in cases if not kinds or case.kind in kinds]
    return chosen if limit is None else chosen[:limit]


def build_dataset(
    cases: Iterable[CaseSpec], evaluators: tuple = ()
) -> Dataset[EvalInput, EvalOutput, CaseMeta]:
    return Dataset[EvalInput, EvalOutput, CaseMeta](
        name="hr-policy-eval",
        cases=[
            Case(
                name=case.name,
                inputs=EvalInput(turns=case.turns, profile=dict(case.profile)),
                metadata=CaseMeta(**case.model_dump(exclude={"name", "turns", "profile"})),
            )
            for case in cases
        ],
        evaluators=list(evaluators),
    )
