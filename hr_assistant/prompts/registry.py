"""Versioned prompt sets (Stage 8).

Every model prompt and every fixed reply of the chat graph lives in a prompt set: one YAML file
per version in ``prompts/templates/`` (``v1.yaml`` holds the prompts shipped in Stages 5-7,
unchanged). ``PROMPT_VERSION`` selects the set; rolling back is setting it back.

* A set is validated when it is loaded: every required prompt present, no unknown names, no
  empty text, and the file's ``version`` must match its name. The app loads the active set once
  at startup and refuses to start with an invalid or unknown one.
* :attr:`PromptSet.fingerprint` (version + a hash of the loaded texts, the output guard policy
  and the prompt-assembly format) is recorded in every chat trace, cost event and HR audit
  row, and is part of every answer-cache key: an answer is never served under other prompts.
* The guard policies (``guardrails/policies.py``) stay in code, next to their red-team suite;
  the output policy, which judges answers, is part of the fingerprint.
"""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
DEFAULT_VERSION = "v2"
_VERSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
# Increase when the code that assembles prompts (``graph/prompts.py`` helpers) changes.
PROMPT_FORMAT = 1


class PromptSet(BaseModel):
    """One version of every prompt the graph sends, and every fixed reply it gives."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    ANSWER_SYSTEM: str = Field(min_length=1)
    REGENERATE_NOTE: str = Field(min_length=1)
    SMALLTALK_SYSTEM: str = Field(min_length=1)
    CONTEXTUALIZE_SYSTEM: str = Field(min_length=1)
    ROUTE_SYSTEM: str = Field(min_length=1)
    GRADE_SYSTEM: str = Field(min_length=1)
    REWRITE_SYSTEM: str = Field(min_length=1)
    GROUNDEDNESS_SYSTEM: str = Field(min_length=1)
    SUMMARY_SYSTEM: str = Field(min_length=1)
    OUT_OF_SCOPE_ANSWER: str = Field(min_length=1)
    INSUFFICIENT_ANSWER: str = Field(min_length=1)
    PENDING_REVIEW_ANSWER: str = Field(min_length=1)
    REVIEW_REJECTED_ANSWER: str = Field(min_length=1)
    ESCALATION_QUESTION: str = Field(min_length=1)

    @field_validator("PENDING_REVIEW_ANSWER")
    @classmethod
    def _has_reference(cls, value: str) -> str:
        if "{reference}" not in value:
            raise ValueError("PENDING_REVIEW_ANSWER must contain {reference}")
        return value

    @property
    def fingerprint(self) -> str:
        """``<version>:<hash>``: changes when any text, the output policy or the format changes."""
        from hr_assistant.guardrails.policies import OUTPUT_POLICY

        digest = hashlib.sha256()
        digest.update(self.model_dump_json().encode())
        digest.update(OUTPUT_POLICY.encode())
        digest.update(str(PROMPT_FORMAT).encode())
        return f"{self.version}:{digest.hexdigest()[:12]}"


class PromptRegistry:
    def __init__(self, directory: Path = TEMPLATES_DIR) -> None:
        self._directory = directory

    def versions(self) -> list[str]:
        return sorted(path.stem for path in self._directory.glob("*.yaml"))

    def load(self, version: str) -> PromptSet:
        """The prompt set ``version`` (a file in the templates folder, never a path)."""
        if not _VERSION_NAME.match(version or ""):
            raise ValueError(f"invalid prompt version name {version!r}")
        path = self._directory / f"{version}.yaml"
        if not path.is_file():
            raise ValueError(f"unknown prompt version {version!r} (available: {', '.join(self.versions())})")
        return self.load_file(path, expected_version=version)

    @staticmethod
    def load_file(path: Path, *, expected_version: str | None = None) -> PromptSet:
        """A prompt set from any YAML file (the eval's deliberately degraded set uses this)."""
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("prompts"), dict):
            raise ValueError(f"{path.name}: expected 'version' and a 'prompts' mapping")
        version = str(data.get("version") or "")
        if expected_version is not None and version != expected_version:
            raise ValueError(f"{path.name}: declares version {version!r}, expected {expected_version!r}")
        return PromptSet(version=version, **data["prompts"])


DEFAULT_REGISTRY = PromptRegistry()


@lru_cache(maxsize=16)
def load_version(version: str) -> PromptSet:
    """Cached: prompt files are read once per process, never on the request path."""
    prompt_set = DEFAULT_REGISTRY.load(version)
    logger.info("prompt set loaded: %s", prompt_set.fingerprint)
    return prompt_set


def active_prompts(settings: object) -> PromptSet:
    """The prompt set ``PROMPT_VERSION`` selects."""
    return load_version(getattr(settings, "prompt_version", DEFAULT_VERSION))
