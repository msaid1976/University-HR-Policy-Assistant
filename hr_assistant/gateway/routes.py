"""Named LLM routes: which model each concern uses, and which providers serve it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from hr_assistant.core.settings import Settings
from hr_assistant.gateway.profiles import DEFAULT_PROFILE, get_profile
from hr_assistant.gateway.providers import configured, get_provider


class RouteName(StrEnum):
    ASSISTANT = "assistant"
    GRADER = "grader"
    GUARD = "guard"
    JUDGE = "judge"
    SUMMARIZER = "summarizer"


@dataclass(frozen=True)
class Target:
    """One provider a route may use."""

    provider: str
    model: str  # the provider's name for it
    weight: int  # share of first attempts; 0 = fallback only


@dataclass(frozen=True)
class GatewayRoute:
    name: RouteName
    model: str  # the app's name for the model (pricing, cache scope)
    targets: tuple[Target, ...]
    fallback: bool = False  # try the next target when a call fails


def routes_from_settings(settings: Settings) -> dict[RouteName, GatewayRoute]:
    """Create all routes; ``ValueError`` if a provider that must serve one cannot."""
    profile = get_profile(settings.gateway_profile or DEFAULT_PROFILE)
    primary = settings.llm_primary_provider
    judge = settings.llm_judge_provider or primary
    routes = {}
    for name in (RouteName.ASSISTANT, RouteName.GRADER, RouteName.SUMMARIZER):
        routes[name] = _balanced(settings, name, settings.llm_model_name, profile)
    # Guard and judge have one provider each: no silent move to a model of unknown behaviour.
    for name, model, provider in (
        (RouteName.GUARD, settings.guard_model_name, settings.llm_guard_provider),
        (RouteName.JUDGE, settings.judge_model_name, judge),
    ):
        routes[name] = GatewayRoute(name, model, (_required(settings, provider, model, 100),))
    return routes


def _required(settings: Settings, provider: str, model: str, weight: int) -> Target:
    served = get_provider(settings, provider).model(model)
    if served is None:
        raise ValueError(f"provider {provider!r} does not host the model {model!r}")
    return Target(provider, served, weight)


def _balanced(settings: Settings, name: RouteName, model: str, profile: dict) -> GatewayRoute:
    routing, fallback = profile["routing"], bool(profile.get("fallback"))
    weights = (routing.get("primary", 0), routing.get("backup", 0))
    backup = settings.llm_backup_provider
    usable = (
        bool(backup)
        and backup != settings.llm_primary_provider
        and configured(settings, backup)
        and get_provider(settings, backup).model(model) is not None
    )
    if weights[1] and not usable:
        raise ValueError(
            f"GATEWAY_PROFILE={settings.gateway_profile} sends calls to the backup provider, "
            "but none is set up (LLM_BACKUP_PROVIDER and its credentials)"
        )
    targets = []
    if weights[0] or fallback:
        targets.append(_required(settings, settings.llm_primary_provider, model, weights[0]))
    if usable and (weights[1] or fallback):
        targets.append(_required(settings, backup, model, weights[1]))
    return GatewayRoute(name, model, tuple(targets), fallback=fallback and len(targets) > 1)
