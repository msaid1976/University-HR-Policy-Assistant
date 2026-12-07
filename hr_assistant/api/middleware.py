"""ASGI middlewares (pure ASGI: streaming-safe and low overhead).

Order (outermost first) is set in :func:`hr_assistant.api.main.create_app`:

1. SecurityHeadersMiddleware - CSP, nosniff, frame-deny, HSTS (prod) on *every* response
2. CORSMiddleware (Starlette)- allow-list from settings (also on safe 500s)
3. RequestIdMiddleware       - correlation id, context binding, safe 500s
4. BodySizeLimitMiddleware   - 413 before the body reaches a handler
"""

from __future__ import annotations

import json
import re
from uuid import uuid4

import logfire
from opentelemetry import trace
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hr_assistant.observability.logger import get_logger, reset_request_id, set_request_id

logger = get_logger(__name__)

REQUEST_ID_HEADER = "x-request-id"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{8,64}$")
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


async def _send_json(
    send: Send, status: int, body: dict, headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class RequestIdMiddleware:
    """Assign/propagate ``X-Request-ID`` and turn unhandled errors into safe 500s.

    * A valid incoming id is reused (tracing across services); otherwise a new
      one is generated. Invalid ids are never echoed (header injection).
    * The id is bound to the logging context and Logfire baggage, so every log
      line and span of this request carries it.
    * Unhandled exceptions are logged with the traceback, and the client gets
      only a generic message plus the request id. ``str(exc)`` is never leaked.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = ""
        for name, value in scope.get("headers", []):
            if name == REQUEST_ID_HEADER.encode():
                incoming = value.decode("latin-1")
                break
        request_id = incoming if _VALID_REQUEST_ID.fullmatch(incoming) else uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        header = (REQUEST_ID_HEADER.encode(), request_id.encode())
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                message.setdefault("headers", [])
                message["headers"] = [*message["headers"], header]
            await send(message)

        token = set_request_id(request_id)
        # The OpenTelemetry server span (Logfire) wraps this middleware: tag it.
        trace.get_current_span().set_attribute("request_id", request_id)
        try:
            with logfire.set_baggage(request_id=request_id):
                await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("Unhandled error on %s %s", scope.get("method"), scope.get("path"))
            if response_started:
                raise
            await _send_json(
                send,
                500,
                {"detail": "Internal server error.", "request_id": request_id},
                [header],
            )
        finally:
            reset_request_id(token)


class ClientAddressMiddleware:
    """Behind a load balancer, the connecting address is the balancer's. Take the caller's from
    ``X-Forwarded-For``, counting ``hops`` entries from the right: those were appended by our
    own proxies; anything further left was sent by the caller and is not trusted."""

    def __init__(self, app: ASGIApp, *, hops: int) -> None:
        self.app = app
        self.hops = hops

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self.hops:
            forwarded = ",".join(
                value.decode("latin-1")
                for name, value in scope.get("headers", [])
                if name == b"x-forwarded-for"
            )
            entries = [item.strip() for item in forwarded.split(",") if item.strip()]
            if len(entries) >= self.hops:
                scope = {**scope, "client": (entries[-self.hops][:64], 0)}
        await self.app(scope, receive, send)


HEALTH_PATHS = frozenset({"/api/health", "/api/ready"})


class HostCheckMiddleware(TrustedHostMiddleware):
    """Refuses unknown ``Host`` names (DNS rebinding). Health checks come by IP address from
    containers and load balancers and reveal nothing, so they are not checked."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in HEALTH_PATHS:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class SecurityHeadersMiddleware:
    """Adds browser-hardening headers to every HTTP response."""

    CSP = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )

    def __init__(self, app: ASGIApp, *, hsts: bool = False) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_docs = scope.get("path", "").startswith(_DOCS_PATHS)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {name.lower() for name, _ in headers}
                extra = {
                    b"x-content-type-options": b"nosniff",
                    b"x-frame-options": b"DENY",
                    b"referrer-policy": b"strict-origin-when-cross-origin",
                    b"permissions-policy": b"camera=(), microphone=(), geolocation=()",
                    b"cross-origin-opener-policy": b"same-origin",
                }
                if not is_docs:  # Swagger UI loads assets from a CDN
                    extra[b"content-security-policy"] = self.CSP.encode()
                if self.hsts:
                    extra[b"strict-transport-security"] = b"max-age=31536000; includeSubDomains"
                headers.extend((k, v) for k, v in extra.items() if k not in existing)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class BodySizeLimitMiddleware:
    """Reject request bodies larger than ``max_bytes`` with HTTP 413.

    Checks ``Content-Length`` up front, and also counts streamed (chunked)
    bodies so a missing or false header cannot bypass the limit.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int, path_limits: dict[str, int] | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes
        # Larger limits for specific paths (the admin document upload).
        self.path_limits = dict(path_limits or {})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        max_bytes = self.path_limits.get(scope.get("path", ""), self.max_bytes)
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    await _send_json(send, 400, {"detail": "Invalid Content-Length header."})
                    return
                if declared > max_bytes:
                    await _send_json(send, 413, {"detail": "Request body is too large."})
                    return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_bytes:
                    raise _BodyTooLarge(status_code=413, detail="Request body is too large.")
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if response_started:
                raise
            await _send_json(send, 413, {"detail": "Request body is too large."})


class _BodyTooLarge(HTTPException):
    """Raised mid-stream; an HTTPException so FastAPI's body parser re-raises it
    (instead of wrapping it into a 400) and the exception handler returns 413."""
