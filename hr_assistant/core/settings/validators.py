"""Validation of the settings: single values first, then combinations."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from pydantic import SecretStr, field_validator, model_validator

from hr_assistant.core.settings.agent import AgentSettings
from hr_assistant.core.settings.app import AppSettings
from hr_assistant.core.settings.models import ModelSettings
from hr_assistant.core.settings.observability import ObservabilitySettings
from hr_assistant.core.settings.retrieval import RetrievalSettings
from hr_assistant.core.settings.security import SecuritySettings


class SettingsValidators(
    AppSettings, ModelSettings, RetrievalSettings, AgentSettings, SecuritySettings, ObservabilitySettings
):
    """Format checks per field, then the rules that span fields."""

    # ------------------------------------------------------------------------
    # Format validators (only when a value is present)
    # ------------------------------------------------------------------------
    @field_validator("jwt_secret")
    @classmethod
    def _strong_secret(cls, value: SecretStr | None) -> SecretStr | None:
        text = value.get_secret_value() if value else ""
        if not text:
            return None
        if len(text) < 32 or text.startswith("generate-with-"):
            raise ValueError("JWT_SECRET must be at least 32 random characters, not the example placeholder")
        return value

    @field_validator("oidc_jwks_url", "oidc_issuer")
    @classmethod
    def _oidc_https(cls, value: str) -> str:
        value = value.strip()
        if value and urlparse(value).scheme != "https":
            raise ValueError("OIDC_ISSUER and OIDC_JWKS_URL must be https:// URLs")
        return value

    @field_validator("privacy_notice_url")
    @classmethod
    def _notice_url(cls, value: str) -> str:
        value = value.strip()
        if value:
            parsed = urlparse(value)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("PRIVACY_NOTICE_URL must be empty or an http(s) URL")
        return value

    @field_validator("privacy_contact")
    @classmethod
    def _contact(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 200:
            raise ValueError("PRIVACY_CONTACT must be at most 200 characters")
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        """Accept a comma-separated string or a JSON list (``["https://a", ...]``)."""
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                try:
                    value = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ValueError("CORS_ORIGINS JSON list is not valid JSON") from exc
            else:
                value = [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(value, list):
            for origin in value:
                parsed = urlparse(str(origin))
                if origin != "*" and (parsed.scheme not in {"http", "https"} or not parsed.netloc):
                    raise ValueError(f"Invalid CORS origin {origin!r}: must be '*' or an http(s) URL")
        return value

    @field_validator(
        "chat_timeout_seconds", "assistant_build_timeout_seconds", "assistant_retry_backoff_seconds"
    )
    @classmethod
    def _positive_seconds(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("hitl_notify_email_to", mode="before")
    @classmethod
    def _split_emails(cls, value: object) -> object:
        """Comma-separated addresses (or a JSON list)."""
        if isinstance(value, str):
            text = value.strip()
            value = json.loads(text) if text.startswith("[") else text.split(",")
        if isinstance(value, list):
            value = [str(item).strip() for item in value if str(item).strip()]
            for address in value:
                if address.count("@") != 1 or " " in address or "\n" in address:
                    raise ValueError(f"Invalid notification email address {address!r}")
        return value

    @field_validator("hitl_public_base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("HITL_PUBLIC_BASE_URL must be an http(s) URL")
        return value.rstrip("/")

    @field_validator("hitl_webhook_url")
    @classmethod
    def _webhook_https(cls, value: SecretStr | None) -> SecretStr | None:
        if value and value.get_secret_value() and urlparse(value.get_secret_value()).scheme != "https":
            raise ValueError("HITL_WEBHOOK_URL must be an https:// URL")
        return value or None

    @field_validator(
        "chat_max_concurrency",
        "memory_pool_max_size",
        "memory_max_history_tokens",
        "graph_turn_max_tokens",
        "hitl_review_sla_minutes",
        "hitl_sla_check_seconds",
        "smtp_port",
        "smtp_timeout_seconds",
    )
    @classmethod
    def _positive_concurrency(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("graph_max_rewrites", "graph_max_regenerations")
    @classmethod
    def _small_loop_limit(cls, value: int) -> int:
        if not 0 <= value <= 3:
            raise ValueError("must be between 0 and 3")
        return value

    @field_validator("qdrant_url")
    @classmethod
    def _valid_qdrant_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.hostname.endswith(".example.com")
        ):
            raise ValueError(
                "QDRANT_URL must be the http(s) endpoint of your Qdrant cluster "
                "(for example https://<cluster-id>.<region>.cloud.qdrant.io)."
            )
        return value

    @field_validator("cloudflare_account_id")
    @classmethod
    def _cloudflare_account(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[0-9a-fA-F]{32}", value):
            raise ValueError("CLOUDFLARE_ACCOUNT_ID is the 32-character id from the Cloudflare dashboard")
        return value

    @field_validator(
        "llm_timeout_seconds",
        "llm_fallback_timeout_seconds",
        "readiness_timeout_seconds",
        "gateway_circuit_reset_seconds",
    )
    @classmethod
    def _positive_float(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("llm_max_retries")
    @classmethod
    def _non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("cannot be negative")
        return value

    @field_validator("reranker_score_threshold")
    @classmethod
    def _unit_interval(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("must be between 0 and 1")
        return value

    @field_validator("rius_endpoint", "llm_custom_base_url", "logfire_base_url")
    @classmethod
    def _https_endpoint(cls, value: str | None) -> str | None:
        if value and urlparse(value).scheme != "https":
            raise ValueError("RIUS_ENDPOINT, LLM_CUSTOM_BASE_URL and LOGFIRE_BASE_URL must be https:// URLs")
        return value or None

    @field_validator("trusted_proxy_hops")
    @classmethod
    def _proxy_hops(cls, value: int) -> int:
        if not 0 <= value <= 5:
            raise ValueError("TRUSTED_PROXY_HOPS must be between 0 and 5")
        return value

    @field_validator("trusted_hosts", mode="before")
    @classmethod
    def _host_names(cls, value: object) -> object:
        if isinstance(value, str):
            value = [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            for host in value:
                if "/" in host or " " in host or host == "*":
                    raise ValueError(f"Invalid trusted host {host!r}: use a host name")
        return value

    @field_validator("trusted_link_domains", mode="before")
    @classmethod
    def _split_domains(cls, value: object) -> object:
        """Accept a comma-separated string or a JSON list of bare domain names."""
        if isinstance(value, str):
            text = value.strip()
            value = json.loads(text) if text.startswith("[") else text.split(",")
        if isinstance(value, list):
            value = [str(item).strip().lower() for item in value if str(item).strip()]
            for domain in value:
                if "/" in domain or ":" in domain or " " in domain:
                    raise ValueError(f"Invalid trusted link domain {domain!r}: use a bare domain name")
        return value

    @field_validator(
        "max_body_bytes",
        "chunk_size",
        "gateway_max_llm_calls_per_request",
        "gateway_max_tokens_per_request",
        "gateway_daily_user_token_quota",
        "gateway_circuit_failure_threshold",
        "jina_embedding_dimensions",
        "ingestion_max_upload_bytes",
        "jina_embed_batch_size",
        "guard_rate_limit_requests",
        "guard_rate_limit_window_seconds",
        "auth_session_minutes",
        "auth_login_attempts_per_minute",
        "answer_cache_ttl_seconds",
        "embedding_cache_ttl_seconds",
        "cost_retention_days",
        "retention_threads_days",
        "retention_feedback_days",
        "retention_reviews_days",
        "retention_audit_days",
        "retention_logs_days",
        "retention_archived_document_days",
        "retention_pending_upload_days",
        "retention_security_events_days",
    )
    @classmethod
    def _positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("semantic_cache_threshold")
    @classmethod
    def _similarity(cls, value: float) -> float:
        # Measured with jina-embeddings-v3 (Stage 7 report): rewordings of one question score
        # >= 0.99, while "paid" vs "unpaid" annual leave scores 0.9155. Below 0.93 such
        # questions, which have different answers, would share one.
        if not 0.93 <= value <= 1.0:
            raise ValueError("SEMANTIC_CACHE_THRESHOLD must be between 0.93 and 1.0")
        return value

    @field_validator("prompt_version")
    @classmethod
    def _known_prompt_version(cls, value: str) -> str:
        """The app must not start with a prompt set that does not exist or does not validate."""
        from hr_assistant.prompts.registry import load_version

        load_version(value)  # raises ValueError / ValidationError with the reason
        return value

    @field_validator(
        "eval_min_correctness", "eval_min_groundedness", "eval_min_behaviour", "online_eval_sample_rate"
    )
    @classmethod
    def _fraction(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("must be between 0 and 1")
        return value

    @field_validator("eval_max_p95_seconds", "online_eval_max_concurrency")
    @classmethod
    def _positive_number(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("eval_case_delay_seconds")
    @classmethod
    def _non_negative_delay(cls, value: float) -> float:
        if value < 0:
            raise ValueError("cannot be negative")
        return value

    @field_validator("eval_limit", mode="before")
    @classmethod
    def _positive_limit(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None  # EVAL_LIMIT= (empty): every case
        if int(value) <= 0:  # type: ignore[call-overload]
            raise ValueError("EVAL_LIMIT must be a positive number of cases")
        return value

    @field_validator("semantic_cache_collection")
    @classmethod
    def _collection_name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise ValueError("SEMANTIC_CACHE_COLLECTION must be 1-64 letters, digits, '_' or '-'")
        return value

    @field_validator("llm_prices", mode="before")
    @classmethod
    def _prices(cls, value: object) -> object:
        """JSON object: {"model": [input_usd_per_1m, output_usd_per_1m], ...}."""
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return {}
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("LLM_PRICES must be a JSON object") from exc
        if not isinstance(value, dict):
            raise ValueError("LLM_PRICES must be a JSON object")
        for model, price in value.items():
            if (
                not isinstance(price, list | tuple)
                or len(price) != 2
                or not all(isinstance(p, int | float) and p >= 0 for p in price)
            ):
                raise ValueError(f"LLM_PRICES[{model!r}] must be [input, output] USD per 1M tokens, >= 0")
        return value

    @field_validator("log_level")
    @classmethod
    def _log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    @model_validator(mode="before")
    @classmethod
    def _apply_gateway_profile(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        name = str(data.get("gateway_profile") or "").strip()
        if not name:
            return {**data, "gateway_profile": ""} if "gateway_profile" in data else data
        from hr_assistant.gateway.profiles import get_profile, setting_overrides

        return {**data, **setting_overrides(get_profile(name)), "gateway_profile": name}

    @model_validator(mode="after")
    def _cross_field(self) -> SettingsValidators:
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be >= 0 and smaller than CHUNK_SIZE")
        if self.is_production and "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS must not contain '*' in production")
        longest = max(self.retention_threads_days, self.retention_feedback_days, self.retention_reviews_days)
        if self.retention_audit_days < longest:
            raise ValueError(
                "RETENTION_AUDIT_DAYS must not be shorter than the retention of the records it describes"
            )
        if self.is_production and self.langsmith_content_tracing:
            raise ValueError(
                "LANGSMITH_CONTENT_TRACING sends employee text to a third party and is not "
                "allowed in production/staging"
            )
        if self.is_production and not self.pii_redaction_enabled:
            raise ValueError("PII_REDACTION_ENABLED must be true in production/staging")
        oidc = (self.oidc_issuer, self.oidc_audience, self.oidc_jwks_url)
        if any(oidc) and not all(oidc):
            raise ValueError("Set OIDC_ISSUER, OIDC_AUDIENCE and OIDC_JWKS_URL together, or none of them")
        if not (self.log_to_console or self.log_to_file or (self.log_to_logfire and self.logfire_token)):
            raise ValueError(
                "Logs would go nowhere: switch on LOG_TO_CONSOLE or LOG_TO_FILE "
                "(or LOG_TO_LOGFIRE with LOGFIRE_TOKEN)"
            )
        needed = self.graph_worst_case_llm_calls
        if self.graph_turn_max_llm_calls < needed:
            raise ValueError(
                f"GRAPH_TURN_MAX_LLM_CALLS must be at least {needed} for "
                "GRAPH_MAX_REWRITES/GRAPH_MAX_REGENERATIONS, or answers end as 'insufficient'"
            )
        if self.is_production and self.coordination_backend == "memory":
            raise ValueError("COORDINATION_BACKEND=memory is per-process; use redis in production/staging")
        if self.is_production and self.cache_backend == "memory":
            # A per-process cache cannot be invalidated by a publish in another worker.
            raise ValueError("CACHE_BACKEND=memory is per-process; use redis in production/staging")
        return self
