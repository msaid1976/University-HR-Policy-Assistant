"""Rius tracing: optional, content-free, and never able to break startup or an LLM call.

`rius.init` is replaced by a fake client whose tracer writes real OpenTelemetry
spans to memory, so the tests see exactly which attributes would be exported.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
import rius
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from hr_assistant.observability.rius_setup import REDACTED, RiusTracing
from tests.unit.test_gateway import FakeRedis

GATEWAY_SETTINGS = {
    "groq_api_key": "groq-test-key",
    "gateway_user_hash_key": "gateway-test-hmac-key",
}


class _FakeClient:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.shutdowns = 0

    def get_tracer(self):
        return self.provider.get_tracer("test")

    def shutdown(self) -> None:
        self.shutdowns += 1

    @property
    def spans(self):
        return self.exporter.get_finished_spans()


@pytest.fixture
def fake_init(monkeypatch: pytest.MonkeyPatch):
    """Records rius.init arguments and returns an in-memory client."""
    state = SimpleNamespace(kwargs=None, error=None, client=_FakeClient())

    def init(**kwargs):
        if state.error:
            raise state.error
        state.kwargs = kwargs
        return state.client

    monkeypatch.setattr(rius, "init", init)
    monkeypatch.setattr(RiusTracing, "_client", None)
    yield state
    RiusTracing._client = None


def test_off_without_api_key(make_settings, fake_init):
    assert RiusTracing.configure(make_settings()) is False
    assert fake_init.kwargs is None and not RiusTracing.enabled()


def test_kill_switch_wins_over_api_key(make_settings, fake_init):
    assert RiusTracing.configure(make_settings(rius_api_key="ri_test", rius_disabled=True)) is False
    assert fake_init.kwargs is None


def test_starts_with_privacy_options_and_leaves_the_global_tracer_to_logfire(make_settings, fake_init):
    settings = make_settings(rius_api_key="ri_test", rius_service_name="hr-test")

    assert RiusTracing.configure(settings) is True

    kwargs = fake_init.kwargs
    assert kwargs["api_key"] == "ri_test" and kwargs["service_name"] == "hr-test"
    assert kwargs["capture_content"] is False
    assert kwargs["instruments"] == []  # only the gateway's own spans
    assert kwargs["bridge_foreign_provider"] is False  # Logfire spans never forwarded
    assert kwargs["set_global"] is False  # Logfire keeps the global provider
    assert kwargs["mask"]("What is Jordan's salary?") == REDACTED


def test_capture_content_env_cannot_turn_content_on(make_settings, fake_init, monkeypatch):
    monkeypatch.setenv("RIUS_CAPTURE_CONTENT", "true")
    RiusTracing.configure(make_settings(rius_api_key="ri_test"))
    assert fake_init.kwargs["capture_content"] is False  # explicit argument beats the env


def test_init_failure_leaves_app_running_without_rius(make_settings, fake_init):
    fake_init.error = TypeError("unhashable type: 'ProxyTracerProvider'")
    assert RiusTracing.configure(make_settings(rius_api_key="ri_test")) is False
    assert not RiusTracing.enabled()


def test_missing_package_leaves_app_running(make_settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "rius", None)  # import raises ImportError
    monkeypatch.setattr(RiusTracing, "_client", None)
    assert RiusTracing.configure(make_settings(rius_api_key="ri_test")) is False


def test_shutdown_flushes_once(make_settings, fake_init):
    RiusTracing.configure(make_settings(rius_api_key="ri_test"))
    RiusTracing.shutdown()
    RiusTracing.shutdown()
    assert fake_init.client.shutdowns == 1 and not RiusTracing.enabled()


def test_llm_call_is_a_no_op_when_off(fake_init):
    with RiusTracing.llm_call(route="guard", model="m") as span:
        span.record_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2)))
    assert fake_init.client.spans == ()


def test_rius_endpoint_must_be_https(make_settings):
    with pytest.raises(ValueError):
        make_settings(rius_endpoint="http://ingest.example")
    assert make_settings(rius_endpoint="").rius_endpoint is None


# ---- through the real gateway ---------------------------------------------------
class _FakeCompletions:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def create(self, **kwargs):
        if self.error:
            raise self.error
        return SimpleNamespace(
            model="openai/gpt-oss-safeguard-20b",
            choices=[SimpleNamespace(message=SimpleNamespace(content="Jordan earns RM 9,000"))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
        )


def _gateway(settings, completions):
    from hr_assistant.gateway.client import LLMGateway

    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return LLMGateway(settings, redis=FakeRedis(), client_factory=lambda **_: client)


async def _call(gateway):
    return await gateway.chat(
        "guard",
        [{"role": "user", "content": "What is Jordan's salary?"}],
        request_id="r1",
        user_id="employee-42",
        budget=gateway.request_budget(),
        max_tokens=50,
    )


async def test_gateway_span_has_route_model_and_tokens_only(make_settings, fake_init):
    settings = make_settings(rius_api_key="ri_test", **GATEWAY_SETTINGS)
    RiusTracing.configure(settings)

    await _call(_gateway(settings, _FakeCompletions()))

    [span] = fake_init.client.spans
    attrs = dict(span.attributes)
    assert span.parent is None  # a root span, not a child of Logfire's request span
    assert attrs["gen_ai.request.model"] == settings.guard_model_name
    assert attrs["gen_ai.response.model"] == "openai/gpt-oss-safeguard-20b"
    assert attrs["gen_ai.usage.input_tokens"] == 11 and attrs["gen_ai.usage.output_tokens"] == 7
    assert attrs["hr.gateway.route"] == "guard"
    exported = repr(attrs)
    for private in ("Jordan", "salary", "employee-42", "r1"):  # no content, user or request id
        assert private not in exported


async def test_gateway_error_is_recorded_without_its_message(make_settings, fake_init):
    settings = make_settings(rius_api_key="ri_test", **GATEWAY_SETTINGS)
    RiusTracing.configure(settings)

    with pytest.raises(ValueError):
        await _call(_gateway(settings, _FakeCompletions(ValueError("secret detail about Jordan"))))

    [span] = fake_init.client.spans
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "ValueError"
    assert span.events == ()  # no exception event carrying the message


async def test_gateway_works_when_the_rius_tracer_breaks(make_settings, fake_init, monkeypatch):
    settings = make_settings(rius_api_key="ri_test", **GATEWAY_SETTINGS)
    RiusTracing.configure(settings)
    monkeypatch.setattr(fake_init.client, "get_tracer", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    response = await _call(_gateway(settings, _FakeCompletions()))

    assert response.usage.total_tokens == 18 and fake_init.client.spans == ()
