"""``POST /api/feedback``: 👍/👎 and "report wrong answer" on the caller's own answers."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import ErrorResponse, FeedbackRequest, FeedbackResponse
from hr_assistant.auth.dependencies import current_user
from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import DependencyUnavailableError, HRAssistantError

router = APIRouter(prefix="/api", tags=["feedback"])
ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.post("/feedback", status_code=201, response_model=FeedbackResponse, responses=ERRORS)
async def submit_feedback(
    payload: FeedbackRequest,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> FeedbackResponse:
    try:
        service = await container.feedback_service()
        record = await service.submit(
            user=user,
            thread_id=payload.thread_id,
            message_id=payload.message_id,
            rating=payload.rating,
            reported=payload.report,
            comment=payload.comment,
            request_id=request_id,
        )
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"feedback unavailable: {type(exc).__name__}") from exc
    return FeedbackResponse(id=record.id, eval_candidate=record.is_candidate, request_id=request_id)
