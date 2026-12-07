"""Chat rate limit (Redis) and no-LLM pre-screen, before any model is called."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hr_assistant.api.middleware import _send_json
from hr_assistant.guardrails import REFUSAL_MESSAGE, self_harm_message
from hr_assistant.guardrails.input_policy import deterministic_input_check
from hr_assistant.observability import metrics
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

# The Lua script makes INCR + first-hit EXPIRE one atomic step.
_RATE_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""


# ChatRequest.question allows at most 3,000 characters; the pre-screen never scans more.
MAX_SCREEN_CHARS = 3_000


class RateLimitUnavailable(Exception):
    """Redis could not be reached, so the limit can't be enforced."""


CHAT_PATHS = frozenset({"/api/chat", "/api/chat/stream"})


class ContentFilterMiddleware:
    """Rate-limit and pre-screen the chat endpoints. The model guards run later, in the graph."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Any,
        redis_getter: Any,
        audit: Any = None,
        blocked: Any = None,
        user_of: Any = None,
        signed_in: Any = None,
    ) -> None:
        self.signed_in = signed_in  # ``await (request) -> user id or ""``
        self.app, self.settings, self.redis_getter = app, settings, redis_getter
        self.user_of = user_of  # ``(request) -> verified user id or ""``
        self.audit = audit  # Stage 9: ``await audit(event, **fields)``; never raises
        self.blocked = blocked  # ``await blocked(**fields)``: kept for admin review; never raises

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") not in CHAT_PATHS or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        request_id = self._request_id(scope)
        try:
            allowed = await self._allow(scope)
        except RateLimitUnavailable:
            await _send_json(
                send,
                503,
                {"detail": "The service is temporarily unavailable.", "request_id": request_id},
            )
            return
        if not allowed:
            await _send_json(
                send, 429, {"detail": "Too many requests. Please try again later.", "request_id": request_id}
            )
            return

        body = await _read_body(receive)
        try:
            question = str(json.loads(body or b"{}").get("question", ""))
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            question = ""  # the route's own validation rejects a malformed body
        if len(question) > MAX_SCREEN_CHARS:
            # Longer than the API accepts: the route answers 422 without calling any model.
            await self.app(scope, _replay(body, receive), send)
            return
        result = deterministic_input_check(question)
        user = ""
        if result.blocked and self.signed_in is not None:
            user = await self.signed_in(Request(scope))
            if not user:
                # Not signed in: the route answers 401 before anything reaches a model, and
                # nothing is written for an unknown caller here.
                await self.app(scope, _replay(body, receive), send)
                return
        if result.blocked:
            # The category is logged server-side only; the client sees a safe answer.
            logger.warning("chat pre-screen blocked category=%s request_id=%s", result.category, request_id)
            metrics.count(
                "hr_guard_verdicts",
                stage="pre_screen",
                verdict="block",
                category=result.category or "none",
                unavailable=False,
            )
            if self.blocked is not None:
                # The log masks identifiers and keeps attack categories only (never self-harm).
                await self.blocked(
                    user_id=user,
                    request_id=request_id,
                    stage="pre_screen",
                    category=result.category,
                    question=question,
                )
            if self.audit is not None:
                # No question hash: the text was not masked.
                await self.audit(
                    "refuse",
                    actor=user or "unidentified",
                    subject="pre-screen",
                    request_id=request_id,
                    outcome=result.category or "blocked",
                )
            answer = (
                self_harm_message(self.settings.support_contact)
                if result.category == "self_harm"
                else REFUSAL_MESSAGE
            )
            result_body = {
                "answer": answer,
                "source_used": "guardrails",
                "trace": ["Input guard"],
                "citations": [],
                "request_id": request_id,
                "thread_id": None,
            }
            if scope.get("path") == "/api/chat/stream":
                await _send_sse_final(send, result_body)
            else:
                await _send_json(send, 200, result_body)
            return
        await self.app(scope, _replay(body, receive), send)

    async def _allow(self, scope: Scope) -> bool:
        if not self.settings.secret("redis_url"):
            return True
        key = "guard-rate:" + hashlib.sha256(self._client_key(scope).encode()).hexdigest()
        try:
            client = self.redis_getter()
            count = await client.eval(_RATE_SCRIPT, 1, key, self.settings.guard_rate_limit_window_seconds)
        except Exception as exc:
            logger.warning("chat rate limit unavailable: %s", type(exc).__name__)
            raise RateLimitUnavailable from exc
        return int(count) <= self.settings.guard_rate_limit_requests

    def _client_key(self, scope: Scope) -> str:
        # The verified user of the session token, else the client address (a forged or
        # missing token shares the address's limit). Stage 12 trusts X-Forwarded-For only
        # from the configured load balancer.
        if self.user_of is not None:
            user = self.user_of(Request(scope))
            if user:
                return f"user:{user}"
        client = scope.get("client") or ("unknown", 0)
        return f"ip:{client[0]}"

    @staticmethod
    def _request_id(scope: Scope) -> str:
        return str(scope.get("state", {}).get("request_id", "-"))


async def _send_sse_final(send: Send, body: dict) -> None:
    """The streaming endpoint's response shape: one ``final`` server-sent event."""
    payload = f"event: final\ndata: {json.dumps(body)}\n\n".encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/event-stream; charset=utf-8"),
                (b"cache-control", b"no-cache"),
                (b"content-length", str(len(payload)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def _read_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay(body: bytes, upstream: Receive) -> Receive:
    """Replay the already-read body once, then hand over to the real channel.

    Later calls must wait for the client's real disconnect: answering them with an
    immediate ``http.disconnect`` makes a ``StreamingResponse`` cancel itself.
    """
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return await upstream()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive
