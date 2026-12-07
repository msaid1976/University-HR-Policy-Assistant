"""Rius (GlassFlow) tracing of LLM calls: model, route and token usage, never content.

Logfire stays the primary observability backend (Plan). Rius adds an LLM-centric
view (calls, tokens, cost per model) and is optional:

* Off unless ``RIUS_API_KEY`` is set; ``RIUS_DISABLED=true`` is a kill switch.
* ``capture_content=False`` and a mask that blanks any content attribute, so no
  question, answer, prompt or retrieved text leaves the process, whatever the
  ``RIUS_CAPTURE_CONTENT`` environment variable says. The gateway only ever
  records the route, the model and token counts.
* ``instruments=[]``: no auto-instrumentation.
* ``set_global=False``: Logfire keeps the global OpenTelemetry tracer, and Rius
  spans come from the Rius client's own tracer. Logfire's spans (requests,
  URLs, logs) are never forwarded to Rius. This also avoids a glassflow-rius
  1.6.0 crash when another SDK holds the global provider (it hashes Logfire's
  proxy provider, which is unhashable).
* Any failure to start leaves the app running without Rius.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from hr_assistant.core.settings import Settings
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

REDACTED = "[redacted]"


def _mask(_value: Any) -> str:
    return REDACTED


class RiusTracing:
    """Process-wide Rius client. ``configure`` once at startup, after Logfire."""

    _client: Any | None = None

    @classmethod
    def configure(cls, settings: Settings) -> bool:
        """Start Rius if configured. Returns True when spans will be exported."""
        if cls._client is not None:
            return True
        api_key = settings.secret("rius_api_key")
        if not api_key or settings.rius_disabled:
            logger.info("Rius tracing off (no RIUS_API_KEY or RIUS_DISABLED=true)")
            return False
        try:
            import rius

            cls._client = rius.init(
                api_key=api_key,
                endpoint=settings.rius_endpoint,
                service_name=settings.rius_service_name,
                service_version=_app_version(),
                capture_content=False,
                mask=_mask,
                instruments=[],
                bridge_foreign_provider=False,
                set_global=False,
            )
        except Exception as exc:  # never block startup on telemetry
            cls._client = None
            logger.warning("Rius tracing failed to start (%s); continuing without it", type(exc).__name__)
            return False
        logger.info("Rius tracing on (service=%s)", settings.rius_service_name)
        return True

    @classmethod
    def enabled(cls) -> bool:
        return cls._client is not None

    @classmethod
    def shutdown(cls) -> None:
        client, cls._client = cls._client, None
        if client is None:
            return
        try:
            client.shutdown()  # flushes pending spans
        except Exception as exc:
            logger.warning("Rius shutdown failed (%s)", type(exc).__name__)

    @classmethod
    @contextmanager
    def llm_call(cls, *, route: str, model: str, provider: str = "groq") -> Iterator[LLMCallSpan]:
        """Span for one gateway call. A no-op when Rius is off; never raises on its own."""
        span = cls._start_span(route=route, model=model, provider=provider)
        if span is None:
            yield LLMCallSpan(None)
            return
        from opentelemetry.trace import Status, StatusCode

        try:
            yield LLMCallSpan(span)
        except BaseException as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))  # the type only, no message
            raise
        finally:
            span.end()

    @classmethod
    def _start_span(cls, *, route: str, model: str, provider: str) -> Any | None:
        if cls._client is None:
            return None
        try:
            from opentelemetry.context import Context
            from rius import semconv

            attributes = dict(semconv.kind_attributes(semconv.SpanKind.LLM))
            attributes.update(
                {
                    semconv.GEN_AI_OPERATION_NAME: "chat",
                    semconv.GEN_AI_REQUEST_MODEL: model,
                    semconv.GEN_AI_PROVIDER_NAME: provider,
                    "hr.gateway.route": route,
                }
            )
            # A root span: the Logfire request span lives in another provider.
            return cls._client.get_tracer().start_span(
                f"chat {model}",
                kind=semconv.otel_span_kind(semconv.SpanKind.LLM),
                attributes=attributes,
                context=Context(),
            )
        except Exception as exc:  # telemetry must never break a paid call
            logger.debug("Rius span not started (%s)", type(exc).__name__)
            return None


class LLMCallSpan:
    """What the gateway may record: response model and token counts. Nothing else."""

    def __init__(self, span: Any | None) -> None:
        self._span = span

    def record_usage(self, response: Any) -> None:
        if self._span is None:
            return
        try:
            from rius import Generation, semconv

            usage = getattr(response, "usage", None)
            Generation(self._span).set_usage(
                input_tokens=getattr(usage, "prompt_tokens", None),
                output_tokens=getattr(usage, "completion_tokens", None),
            )
            response_model = getattr(response, "model", None)
            if isinstance(response_model, str):
                self._span.set_attribute(semconv.GEN_AI_RESPONSE_MODEL, response_model)
        except Exception as exc:
            logger.debug("Rius usage not recorded (%s)", type(exc).__name__)


def _app_version() -> str | None:
    try:
        from hr_assistant import __version__

        return str(__version__)
    except Exception:
        return None
