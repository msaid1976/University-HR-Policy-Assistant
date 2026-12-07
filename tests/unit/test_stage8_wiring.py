"""Stage 8: the container hands the selected prompt set and the online evaluator to every user."""

from __future__ import annotations

from hr_assistant.core.container import AppContainer
from hr_assistant.prompts.registry import DEFAULT_VERSION, load_version
from tests.conftest import VALID_RUNTIME, FakeContainer


def test_the_prompt_set_reaches_the_runtime_and_the_answer_cache(make_settings):
    container = AppContainer(make_settings(**VALID_RUNTIME))
    container._redis = object()  # the gateway needs a client; nothing is called
    selected = load_version(DEFAULT_VERSION)
    assert container.prompts is selected
    assert container.graph_adapters().p is selected
    assert container.answer_cache.prompt_version == selected.fingerprint


def test_an_eval_prompt_override_replaces_the_set_everywhere(make_settings):
    container = AppContainer(make_settings(**VALID_RUNTIME))
    container._redis = object()
    other = load_version(DEFAULT_VERSION).model_copy(update={"version": "degraded-eval-only"})
    container.prompt_override = other
    assert container.graph_adapters().p is other
    assert container.answer_cache.prompt_version == other.fingerprint


async def test_the_chat_service_gets_the_prompts_and_online_eval(make_settings, fake_graph):
    container = FakeContainer(make_settings(**VALID_RUNTIME, online_eval_sample_rate=0.5))
    try:
        service = await container.chat_service()
        assert service._p is load_version(DEFAULT_VERSION)
        assert service._online_eval is container._online_eval is not None
        repository = (await container.review_service())._repo
        assert repository._prompt_version == load_version(DEFAULT_VERSION).fingerprint
    finally:
        await container.shutdown()
    assert container._online_eval is None  # drained and released at shutdown


async def test_online_eval_is_not_built_when_its_rate_is_zero(make_settings, fake_graph):
    container = FakeContainer(make_settings(**VALID_RUNTIME, online_eval_sample_rate=0))
    try:
        assert (await container.chat_service())._online_eval is None
    finally:
        await container.shutdown()
