"""Tracing and monitoring services."""

from __future__ import annotations

from pydantic import BaseModel, SecretStr


class ObservabilitySettings(BaseModel):
    """Tracing and monitoring services."""

    # ---- Observability -------------------------------------------------------
    logfire_token: SecretStr | None = None
    logfire_service_name: str = "hr-policy-assistant"
    # Rius (GlassFlow) LLM-call tracing. Optional: off without RIUS_API_KEY.
    # Prompt and answer content is never sent, whatever RIUS_CAPTURE_CONTENT says.
    rius_api_key: SecretStr | None = None
    rius_service_name: str = "hr-policy-assistant"
    rius_disabled: bool = False
    rius_endpoint: str | None = None  # None: the SDK default (EU ingest)
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr | None = None
    langsmith_endpoint: str | None = None
    langsmith_project: str | None = None
