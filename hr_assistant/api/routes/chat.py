"""Chat and conversation-thread endpoints over the Stage 5 LangGraph workflow.

* ``POST /api/chat``: one answer as JSON.
* ``POST /api/chat/stream``: server-sent events. ``progress`` events name each graph step;
  one ``final`` event carries the same body as ``/api/chat``. The answer is only sent after
  the groundedness check and the output guard pass.
* ``GET /api/threads``: the caller's recent conversations (Stage 10).
* ``GET`` / ``DELETE /api/threads/{thread_id}``: the caller's own threads only (404 otherwise).
  Deleting a thread also deletes its feedback and cancels its open HR review.
* ``POST /api/threads/{thread_id}/escalate``: pass the last unanswered question to HR (Stage 6).
  A thread waiting for an HR review refuses new turns with 409.

Clients only ever see safe messages and the ``request_id``; errors are logged by type.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Path, Response
from fastapi.responses import StreamingResponse

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import (
    THREAD_ID_PATTERN,
    ChatRequest,
    ChatResponse,
    ErrorResponse,
    ThreadList,
    ThreadResponse,
    ThreadSummary,
)
from hr_assistant.auth.dependencies import current_user
from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import DependencyUnavailableError, HRAssistantError
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])

ThreadId = Path(pattern=THREAD_ID_PATTERN)
ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
}


async def _service(container: AppContainer) -> Any:
    try:
        return await container.chat_service()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"chat unavailable: {type(exc).__name__}") from exc


def _response(result: Any, request_id: str) -> ChatResponse:
    return ChatResponse(
        answer=result.answer,
        source_used=result.source_used,
        trace=result.trace,
        citations=result.citations,
        request_id=request_id,
        thread_id=result.thread_id,
        status=result.status,
        review_id=result.review_id,
        escalation_available=result.escalation_available,
        message_id=result.message_id,
        cached=result.cached,
    )


@router.post("/chat", response_model=ChatResponse, responses=ERRORS)
async def chat(
    payload: ChatRequest,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> ChatResponse:
    service = await _service(container)
    try:
        async with container.chat_limiter:
            with anyio.fail_after(container.settings.chat_timeout_seconds):
                result = await service.chat(
                    payload.question, user=user, request_id=request_id, thread_id=payload.thread_id
                )
    except HRAssistantError:
        raise
    except TimeoutError as exc:
        raise DependencyUnavailableError("chat timed out") from exc
    except Exception as exc:
        raise DependencyUnavailableError(f"chat unavailable: {type(exc).__name__}") from exc
    return _response(result, request_id)


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


@router.post("/chat/stream", responses=ERRORS)
async def chat_stream(
    payload: ChatRequest,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> StreamingResponse:
    service = await _service(container)
    if payload.thread_id is not None:
        # Before any byte is sent, so a missing or foreign thread is a real 404 and one
        # waiting for HR a real 409.
        try:
            with anyio.fail_after(container.settings.chat_timeout_seconds):
                await service.check_thread(payload.thread_id, user=user)
                await service.check_not_waiting(
                    payload.thread_id, user=user, request_id=request_id, question=payload.question
                )
        except HRAssistantError:
            raise
        except TimeoutError as exc:
            raise DependencyUnavailableError("chat timed out") from exc
        except Exception as exc:
            raise DependencyUnavailableError(f"chat unavailable: {type(exc).__name__}") from exc

    async def body() -> AsyncIterator[bytes]:
        # The whole graph stream runs in this one task (LangGraph's stream is task-bound).
        # The deadline is applied per step: a cancel scope must not stay open across a yield.
        # A client that disconnects can leave this generator to be closed later, from another
        # task (asyncio's async-generator finalizer). So the limiter slot is held by a token,
        # which any task can release, and nothing is yielded while the generator is closing.
        events = service.stream(
            payload.question, user=user, request_id=request_id, thread_id=payload.thread_id
        )
        deadline = anyio.current_time() + container.settings.chat_timeout_seconds
        slot = object()
        acquired = False
        try:
            with anyio.fail_after(container.settings.chat_timeout_seconds):
                await container.chat_limiter.acquire_on_behalf_of(slot)
                acquired = True
                event = await anext(events)
            while True:
                if event["event"] == "final":
                    yield _sse("final", _response(event["result"], request_id).model_dump())
                    return
                yield _sse("progress", {"step": event["step"]})
                with anyio.fail_after(max(0.0, deadline - anyio.current_time())):
                    event = await anext(events)
        except GeneratorExit:
            raise  # closing (client gone): never yield here
        except Exception as exc:  # noqa: BLE001 - headers are already sent; report safely in-band
            logger.warning("chat stream failed: %s request_id=%s", type(exc).__name__, request_id)
            message = (
                exc.public_message
                if isinstance(exc, HRAssistantError)
                else DependencyUnavailableError.public_message
            )
            yield _sse("error", {"detail": message, "request_id": request_id})
        finally:
            if acquired:
                container.chat_limiter.release_on_behalf_of(slot)
            await events.aclose()

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/threads", response_model=ThreadList, responses=ERRORS)
async def list_threads(
    container: AppContainer = Depends(get_container),
    user: UserProfile = Depends(current_user),
) -> ThreadList:
    """The caller's own conversations, most recently used first."""
    service = await _service(container)
    try:
        with anyio.fail_after(container.settings.chat_timeout_seconds):
            listing = await service.list_threads(user)
    except HRAssistantError:
        raise
    except TimeoutError as exc:
        raise DependencyUnavailableError("thread list timed out") from exc
    except Exception as exc:
        raise DependencyUnavailableError(f"thread list unavailable: {type(exc).__name__}") from exc
    return ThreadList(
        threads=[ThreadSummary(**item) for item in listing.threads], incomplete=listing.incomplete
    )


@router.get("/threads/{thread_id}", response_model=ThreadResponse, responses=ERRORS)
async def get_thread(
    thread_id: str = ThreadId,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> ThreadResponse:
    service = await _service(container)
    thread = await service.get_thread(thread_id, user=user, repair_request_id=request_id)
    return ThreadResponse(**thread)


@router.delete("/threads/{thread_id}", status_code=204, responses=ERRORS)
async def delete_thread(
    thread_id: str = ThreadId,
    container: AppContainer = Depends(get_container),
    user: UserProfile = Depends(current_user),
) -> Response:
    service = await _service(container)
    await service.delete_thread(thread_id, user=user)
    feedback = await container.feedback_service()
    await feedback.delete_thread(thread_id, user=user)
    return Response(status_code=204)


@router.post("/threads/{thread_id}/escalate", response_model=ChatResponse, responses=ERRORS)
async def escalate_thread(
    thread_id: str = ThreadId,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> ChatResponse:
    """Pass the last question the assistant could not answer to the HR team."""
    service = await _service(container)
    try:
        with anyio.fail_after(container.settings.chat_timeout_seconds):
            result = await service.escalate(thread_id, user=user, request_id=request_id)
    except HRAssistantError:
        raise
    except TimeoutError as exc:
        raise DependencyUnavailableError("escalation timed out") from exc
    except Exception as exc:
        raise DependencyUnavailableError(f"escalation failed: {type(exc).__name__}") from exc
    return _response(result, request_id)
