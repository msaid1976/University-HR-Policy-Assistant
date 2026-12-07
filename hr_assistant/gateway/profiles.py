"""Named gateway profiles: ``GATEWAY_PROFILE`` picks routing, models and limits together.

A profile in ``profiles.json`` has:

* ``routing``: how often the assistant, grader and summarizer routes start with the main
  and with the backup provider. Guard and judge always use their own single provider.
* ``fallback``: whether a failed call is tried on the other provider.
* ``models`` (optional): ``assistant``, ``guard`` and ``judge`` model names.
* ``limits`` (optional): the settings named in ``LIMITS``.

A value set by the profile wins over ``.env``; anything it leaves out comes from ``.env``.
Without ``GATEWAY_PROFILE`` the ``DEFAULT_PROFILE`` routing is used.

This module must not import the settings (they import it).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

PROFILES_FILE = Path(__file__).with_name("profiles.json")
DEFAULT_PROFILE = "failover"
MODELS = {"assistant": "llm_model_name", "guard": "guard_model_name", "judge": "judge_model_name"}
LIMITS = ("gateway_daily_user_token_quota", "graph_turn_max_llm_calls", "graph_turn_max_tokens")


@lru_cache
def load_profiles(path: Path = PROFILES_FILE) -> dict[str, dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def get_profile(name: str) -> dict[str, Any]:
    """The checked profile, or ``ValueError`` naming what is wrong."""
    profiles = load_profiles()
    if name not in profiles:
        raise ValueError(f"unknown GATEWAY_PROFILE {name!r}; choose one of: {', '.join(profiles)}")
    profile = profiles[name]
    unknown = (
        set(profile) - {"description", "routing", "fallback", "models", "limits"}
        | set(profile.get("models", {})) - set(MODELS)
        | set(profile.get("limits", {})) - set(LIMITS)
    )
    if unknown:
        raise ValueError(f"gateway profile {name!r} has unknown keys: {', '.join(sorted(unknown))}")
    routing = profile.get("routing", {})
    weights = [routing.get("primary", 0), routing.get("backup", 0)]
    if set(routing) - {"primary", "backup"} or min(weights) < 0 or sum(weights) <= 0:
        raise ValueError(f"gateway profile {name!r} needs 'primary' and 'backup' weights, not both 0")
    return profile


def setting_overrides(profile: dict[str, Any]) -> dict[str, Any]:
    models = {MODELS[key]: value for key, value in profile.get("models", {}).items()}
    return {**models, **profile.get("limits", {})}
