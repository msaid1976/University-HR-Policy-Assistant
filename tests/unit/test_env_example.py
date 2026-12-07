"""``.env.example`` is what a new user copies to ``.env``: it must work and be complete."""

from __future__ import annotations

import re

from hr_assistant.core.settings import BASE_DIR, Settings

EXAMPLE = BASE_DIR / ".env.example"


def test_the_example_file_loads_as_it_is(make_settings, monkeypatch):
    make_settings()  # clears matching variables from the environment
    settings = Settings(_env_file=str(EXAMPLE))
    assert settings.missing_runtime_settings() == []


def test_the_example_file_names_every_setting_once():
    text = EXAMPLE.read_text(encoding="utf-8")
    active = re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=", text)
    named = set(active) | set(re.findall(r"(?m)^# ([A-Z][A-Z0-9_]*)=", text))
    assert sorted(f.upper() for f in Settings.model_fields if f.upper() not in named) == []
    assert sorted({name for name in active if active.count(name) > 1}) == []
