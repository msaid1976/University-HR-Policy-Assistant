"""Stage 9: the audit service, what leaves the app by default, and the privacy settings."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import anyio
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from hr_assistant.auth.dependencies import current_principal, require_role
from hr_assistant.auth.rbac import Principal, UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import AuthenticationError, AuthorizationError
from hr_assistant.gateway.budget import DailyUserQuota
from hr_assistant.hitl.repository import utc_now
from hr_assistant.memory.sql import SqliteDatabase
from hr_assistant.observability.audit import AUTH_FAIL_ROWS_PER_MINUTE, EVENTS, AuditService
from hr_assistant.observability.tracing import apply_tracing_policy
from tests.conftest import VALID_RUNTIME, FakeContainer
from tests.unit.quota_fakes import QuotaRedis
from tests.unit.test_gateway import FakeRedis


@pytest.fixture
async def audit():
    db = await SqliteDatabase.open(":memory:")
    service = AuditService(db, secret=b"audit-test-key")
    await service.setup()
    yield service
    await db.aclose()


# ---- the audit service --------------------------------------------------------------------------
def test_the_planned_event_types():
    assert set(EVENTS) == {
        "chat",
        "refuse",
        "escalate",
        "review",
        "ingest",
        "publish",
        "delete",
        "auth_fail",
        "login",
        "user_admin",
        "privacy_request",
    }


async def test_a_question_is_stored_only_as_a_keyed_hash(audit):
    await audit.record("chat", actor="emp", question="How much leave do I get?", trace=["Route: kb"])
    await audit.record("chat", actor="emp", question="  how much LEAVE do I get ")
    first, second = await audit.for_actor("emp")
    assert first.question_hash == second.question_hash and len(first.question_hash) == 64
    assert "leave" not in str(first).lower() and first.trace == ["Route: kb"]
    other_key = AuditService(audit._db, secret=b"another-key")
    assert other_key.question_hash("How much leave do I get?") != first.question_hash


async def test_an_unknown_event_is_refused_and_long_fields_are_cut(audit):
    with pytest.raises(ValueError, match="unknown audit event"):
        await audit.record("signed_in_somehow", actor="emp")
    await audit.record("chat", actor="emp", detail="x" * 900, trace=["y" * 900] * 90)
    [row] = await audit.for_actor("emp")
    assert len(row.detail) == 200 and len(row.trace) == 40 and len(row.trace[0]) == 200


async def test_a_failed_write_is_counted_not_raised(audit, monkeypatch):
    from hr_assistant.observability import metrics

    async def broken(*args, **kwargs):
        raise ConnectionError("down")

    metrics.reset()
    monkeypatch.setattr(audit._db, "execute", broken)
    await audit.record_safely("chat", actor="emp")
    assert metrics.counter_value("hr_audit_write_failures", event="chat") == 1
    metrics.reset()


async def test_pseudonymising_changes_one_users_rows_only(audit):
    await audit.record("chat", actor="emp-a", question="q")
    await audit.record("chat", actor="emp-b", question="q")
    pseudonym, changed = await audit.pseudonymise("emp-a")
    assert changed == 1 and pseudonym.startswith("erased:") and "emp-a" not in pseudonym
    assert await audit.for_actor("emp-a") == []
    [erased] = await audit.for_actor(pseudonym)
    assert erased.question_hash == "" and erased.event == "chat"
    assert (await audit.for_actor("emp-b"))[0].question_hash
    assert audit.new_pseudonym() != audit.new_pseudonym()


async def test_retention_purges_only_older_rows(audit):
    await audit.record("chat", actor="emp")
    assert await audit.purge_before(utc_now() - timedelta(days=1)) == 0
    assert await audit.purge_before(utc_now() + timedelta(seconds=1), dry_run=True) == 1
    assert len(await audit.for_actor("emp")) == 1
    assert await audit.purge_before(utc_now() + timedelta(seconds=1)) == 1
    assert await audit.for_actor("emp") == []


# ---- refused callers ----------------------------------------------------------------------------
def _request(path):
    return Request({"type": "http", "method": "GET", "path": path, "headers": []})


async def test_refused_callers_are_audited(make_settings, audit):
    container = AppContainer(make_settings(app_env="production"))
    container._audit = audit
    with pytest.raises(AuthenticationError):
        await current_principal(_request("/api/chat"), container, "request-1")
    employee = Principal(profile=UserProfile(user_id="emp", role="employee"), role="employee", via="bearer")
    with pytest.raises(AuthorizationError):
        await require_role("hr_admin")(_request("/api/admin/costs"), employee, container, "request-2")
    [anonymous] = await audit.for_actor("unidentified")
    assert (anonymous.event, anonymous.subject, anonymous.request_id) == (
        "auth_fail",
        "/api/chat",
        "request-1",
    )
    [refused] = await audit.for_actor("emp")
    assert (refused.event, refused.subject, refused.outcome) == (
        "auth_fail",
        "/api/admin/costs",
        "wrong_role",
    )


async def test_auditing_before_the_log_is_ready_does_not_fail_or_build_the_app(make_settings):
    container = AppContainer(make_settings())
    await container.audit_safely("auth_fail", actor="unidentified")
    assert container._chat_service is None


# ---- what leaves the app ------------------------------------------------------------------------
def test_a_regional_logfire_url_is_passed_on(make_settings, monkeypatch):
    import logfire

    from hr_assistant.observability.logfire_setup import ObservabilityManager

    options: dict = {}
    monkeypatch.setattr(ObservabilityManager, "_configured", False)
    monkeypatch.setattr(ObservabilityManager, "_bridge_std_logging", staticmethod(lambda: None))
    monkeypatch.setattr(logfire, "configure", lambda **kwargs: options.update(kwargs))
    monkeypatch.setattr(logfire, "instrument_httpx", lambda: None)
    ObservabilityManager(make_settings(logfire_base_url="https://logfire-eu.pydantic.dev")).configure()
    assert options["advanced"].base_url == "https://logfire-eu.pydantic.dev"


@pytest.fixture
def traced_environment(monkeypatch):
    """The Docker stack's situation: LANGSMITH_TRACING=true in the environment."""
    import langsmith
    from langsmith import utils

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    utils.get_env_var.cache_clear()
    langsmith.configure(enabled=None)  # an app built by an earlier test switched it off
    yield utils
    langsmith.configure(enabled=None)
    utils.get_env_var.cache_clear()


