"""The model providers the app can call, each through its OpenAI-compatible API.

* ``groq`` — hosts every model the app uses.
* ``cloudflare`` — Workers AI; has the gpt-oss models but not the guard (safeguard) model.
* ``mesh`` — Mesh API, a paid gateway to many providers; has all three models.
* ``custom`` — any other OpenAI-compatible endpoint (``LLM_CUSTOM_BASE_URL`` and
  ``LLM_CUSTOM_API_KEY``), for example a paid service chosen for production.

A provider is usable only when its credentials are set.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the settings import this module
    from hr_assistant.core.settings import Settings

PROVIDERS = ("groq", "cloudflare", "mesh", "custom")
GROQ_URL = "https://api.groq.com/openai/v1"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4/accounts"
MESH_URL = "https://api.meshapi.ai/v1"
# The app's model names -> Cloudflare's. Anything else must already be a "@cf/..." name.
CLOUDFLARE_MODELS = {
    "openai/gpt-oss-20b": "@cf/openai/gpt-oss-20b",
    "openai/gpt-oss-120b": "@cf/openai/gpt-oss-120b",
}


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str = field(repr=False)
    check_url: str  # an authenticated GET, for readiness
    unsupported: tuple[str, ...] = ()  # request parameters not to send

    def model(self, name: str) -> str | None:
        """The provider's name for a model, or None if it does not host it."""
        if self.name != "cloudflare":
            return name
        return name if name.startswith("@cf/") else CLOUDFLARE_MODELS.get(name)


def required_settings(settings: Settings, name: str) -> dict[str, object]:
    """Environment name -> value, for everything the provider needs."""
    if name == "groq":
        return {"GROQ_API_KEY": settings.groq_api_key}
    if name == "mesh":
        return {"MESH_API_KEY": settings.mesh_api_key}
    if name == "cloudflare":
        return {
            "CLOUDFLARE_ACCOUNT_ID": settings.cloudflare_account_id,
            "CLOUDFLARE_API_TOKEN": settings.cloudflare_api_token,
        }
    return {
        "LLM_CUSTOM_BASE_URL": settings.llm_custom_base_url,
        "LLM_CUSTOM_API_KEY": settings.llm_custom_api_key,
    }


def configured(settings: Settings, name: str) -> bool:
    values = required_settings(settings, name).values()
    return all(v.get_secret_value() if hasattr(v, "get_secret_value") else v for v in values)


def get_provider(settings: Settings, name: str) -> Provider:
    if not configured(settings, name):
        needed = " and ".join(required_settings(settings, name))
        raise ValueError(f"provider {name!r} needs {needed}")
    if name == "groq":
        return Provider(name, GROQ_URL, settings.secret("groq_api_key"), f"{GROQ_URL}/models")
    if name == "cloudflare":
        account = f"{CLOUDFLARE_API}/{settings.cloudflare_account_id}"
        return Provider(
            name,
            f"{account}/ai/v1",
            settings.secret("cloudflare_api_token"),
            f"{account}/ai/models/search",
            unsupported=("reasoning_effort",),  # not documented by Cloudflare for this API
        )
    if name == "mesh":
        return Provider(name, MESH_URL, settings.secret("mesh_api_key"), f"{MESH_URL}/models")
    base = str(settings.llm_custom_base_url).rstrip("/")
    return Provider(name, base, settings.secret("llm_custom_api_key"), f"{base}/models")
