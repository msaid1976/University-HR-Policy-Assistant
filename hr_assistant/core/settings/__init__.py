"""Application settings: the single source of truth for configuration.

Values come from environment variables and the project ``.env`` file.

Validation runs in two layers:

* **Format validators** (field / model validators) run whenever a value is
  *present*, e.g. a Qdrant URL must be http(s), a Cloudflare account id
  must have its shape. A malformed value fails at construction time.
* **Presence checks** (:meth:`Settings.require_runtime`) run once at app
  startup. Importing a module or running unit tests never requires real
  credentials.

The rules are ported from Code A's ``config.check_api_keys``.

The fields are grouped in the modules beside this one.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

from hr_assistant.core.settings.base import BASE_DIR, AppEnv, _secret
from hr_assistant.core.settings.validators import SettingsValidators


class Settings(SettingsValidators, BaseSettings):
    """All configuration for the HR Policy assistant."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @property
    def resolved_cache_backend(self) -> str:
        if self.cache_backend != "auto":
            return self.cache_backend
        return "redis" if self.secret("redis_url") else "memory"

    @property
    def graph_worst_case_llm_calls(self) -> int:
        """Non-guard model calls in the longest possible chat turn."""
        return 6 + 2 * self.graph_max_rewrites + 2 * self.graph_max_regenerations

    # ------------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------------
    @property
    def log_destinations(self) -> dict[str, bool]:
        """The local handlers for ``configure_logging``."""
        return {"to_console": self.log_to_console, "to_file": self.log_to_file}

    @property
    def is_production(self) -> bool:
        return self.app_env in {AppEnv.PRODUCTION, AppEnv.STAGING}

    @property
    def resolved_coordination_backend(self) -> str:
        if self.coordination_backend != "auto":
            return self.coordination_backend
        return "redis" if self.is_production else "memory"

    @property
    def dev_admin_enabled(self) -> bool:
        """Never by default: a deployment that forgot APP_ENV must not accept admin/admin."""
        return (
            self.allow_dev_admin
            and "app_env" in self.model_fields_set
            and not self.is_production
            and not self.trusted_hosts
        )

    @property
    def allowed_hosts(self) -> list[str]:
        """The ``Host`` values served ("*": any). Checking them stops DNS rebinding."""
        if not self.is_production:
            return ["localhost", "127.0.0.1", "testserver", *self.trusted_hosts]
        return ["localhost", "127.0.0.1", *self.trusted_hosts] if self.trusted_hosts else ["*"]

    def secret(self, name: str) -> str:
        """Return the plain value of a SecretStr field ('' when unset)."""
        return _secret(getattr(self, name))

    def missing_runtime_settings(self) -> list[str]:
        """Names of settings required to serve answers that are not set."""
        from hr_assistant.gateway.providers import required_settings

        required = {
            "JINA_API_KEY": self.jina_api_key,
            "QDRANT_URL": self.qdrant_url,
            "QDRANT_API_KEY": self.qdrant_api_key,
            "GATEWAY_USER_HASH_KEY": self.gateway_user_hash_key,
        }
        for name in {self.llm_primary_provider, self.llm_guard_provider, self.llm_judge_provider} - {""}:
            required.update(required_settings(self, name))
        if self.is_production:
            required.update(
                {
                    "DATABASE_URL": self.database_url,
                    "REDIS_URL": self.redis_url,
                    "LOGFIRE_TOKEN": self.logfire_token,
                    "JWT_SECRET": self.jwt_secret,
                }
            )
        return [name for name, value in required.items() if not value]

    def require_runtime(self) -> None:
        """Fail fast at startup when a required setting is missing."""
        missing = self.missing_runtime_settings()
        if missing:
            raise ValueError(
                "Missing required settings: " + ", ".join(missing) + ". Add them to your .env file."
            )


@lru_cache
def get_settings() -> Settings:
    """Process-wide cached settings."""
    return Settings()


__all__ = ["AppEnv", "BASE_DIR", "Settings", "get_settings"]
