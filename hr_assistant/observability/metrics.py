"""Monitoring signals for SLOs and alerts (Stage 8).

Counters, histograms and events, with **attributes only** (route, stage, category, outcome,
...): never a question, an answer, a token or a key. Each signal is

* kept in-process (:func:`snapshot`): tests read it, and it costs nothing; and
* sent to Logfire when Logfire is configured: metrics for charts, and a few events (records)
  that the alert queries in ``docs/observability/alerts.md`` read.

The signals:

| Name | Kind | Attributes | Emitted by |
|---|---|---|---|
| ``hr_chat_turns`` | counter | kind, outcome, source, cache | ``ChatService`` (every turn) |
| ``hr_chat_latency_seconds`` | histogram | kind, outcome | ``ChatService`` |
| ``hr_chat_errors`` | counter | kind, error | ``ChatService`` (a turn that raised) |
| ``hr_guard_verdicts`` | counter | stage, verdict, category, unavailable | ``ChatService`` |
| ``hr_gateway_failures`` | counter + event ``gateway call failed`` | route, kind | ``LLMGateway`` |
| ``hr_online_groundedness`` | histogram (0 or 1) + event ``online eval`` | prompt_version | online eval |
| ``hr_llm_cost_usd`` / ``hr_llm_tokens`` | counters | route, model | ``LLMGateway`` (Stage 7) |
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
MAX_SAMPLES_KEPT = 1000  # in-process copy only, per series: it must not grow without bound
_histograms: dict[tuple[str, tuple[tuple[str, str], ...]], deque[float]] = defaultdict(
    lambda: deque(maxlen=MAX_SAMPLES_KEPT)
)
_events: list[tuple[str, dict[str, Any]]] = []
_instruments: dict[str, Any] = {}
MAX_EVENTS_KEPT = 1000  # in-process copy only (tests); Logfire keeps the real history


def _key(attributes: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((name, str(value)) for name, value in attributes.items()))


def exporting() -> bool:
    from hr_assistant.observability.logfire_setup import ObservabilityManager

    return ObservabilityManager._configured


def _instrument(kind: str, name: str) -> Any:
    import logfire

    if name not in _instruments:
        factory = logfire.metric_counter if kind == "counter" else logfire.metric_histogram
        _instruments[name] = factory(name)
    return _instruments[name]


def count(name: str, value: float = 1.0, **attributes: Any) -> None:
    _counters[(name, _key(attributes))] += value
    if exporting():
        try:
            _instrument("counter", name).add(value, {k: str(v) for k, v in attributes.items()})
        except Exception as exc:  # noqa: BLE001 - telemetry never fails a request
            logger.warning("metric %s failed: %s", name, type(exc).__name__)


def observe(name: str, value: float, **attributes: Any) -> None:
    _histograms[(name, _key(attributes))].append(value)
    if exporting():
        try:
            _instrument("histogram", name).record(value, {k: str(v) for k, v in attributes.items()})
        except Exception as exc:  # noqa: BLE001
            logger.warning("metric %s failed: %s", name, type(exc).__name__)


def event(message: str, *, level: str = "info", **attributes: Any) -> None:
    """A Logfire record the alert queries can count (attributes only, no free text)."""
    _events.append((message, dict(attributes)))
    del _events[:-MAX_EVENTS_KEPT]
    if exporting():
        try:
            import logfire

            getattr(logfire, level)(message, **attributes)
        except Exception as exc:  # noqa: BLE001
            logger.warning("event %s failed: %s", message, type(exc).__name__)


def counter_value(name: str, **attributes: Any) -> float:
    """Sum of a counter over every series whose attributes include ``attributes``."""
    wanted = {(k, str(v)) for k, v in attributes.items()}
    return sum(value for (metric, key), value in _counters.items() if metric == name and wanted <= set(key))


def observations(name: str, **attributes: Any) -> list[float]:
    wanted = {(k, str(v)) for k, v in attributes.items()}
    return [
        v
        for (metric, key), values in _histograms.items()
        if metric == name and wanted <= set(key)
        for v in values
    ]


def events(message: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    return [item for item in _events if message is None or item[0] == message]


def reset() -> None:
    """Tests only."""
    _counters.clear()
    _histograms.clear()
    _events.clear()
