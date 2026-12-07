"""User administration (``hr_admin`` only): accounts, roles, attributes and passwords.

New and reset passwords are generated, returned **once** to the administrator to hand over,
and must be changed at the next sign-in.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Response
from pydantic import BaseModel, ConfigDict, Field

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import ErrorResponse
from hr_assistant.auth.dependencies import require_role
from hr_assistant.auth.rbac import Principal, Role
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import DependencyUnavailableError, HRAssistantError, NotFoundError

admin_only = require_role(Role.HR_ADMIN)
router = APIRouter(prefix="/api/admin/users", tags=["users"])
ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}
UserId = Path(pattern=r"^[0-9a-f]{32}$")
RoleName = Literal["employee", "hr_reviewer", "hr_admin"]


class UserOut(BaseModel):
    user_id: str
    email: str
    display_name: str
    role: str
    country: str
    department: str
    grade: str
    employment_type: str
    active: bool
    must_change_password: bool
    created_at: str
    last_login_at: str


class NewUser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=100)
    role: RoleName = "employee"
    country: str = Field(default="*", max_length=64)
    department: str = Field(default="*", max_length=64)
    grade: str = Field(default="*", max_length=64)
    employment_type: str = Field(default="*", max_length=64)


class UserChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=100)
    role: RoleName | None = None
    country: str | None = Field(default=None, max_length=64)
    department: str | None = Field(default=None, max_length=64)
    grade: str | None = Field(default=None, max_length=64)
    employment_type: str | None = Field(default=None, max_length=64)
    active: bool | None = None


class ApiKeyOut(BaseModel):
    key_id: str
    label: str
    created_at: str
    revoked_at: str


class IssuedPassword(BaseModel):
    user: UserOut
    temporary_password: str


async def _users(container: AppContainer) -> Any:
    try:
        return (await container.identity()).users
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"user accounts unavailable: {type(exc).__name__}") from exc


async def _record(
    container: AppContainer, actor: Principal, user_id: str, request_id: str, outcome: str, detail: str = ""
) -> None:
    await container.audit_safely(
        "user_admin",
        actor=actor.profile.user_id,
        subject=f"user:{user_id}",
        request_id=request_id,
        outcome=outcome,
        detail=detail,
    )


@router.get("", response_model=list[UserOut], responses=ERRORS)
async def list_users(
    container: AppContainer = Depends(get_container), _: Principal = Depends(admin_only)
) -> list[UserOut]:
    return [UserOut(**user.public()) for user in await (await _users(container)).list_users()]


@router.post("", status_code=201, response_model=IssuedPassword, responses=ERRORS)
async def create_user(
    payload: NewUser,
    response: Response,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    actor: Principal = Depends(admin_only),
) -> IssuedPassword:
    user, password = await (await _users(container)).create(**payload.model_dump())
    await _record(container, actor, user.user_id, request_id, "created", f"role={user.role}")
    response.headers["Cache-Control"] = "no-store"
    return IssuedPassword(user=UserOut(**user.public()), temporary_password=password)


@router.patch("/{user_id}", response_model=UserOut, responses=ERRORS)
async def update_user(
    payload: UserChanges,
    user_id: str = UserId,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    actor: Principal = Depends(admin_only),
) -> UserOut:
    changes = payload.model_dump(exclude_none=True)
    user = await (await _users(container)).update(user_id, actor_id=actor.profile.user_id, **changes)
    detail = f"fields={','.join(sorted(changes))} role={user.role} active={bool(user.active)}"
    await _record(container, actor, user_id, request_id, "updated", detail)
    return UserOut(**user.public())


@router.post("/{user_id}/reset-password", response_model=IssuedPassword, responses=ERRORS)
async def reset_password(
    response: Response,
    user_id: str = UserId,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    actor: Principal = Depends(admin_only),
) -> IssuedPassword:
    user, password = await (await _users(container)).reset_password(user_id)
    await _record(container, actor, user_id, request_id, "password_reset")
    response.headers["Cache-Control"] = "no-store"
    return IssuedPassword(user=UserOut(**user.public()), temporary_password=password)


@router.get("/{user_id}/api-keys", response_model=list[ApiKeyOut], responses=ERRORS)
async def list_api_keys(
    user_id: str = UserId,
    container: AppContainer = Depends(get_container),
    _: Principal = Depends(admin_only),
) -> list[ApiKeyOut]:
    """Keys are created with ``create_admin --api-key``; they are never shown again."""
    return [ApiKeyOut(**row) for row in await (await _users(container)).api_keys(user_id)]


@router.delete("/{user_id}/api-keys/{key_id}", status_code=204, responses=ERRORS)
async def revoke_api_key(
    user_id: str = UserId,
    key_id: str = Path(pattern=r"^[0-9a-f]{16}$"),
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    actor: Principal = Depends(admin_only),
) -> None:
    users = await _users(container)
    if key_id not in {row["key_id"] for row in await users.api_keys(user_id)}:
        raise NotFoundError("key not found for this user")
    await users.revoke_api_key(key_id)
    await _record(container, actor, user_id, request_id, "api_key_revoked", f"key={key_id}")
