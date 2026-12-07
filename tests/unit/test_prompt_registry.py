"""Stage 8 prompt registry: versioned prompt sets, validation, selection and rollback by setting."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from hr_assistant.prompts.registry import (
    DEFAULT_REGISTRY,
    TEMPLATES_DIR,
    PromptRegistry,
    PromptSet,
    active_prompts,
)

# SHA-256 of each prompt as shipped in Stages 5-7 (``graph/prompts.py`` before Stage 8).
# v1 must be byte-identical: moving the prompts into the registry changes no behaviour.
STAGE7_PROMPTS = {
    "ANSWER_SYSTEM": "2b4ca28e7c02bea18a067da810646b55e7d4836c57c26252cc2051756698d236",
    "REGENERATE_NOTE": "4b94f740ee8e13ab7f5f86d7dcb6d6a52f4d67348ed89167ae546223bd1e4482",
    "SMALLTALK_SYSTEM": "0bd261808bfbe1e01ba3d7bf1dafcd36dfebe17dc1a631434a0997fc4dcaa112",
    "CONTEXTUALIZE_SYSTEM": "45fda8cfc4982bd299220792d4744f47dcc3ffe7f86618b0dcb0914f3ad4e639",
    "ROUTE_SYSTEM": "f284d798c232eb1a5f72a022dc848ad0b7389d76f7030991a247f861647e44ee",
    "GRADE_SYSTEM": "1739db9fa98a6b0bc3743ef8dbfb603ceba64df4ce38b38eab15148004f008c9",
    "REWRITE_SYSTEM": "a0b5409351dee414fad6cf8a2e419bdc11c9a294d09bca01bbd9c02a9627ba79",
    "GROUNDEDNESS_SYSTEM": "5b0daf6632de361abbb7b8eaa1ae8b839fdd0b57d63f13aa2bc618b97782667c",
    "SUMMARY_SYSTEM": "8ba3031f9afac740064100e71d44a3fc6d2f03bfcfeff1e1964fe8c297a71802",
    "OUT_OF_SCOPE_ANSWER": "2963d12765437c9f58a70f02dfe48380bd9b7dd5cd603bf8ddb520c00c951d11",
    "INSUFFICIENT_ANSWER": "1ff701b35b85797e5eb18611a94324c7500fb9ae116baa5ffafed24df823209d",
    "PENDING_REVIEW_ANSWER": "80ee2260d493f2152e27e8051d9d48d767212c379fa5d2ff060b095281cddff9",
    "REVIEW_REJECTED_ANSWER": "6c09a14b93d1ff77c1817e8142dfc18b166088ad70d81cec9985aab393470168",
    "ESCALATION_QUESTION": "6bfa51ba35e418d5744ddb20d20929d5b2ca6b2c5dbe621cdbcd109922187db9",
}


def _write_set(directory: Path, version: str, **changes: str) -> Path:
    data = yaml.safe_load((TEMPLATES_DIR / "v1.yaml").read_text(encoding="utf-8"))
    data["version"] = version
    data["prompts"].update(changes)
    path = directory / f"{version}.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def test_v1_is_byte_identical_to_the_stage_7_prompts():
    v1 = DEFAULT_REGISTRY.load("v1")
    assert set(STAGE7_PROMPTS) == set(PromptSet.model_fields) - {"version"}
    for name, digest in STAGE7_PROMPTS.items():
        assert hashlib.sha256(getattr(v1, name).encode()).hexdigest() == digest, name


def test_the_default_setting_selects_v2(make_settings):
    assert active_prompts(make_settings()).version == "v2"


def test_v2_differs_from_v1_only_in_its_grader_prompt():
    """The Stage 8 fairness fix: the v1 grader gave no answer when a question mentioned age."""
    v1, v2 = DEFAULT_REGISTRY.load("v1"), DEFAULT_REGISTRY.load("v2")
    changed = [name for name in PromptSet.model_fields if getattr(v1, name) != getattr(v2, name)]
    assert changed == ["version", "GRADE_SYSTEM"]
    assert "personal characteristic" in v2.GRADE_SYSTEM and "return weak" in v2.GRADE_SYSTEM


def test_a_new_version_is_selected_by_the_setting_and_rollback_is_switching_back(tmp_path, make_settings):
    _write_set(tmp_path, "v2", ANSWER_SYSTEM="Answer in one sentence from the excerpts only.")
    registry = PromptRegistry(tmp_path)
    _write_set(tmp_path, "v1")
    v2, v1 = registry.load("v2"), registry.load("v1")
    assert v2.ANSWER_SYSTEM.startswith("Answer in one sentence") and v1.ANSWER_SYSTEM != v2.ANSWER_SYSTEM
    assert v1.fingerprint.startswith("v1:") and v2.fingerprint.startswith("v2:")
    assert v1.fingerprint != v2.fingerprint


def test_the_fingerprint_changes_with_any_text():
    v1 = DEFAULT_REGISTRY.load("v1")
    edited = v1.model_copy(update={"REWRITE_SYSTEM": v1.REWRITE_SYSTEM + " "})
    assert edited.fingerprint != v1.fingerprint and edited.fingerprint.startswith("v1:")


@pytest.mark.parametrize("version", ["v9", "../v1", "..\\v1", "", "a/b", "v1.yaml/x"])
def test_unknown_or_path_like_versions_are_refused(version):
    with pytest.raises(ValueError):
        DEFAULT_REGISTRY.load(version)


def test_the_app_refuses_to_start_with_an_unknown_prompt_version(make_settings):
    from tests.conftest import VALID_RUNTIME

    with pytest.raises(ValidationError, match="unknown prompt version"):
        make_settings(**VALID_RUNTIME, prompt_version="v9")


def test_a_set_missing_a_prompt_is_refused(tmp_path):
    path = _write_set(tmp_path, "v2")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["prompts"]["ROUTE_SYSTEM"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        PromptRegistry(tmp_path).load("v2")


def test_a_set_with_an_unknown_or_empty_prompt_is_refused(tmp_path):
    _write_set(tmp_path, "v2", EXTRA_PROMPT="x")
    with pytest.raises(ValidationError):
        PromptRegistry(tmp_path).load("v2")
    _write_set(tmp_path, "v3", ANSWER_SYSTEM="")
    with pytest.raises(ValidationError):
        PromptRegistry(tmp_path).load("v3")


def test_the_holding_reply_must_keep_its_reference_placeholder(tmp_path):
    _write_set(tmp_path, "v2", PENDING_REVIEW_ANSWER="Passed to HR.")
    with pytest.raises(ValidationError, match="reference"):
        PromptRegistry(tmp_path).load("v2")


def test_a_file_must_declare_its_own_version(tmp_path):
    path = _write_set(tmp_path, "v2")
    path.rename(tmp_path / "v3.yaml")
    with pytest.raises(ValueError, match="declares version"):
        PromptRegistry(tmp_path).load("v3")


def test_malformed_yaml_is_refused(tmp_path):
    (tmp_path / "v2.yaml").write_text("version: v2\nprompts: [not, a, mapping]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        PromptRegistry(tmp_path).load("v2")
