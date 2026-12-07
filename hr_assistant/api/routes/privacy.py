"""Data-subject endpoints (Stage 9): the caller's own data only.

* ``GET /api/privacy/me/export``: everything the app holds about the caller, as a JSON file.
* ``DELETE /api/privacy/me``: delete it (see ``privacy/data_subject.py`` for what remains).

The user is always the signed-in one, never a value from the request, so one user can never
export or delete another's data. The sign-in account itself is not deleted (an administrator
can deactivate it); the export includes it.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Response

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import ErasureResponse, ErrorResponse
from hr_assistant.auth.dependencies import current_user
from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import DependencyUnavailableError, HRAssistantError
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/api/privacy", tags=["privacy"])
ERRORS: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}, 503: {"model": ErrorResponse}}


async def _service(container: AppContainer) -> Any:
    try:
        return await container.data_subject_service()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"privacy service unavailable: {type(exc).__name__}") from exc


@router.get("/me/export", responses=ERRORS)
async def export_my_data(
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> Response:
    service = await _service(container)
    try:
        with anyio.fail_after(container.settings.chat_timeout_seconds):
            data = await service.export(user, request_id=request_id)
        account = await (await container.identity()).users.get(user.user_id)
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"export failed: {type(exc).__name__}") from exc
    if account is not None:
        data["account"] = account.public()
    return Response(
        content=json.dumps(data, ensure_ascii=False, indent=2, default=str),
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="my-hr-assistant-data.json"',
            "Cache-Control": "no-store",
        },
    )


@router.delete("/me", response_model=ErasureResponse, responses=ERRORS)
async def delete_my_data(
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(current_user),
) -> ErasureResponse:
    service = await _service(container)
    try:
        # Every step can be repeated, so a timeout is safe to retry.
        with anyio.fail_after(container.settings.chat_timeout_seconds * 2):
            report = await service.erase(user, request_id=request_id)
    except HRAssistantError:
        raise
    except Exception as exc:
        logger.error("data deletion failed: %s request_id=%s", type(exc).__name__, request_id)
        raise DependencyUnavailableError(f"deletion failed: {type(exc).__name__}") from exc
    report.remains.append(
        "Your sign-in account (name, work email, password hash). An administrator can deactivate it; "
        "the app cannot yet remove it."
    )
    return ErasureResponse(**report.as_dict(), request_id=request_id)
