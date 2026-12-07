"""Settings: format validation, presence checks, env parsing."""

import pytest
from pydantic import ValidationError

from hr_assistant.core.settings import AppEnv


def test_defaults_build_without_any_credentials(make_settings):
    settings = make_settings()
    assert settings.app_env is AppEnv.DEVELOPMENT
    assert settings.llm_model_name == "openai/gpt-oss-20b"
    assert settings.missing_runtime_settings()  # nothing configured -> reported, not raised


def test_valid_runtime_settings_pass(runtime_settings):
    assert runtime_settings.missing_runtime_settings() == []
    runtime_settings.require_runtime()  # does not raise


def test_gateway_user_hash_key_is_a_runtime_requirement(make_settings):
    from tests.conftest import VALID_RUNTIME

    missing = make_settings(**{**VALID_RUNTIME, "gateway_user_hash_key": None}).missing_runtime_settings()
    assert "GATEWAY_USER_HASH_KEY" in missing


def test_require_runtime_lists_missing_names(make_settings):
    with pytest.raises(ValueError) as err:
        make_settings(jina_api_key="x").require_runtime()
    message = str(err.value)
    assert "QDRANT_URL" in message and "GROQ_API_KEY" in message
    assert "JINA_API_KEY" not in message


def test_production_additionally_requires_infra(make_settings):
    from tests.conftest import VALID_RUNTIME

    missing = make_settings(app_env="production", **VALID_RUNTIME).missing_runtime_settings()
    assert set(missing) == {"DATABASE_URL", "REDIS_URL", "LOGFIRE_TOKEN"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("qdrant_url", "ftp://cluster.qdrant.io"),
        ("qdrant_url", "https://my-cluster.example.com"),
        ("qdrant_url", "not-a-url"),
        ("llm_primary_provider", "portkey"),
        ("llm_guard_provider", ""),
        ("llm_backup_provider", "elsewhere"),
        ("cloudflare_account_id", "../../zones"),
        ("llm_custom_base_url", "http://models.example/v1"),
        ("llm_timeout_seconds", 0),
        ("gateway_max_llm_calls_per_request", 0),
        ("gateway_max_tokens_per_request", 0),
        ("gateway_daily_user_token_quota", 0),
        ("gateway_circuit_failure_threshold", 0),
        ("gateway_circuit_reset_seconds", 0),
        ("reranker_score_threshold", 1.5),
        ("jina_embedding_dimensions", 0),
        ("ingestion_max_upload_bytes", 0),
        ("llm_max_retries", -1),
        ("max_body_bytes", 0),
        ("log_level", "VERBOSE"),
        ("app_env", "prod"),
    ],
)
def test_invalid_values_are_rejected(make_settings, field, value):
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


def test_chunk_overlap_must_be_smaller_than_chunk_size(make_settings):
    with pytest.raises(ValidationError):
        make_settings(chunk_size=100, chunk_overlap=100)


def test_wildcard_cors_rejected_in_production(make_settings):
    with pytest.raises(ValidationError):
        make_settings(app_env="production", cors_origins="*")


def test_values_are_read_from_environment(make_settings, monkeypatch):
    monkeypatch.setenv("LLM_MODEL_NAME", "openai/gpt-oss-120b")
    monkeypatch.setenv("CORS_ORIGINS", "https://hr.example.org, https://intranet.example.org")
    monkeypatch.setenv("LLM_BACKUP_PROVIDER", "custom")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    settings = make_settings()
    assert settings.llm_model_name == "openai/gpt-oss-120b"
    assert settings.cors_origins == ["https://hr.example.org", "https://intranet.example.org"]
    assert settings.llm_backup_provider == "custom"
    assert settings.langsmith_tracing is True


def test_empty_optional_values_become_none(make_settings):
    settings = make_settings(llm_custom_base_url="", qdrant_url="")
    assert settings.llm_custom_base_url is None
    assert settings.qdrant_url is None


def test_secrets_are_not_exposed_in_repr(runtime_settings):
    text = repr(runtime_settings) + str(runtime_settings.model_dump())
    assert "groq-test-key" not in text
    assert "qdrant-test-key" not in text
    assert runtime_settings.secret("groq_api_key") == "groq-test-key"


def test_cors_origins_accepts_json_list(make_settings, monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", '["https://hr.example.org", "http://localhost:8080"]')
    assert make_settings().cors_origins == ["https://hr.example.org", "http://localhost:8080"]


@pytest.mark.parametrize("origins", ["hr.example.org", "ftp://x.org", '["not a url"]', "[broken json"])
def test_invalid_cors_origins_rejected(make_settings, origins):
    with pytest.raises(ValidationError):
        make_settings(cors_origins=origins)


@pytest.mark.parametrize(
    "field", ["chat_timeout_seconds", "assistant_build_timeout_seconds", "chat_max_concurrency"]
)
def test_chat_limits_must_be_positive(make_settings, field):
    with pytest.raises(ValidationError):
        make_settings(**{field: 0})
