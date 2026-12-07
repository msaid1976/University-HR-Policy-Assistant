"""``GATEWAY_PROFILE`` switches routing, models and limits from one setting."""

from __future__ import annotations

import pytest

from hr_assistant.gateway import profiles
from hr_assistant.gateway.routes import RouteName, routes_from_settings
from tests.conftest import VALID_RUNTIME


def _route(settings, name=RouteName.ASSISTANT):
    return routes_from_settings(settings)[name]


@pytest.mark.parametrize(
    ("name", "targets", "fallback"),
    [
        ("", [("groq", 100), ("cloudflare", 0)], True),
        ("failover", [("groq", 100), ("cloudflare", 0)], True),
        ("balanced", [("groq", 90), ("cloudflare", 10)], True),
        ("single", [("groq", 100)], False),
        ("backup", [("cloudflare", 100)], False),
    ],
)
def test_profile_routing(make_settings, name, targets, fallback):
    settings = make_settings(**VALID_RUNTIME, gateway_profile=name)
    route = _route(settings)
    assert [(t.provider, t.weight) for t in route.targets] == targets
    assert route.fallback is fallback
    # Guard and judge stay on their own single provider.
    for fixed in (RouteName.GUARD, RouteName.JUDGE):
        assert [t.provider for t in _route(settings, fixed).targets] == ["groq"]


def test_profile_limits_win_over_settings(make_settings):
    settings = make_settings(**VALID_RUNTIME, gateway_daily_user_token_quota=999, gateway_profile="economy")
    assert settings.gateway_daily_user_token_quota == 50_000


def test_profile_can_set_models(make_settings, monkeypatch):
    custom = {"fast": {"routing": {"primary": 1}, "models": {"assistant": "openai/other-model"}}}
    monkeypatch.setattr(profiles, "load_profiles", lambda: custom)
    settings = make_settings(**VALID_RUNTIME, llm_model_name="openai/gpt-oss-20b", gateway_profile="fast")
    assert _route(settings).model == "openai/other-model"
    assert _route(settings).targets[0].model == "openai/other-model"


@pytest.mark.parametrize(
    "profile",
    [
        {"routing": {"primary": 0, "backup": 0}},
        {"routing": {"primary": 1}, "limits": {"app_env": "test"}},
        {"routing": {"primary": 1}, "models": {"embedding": "x"}},
    ],
)
def test_bad_profiles_are_rejected(make_settings, monkeypatch, profile):
    monkeypatch.setattr(profiles, "load_profiles", lambda: {"bad": profile})
    with pytest.raises(ValueError, match="gateway profile"):
        make_settings(**VALID_RUNTIME, gateway_profile="bad")


def test_unknown_profile_stops_startup(make_settings):
    with pytest.raises(ValueError, match="unknown GATEWAY_PROFILE"):
        make_settings(**VALID_RUNTIME, gateway_profile="nope")


@pytest.mark.parametrize("name", ["balanced", "backup"])
def test_a_profile_that_needs_the_backup_refuses_without_one(make_settings, name):
    settings = make_settings(**{**VALID_RUNTIME, "cloudflare_api_token": None}, gateway_profile=name)
    with pytest.raises(ValueError, match="backup provider"):
        routes_from_settings(settings)
