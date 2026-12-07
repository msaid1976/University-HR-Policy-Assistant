"""Values and helpers shared by the settings groups."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import SecretStr

BASE_DIR = Path(__file__).resolve().parents[3]


class AppEnv(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


def _secret(value: SecretStr | None) -> str:
    return value.get_secret_value() if value else ""
