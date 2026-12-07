"""Sign-in, sign-out and the signed-in account.

* ``POST /api/auth/login``: the sign-in page. Sets the HttpOnly session cookie. With
  ``portal="admin"`` only HR staff are admitted.
* ``POST /api/auth/token``: the same check, returning a bearer token (API clients).
* ``GET /api/auth/me``, ``POST /api/auth/logout``, ``POST /api/auth/password``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import ErrorResponse
from hr_assistant.auth.dependencies import (
    SESSION_COOKIE,
    authenticate,
    check_browser_origin,
    current_principal,
)
from hr_assistant.auth.passwords import MAX_LENGTH
from hr_assistant.auth.rbac import STAFF_ROLES, Principal
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    DependencyUnavailableError,
    HRAssistantError,
)
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])
ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=MAX_LENGTH)
    portal: Literal["app", "admin"] = "app"


class PasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=MAX_LENGTH)
    new_password: str = Field(min_length=1, max_length=MAX_LENGTH)


class Me(BaseModel):
    email: str
    display_name: str
    role: str
    country: str
    department: str
    grade: str
    employment_type: str
    must_change_password: bool


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


def _me(principal: Principal) -> Me:
    profile = principal.profile
    return Me(
        email=principal.email,
        display_name=principal.display_name,
        role=principal.role,
        country=profile.country,
        department=profile.department,
        grade=profile.grade,
        employment_type=profile.employment_type,
        must_change_password=principal.must_change_password,
    )


async def _identity(container: AppContainer) -> Any:
    try:
        return await container.identity()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"sign-in unavailable: {type(exc).__name__}") from exc


async def _sign_in(
    payload: LoginRequest, request: Request, container: AppContainer, request_id: str
) -> tuple[Any, Any]:
    identity = await _identity(container)
    identity.limiter.check(request.client.host if request.client else "unknown")
    try:
        user = await identity.users.authenticate(payload.email, payload.password)
        if payload.portal == "admin" and user.role not in STAFF_ROLES:
            raise AuthorizationError(
                "not staff", public_message="This account has no access to the admin console."
            )
    except (AuthenticationError, AuthorizationError) as exc:
        # The email is not recorded: a mistyped password in that field must not be stored.
        await container.audit_safely(
            "auth_fail",
            actor="unidentified",
            subject="login",
            request_id=request_id,
            outcome=type(exc).__name__,
        )
        raise
    await container.audit_safely(
        "login", actor=user.user_id, subject=payload.portal, request_id=request_id, outcome="signed_in"
    )
    return identity, user


def _set_session(response: Response, container: AppContainer, identity: Any, user: Any) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        identity.tokens.issue(user.user_id, user.token_version),
        max_age=int(identity.tokens.lifetime.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=container.settings.is_production,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"


@router.post("/login", response_model=Me, responses=ERRORS)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
) -> Me:
    check_browser_origin(request)  # another site must not sign the browser into its account
    identity, user = await _sign_in(payload, request, container, request_id)
    _set_session(response, container, identity, user)
    return _me(user.principal("cookie"))


@router.post("/token", response_model=TokenResponse, responses=ERRORS)
async def token(
    payload: LoginRequest,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
) -> TokenResponse:
    identity, user = await _sign_in(payload, request, container, request_id)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        access_token=identity.tokens.issue(user.user_id, user.token_version),
        expires_in=int(identity.tokens.lifetime.total_seconds()),
    )


@router.get("/me", response_model=Me, responses=ERRORS)
async def me(principal: Principal = Depends(current_principal)) -> Me:
    return _me(principal)


@router.post("/logout", status_code=204)
async def logout(request: Request, container: AppContainer = Depends(get_container)) -> Response:
    """Ends the account's sessions (on every device), so a copied token dies too. The
    browser's cookie is dropped even if that fails, and the failure is reported."""
    check_browser_origin(request)
    response: Response = Response(status_code=204)
    try:
        principal = await authenticate(request, container)
        if principal.via in {"cookie", "bearer"}:
            await (await _identity(container)).users.end_sessions(principal.profile.user_id)
    except AuthenticationError:
        pass  # already signed out
    except Exception as exc:  # noqa: BLE001 - the cookie must still go
        logger.error("sign-out could not end the session: %s", type(exc).__name__)
        response = JSONResponse(
            {"detail": "Signed out here, but other copies of this session may still work. Try again."},
            status_code=503,
        )
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    return response


@router.post("/password", response_model=Me, responses=ERRORS)
async def change_password(
    payload: PasswordRequest,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    principal: Principal = Depends(current_principal),
) -> Me:
    if principal.via not in {"cookie", "bearer"}:
        raise AuthorizationError("password change needs a password sign-in")
    identity = await _identity(container)
    identity.limiter.check(request.client.host if request.client else "unknown")
    user = await identity.users.change_password(
        principal.profile.user_id, payload.current_password, payload.new_password
    )
    await container.audit_safely(
        "user_admin",
        actor=user.user_id,
        subject=f"user:{user.user_id}",
        request_id=request_id,
        outcome="password_changed",
    )
    # Every older session has just ended: give this browser a new one.
    if principal.via == "cookie":
        _set_session(response, container, identity, user)
    return _me(user.principal(principal.via))
