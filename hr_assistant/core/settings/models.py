"""Model names and providers."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, SecretStr


class ModelSettings(BaseModel):
    """Model names and providers."""

    # ---- Models ------------------------------------------------------------
    llm_model_name: str = "openai/gpt-oss-20b"
    guard_model_name: str = "openai/gpt-oss-safeguard-20b"
    # Evaluation must be independent from the answer model (Stage 2).
    judge_model_name: str = "openai/gpt-oss-120b"
    # Retrieval (collection hr_policy_v2). Chosen by the retrieval eval
    # (chosen by comparing English and Malay retrieval).
    retrieval_embedding_model_name: str = "jina-embeddings-v3"
    jina_embedding_dimensions: int = 1024
    jina_reranker_model_name: str = "jina-reranker-v2-base-multilingual"
    reranker_score_threshold: float = 0.1
    jina_embed_batch_size: int = 64
    # ---- Model providers (the app calls them directly; gateway/providers.py) ------------
    llm_primary_provider: Literal["groq", "cloudflare", "mesh", "custom"] = "groq"
    # Used only when its credentials are set. Empty: no backup.
    llm_backup_provider: Literal["", "groq", "cloudflare", "mesh", "custom"] = "cloudflare"
    llm_guard_provider: Literal["groq", "cloudflare", "mesh", "custom"] = "groq"
    llm_judge_provider: Literal["", "groq", "cloudflare", "mesh", "custom"] = ""  # empty: the primary
    groq_api_key: SecretStr | None = None
    cloudflare_account_id: str = ""
    cloudflare_api_token: SecretStr | None = None
    mesh_api_key: SecretStr | None = None  # Mesh API gateway (meshapi.ai)
    llm_custom_base_url: str | None = None  # any OpenAI-compatible endpoint
    llm_custom_api_key: SecretStr | None = None
    # One call may take timeout x (1 + retries); a chat turn must finish within CHAT_TIMEOUT_SECONDS.
    llm_timeout_seconds: float = 30.0
    llm_fallback_timeout_seconds: float = 15.0  # while another provider can still be tried
    llm_max_retries: int = 1
    # A named profile from gateway/profiles.json (routing, models, limits). Empty: "failover".
    # A profile's values win over the settings they name.
    gateway_profile: str = ""
    gateway_max_llm_calls_per_request: int = 8
    gateway_max_tokens_per_request: int = 8_000
    gateway_daily_user_token_quota: int = 200_000
    gateway_circuit_failure_threshold: int = 5
    gateway_circuit_reset_seconds: float = 30.0
    gateway_user_hash_key: SecretStr | None = None