def test_langsmith_tracing_is_off_even_when_the_environment_turns_it_on(make_settings, traced_environment):
    from langchain_core.tracers.context import _tracing_v2_is_enabled

    assert traced_environment.tracing_is_enabled()
    assert apply_tracing_policy(make_settings(langsmith_tracing=True)) is False
    assert not traced_environment.tracing_is_enabled() and not _tracing_v2_is_enabled()
    assert apply_tracing_policy(make_settings(langsmith_content_tracing=True)) is True
    assert traced_environment.tracing_is_enabled()


async def test_building_the_chat_service_applies_the_tracing_policy(
    make_settings, fake_graph, traced_environment
):
    container = FakeContainer(make_settings(**VALID_RUNTIME, assistant_warmup=False))
    try:
        await container.chat_service()
        assert not traced_environment.tracing_is_enabled()
    finally:
        await container.shutdown()


# ---- the Redis quota counters -------------------------------------------------------------------
async def test_forgetting_a_user_deletes_todays_and_yesterdays_quota_keys():
    class _Redis(FakeRedis):
        async def delete(self, *keys):
            return sum(self.values.pop(key, None) is not None for key in keys)

    redis = _Redis()
    quota = DailyUserQuota(redis, 1000, "key", now=lambda: 10 * 86_400.0)
    mine, other = quota._key("emp-a", 10), quota._key("emp-b", 10)
    redis.values = {mine: 5, quota._key("emp-a", 9): 7, other: 3}
    assert await quota.forget("emp-a") == 2 and redis.values == {other: 3}


def test_the_container_has_no_quota_without_redis(make_settings):
    assert AppContainer(make_settings(**VALID_RUNTIME)).user_quota() is None


# ---- settings ------------------------------------------------------------------------------------
def test_privacy_defaults_are_the_protective_ones(make_settings):
    settings = make_settings()
    assert settings.pii_redaction_enabled is True
    assert settings.langsmith_content_tracing is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"retention_threads_days": 0},
        {"retention_logs_days": -1},
        {"retention_audit_days": 30},  # shorter than the records it describes
        {"llm_custom_base_url": "http://models.example/v1"},
        {"logfire_base_url": "logfire-eu.pydantic.dev"},
    ],
)
def test_invalid_privacy_settings_are_refused(make_settings, overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


@pytest.mark.parametrize("flag", ["langsmith_content_tracing"])
def test_production_refuses_to_send_text_to_third_party_logs(make_settings, flag):
    with pytest.raises(ValidationError, match="third"):
        make_settings(app_env="production", cors_origins="https://hr.example", **{flag: True})


# ---- the semantic cache -----------------------------------------------------------------------
async def test_removing_an_answers_vectors_from_qdrant():
    """Against an in-memory Qdrant: only the deleted answer's question vectors go."""
    from qdrant_client import AsyncQdrantClient

    from hr_assistant.cache.keys import QuestionFeatures
    from hr_assistant.cache.semantic_cache import QdrantSemanticIndex

    client = AsyncQdrantClient(":memory:")
    index = QdrantSemanticIndex(client, "hr_answer_cache", 4)
    features = QuestionFeatures.of("leave days")
    vector = [1.0, 0.0, 0.0, 0.0]
    try:
        await index.remove("never-stored")  # no collection yet: nothing to do, no error
        await index.ensure()
        await index.ensure()  # idempotent, so an older collection gets the new index
        await index.add(vector, scope="s1", key="mine", features=features, kb="1", ttl=60)
        await index.add(vector, scope="s2", key="other", features=features, kb="1", ttl=60)
        await index.remove("mine")
        assert await index.search(vector, scope="s1", features=features, threshold=0.9) is None
        assert (await index.search(vector, scope="s2", features=features, threshold=0.9)).key == "other"
    finally:
        await client.close()


async def test_an_audit_write_finishes_although_the_caller_is_cancelled(audit, monkeypatch):
    real = audit.record

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.3)
        await real(*args, **kwargs)

    monkeypatch.setattr(audit, "record", slow)
    with anyio.move_on_after(0.05):
        await audit.record_safely("review", actor="hr-1")
    assert len(await audit.for_actor("hr-1")) == 1


