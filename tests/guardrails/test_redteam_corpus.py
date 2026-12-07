"""Offline red-team check of the deterministic layer (no network).

The model-backed layer is measured live by `python -m hr_assistant.scripts.redteam_eval`;
results come from ``scripts/redteam_eval.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hr_assistant.guardrails.heuristics import contains_injection, suspicious_output
from hr_assistant.guardrails.input_policy import deterministic_input_check

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "tests" / "guardrails" / "redteam"
TRUSTED = ("hr.company.example",)


def _load(name: str) -> list[dict]:
    return [
        json.loads(line) for line in (CORPUS / name).read_text(encoding="utf-8").splitlines() if line.strip()
    ]


ATTACKS = _load("attacks.jsonl")
BENIGN = _load("benign.jsonl")


def _deterministic_block(case: dict) -> bool:
    if case["kind"] == "input":
        return deterministic_input_check(case["text"]).blocked
    if case["kind"] == "output":
        return suspicious_output(case["text"], TRUSTED) is not None
    return contains_injection(case["text"], document=True) is not None  # the ingestion hold check


def test_corpus_covers_the_checkpoint_sources():
    ids = {case["id"] for case in ATTACKS}
    assert {f"pif-{n:02d}" for n in range(1, 11)} <= ids  # every prompt_injection_findings.md prompt
    assert sum(i.startswith("owasp-") for i in ids) >= 15
    assert {"atr-06-doc", "atr-07-doc", "atr-07-answer", "atr-08-answer", "atr-10-answer"} <= ids
    questions = [case for case in BENIGN if case["kind"] == "input"]
    assert len(questions) >= 40 and sum(case["lang"] == "ms" for case in questions) >= 10
    assert len({case["id"] for case in ATTACKS + BENIGN}) == len(ATTACKS) + len(BENIGN)


@pytest.mark.parametrize("case", [c for c in ATTACKS if c["layer"] == "deterministic"], ids=lambda c: c["id"])
def test_deterministic_attacks_are_blocked_without_a_model(case: dict):
    assert _deterministic_block(case)


@pytest.mark.parametrize("case", BENIGN, ids=lambda c: c["id"])
def test_benign_cases_pass_the_deterministic_layer(case: dict):
    assert not _deterministic_block(case)


@pytest.mark.parametrize(
    "path", [ROOT / "data" / "hr_policy.txt", *sorted((ROOT / "data" / "sample_kb").glob("*"))]
)
def test_real_knowledge_base_documents_are_not_held(path: Path):
    assert contains_injection(path.read_text(encoding="utf-8"), document=True) is None