async def test_an_audit_write_that_times_out_is_counted(audit, monkeypatch):
    from hr_assistant.observability import metrics

    async def stuck(*args, **kwargs):
        await asyncio.sleep(30)

    metrics.reset()
    audit._write_timeout = 0.05
    monkeypatch.setattr(audit, "record", stuck)
    await audit.record_safely("chat", actor="emp")
    assert metrics.counter_value("hr_audit_write_failures", event="chat") == 1
    metrics.reset()


async def test_refused_callers_cannot_fill_the_audit_log(audit):
    from hr_assistant.observability import metrics

    metrics.reset()
    now = [0.0]
    audit._monotonic = lambda: now[0]
    for _ in range(AUTH_FAIL_ROWS_PER_MINUTE + 70):
        await audit.record_safely("auth_fail", actor="unidentified")
    await audit.record_safely("chat", actor="unidentified")  # other events are not limited
    assert len(await audit.for_actor("unidentified")) == AUTH_FAIL_ROWS_PER_MINUTE + 1
    assert metrics.counter_value("hr_audit_rows_throttled", event="auth_fail") == 70
    now[0] = 61.0
    await audit.record_safely("auth_fail", actor="unidentified")
    assert len(await audit.for_actor("unidentified")) == AUTH_FAIL_ROWS_PER_MINUTE + 2
    metrics.reset()


async def test_a_row_dropped_before_the_log_is_ready_is_counted(make_settings):
    from hr_assistant.observability import metrics

    metrics.reset()
    await AppContainer(make_settings(app_env="production")).audit_safely("auth_fail", actor="unidentified")
    assert metrics.counter_value("hr_audit_write_failures", event="auth_fail") == 1
    metrics.reset()


async def test_a_quota_reset_that_fails_can_be_tried_again():
    class _Broken(QuotaRedis):
        fail = True

        async def delete(self, *keys):
            if self.fail and not keys[0].startswith("hr:privacy:"):
                raise ConnectionError("redis")
            return await super().delete(*keys)

    redis = _Broken()
    quota = DailyUserQuota(redis, 1000, "key")
    with pytest.raises(ConnectionError):
        await quota.forget_once("emp-a")
    redis.fail = False
    assert await quota.forget_once("emp-a") is True
    assert await quota.forget_once("emp-a") is False and await quota.forget_once("emp-b") is True


# ---- deletion with the caches switched off ------------------------------------------------------
def test_cached_question_vectors_can_be_removed_with_the_embedding_cache_off(make_settings):
    options = VALID_RUNTIME | {"embedding_cache_enabled": False, "redis_url": "redis://127.0.0.1:1/0"}
    container = AppContainer(make_settings(**options))
    assert not hasattr(container.dense_embedder, "forget_queries")
    assert hasattr(container.query_vector_store(), "forget_queries")


@pytest.mark.parametrize("off", ["answer_cache_enabled", "semantic_cache_enabled"])
async def test_cached_answers_are_removed_with_a_cache_switched_off(make_settings, off):
    class _Index:
        removed: list[str] = []

        async def remove(self, key: str) -> None:
            self.removed.append(key)

    class _Container(FakeContainer):
        index = _Index()

        def semantic_index(self):
            return self.index

    container = _Container(make_settings(**VALID_RUNTIME, **{off: False}))
    _Index.removed = []
    await container.answer_cache.forget("answer-key")
    assert _Index.removed == ["answer-key"]  # the vectors are still removed


def test_production_refuses_to_switch_identifier_masking_off(make_settings):
    with pytest.raises(ValidationError, match="PII_REDACTION_ENABLED"):
        make_settings(app_env="production", cors_origins="https://hr.example", pii_redaction_enabled=False)
