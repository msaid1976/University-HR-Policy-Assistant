"""FastAPI identity dependencies. Every protected route gets its caller from here.

Credentials, in this order:

1. ``X-Admin-Key``: an administrator's API key (automation);
2. ``Authorization: Bearer``: a session token from ``/api/auth/token``, or a company (OIDC)
   token when OIDC is configured;
3. the ``hr_session`` cookie set by the sign-in page (HttpOnly, SameSite=Strict). Because a
   browser sends cookies by itself, a changing request using it must also carry the
   ``X-Requested-With`` header, which another site cannot add, and any ``Origin`` must be ours.

The role and attributes always come from the user database.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from fastapi import Depends, Request

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.auth.rbac import Principal, UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    DependencyUnavailableError,
    HRAssistantError,
)

SESSION_COOKIE = "hr_session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "hr-assistant"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PASSWORD_CHANGE_REQUIRED = "Change your temporary password first."


def check_browser_origin(request: Request) -> None:
    """Refuse a cross-site request that relies on the browser's cookie."""
    if request.headers.get(CSRF_HEADER, "") != CSRF_VALUE:
        raise AuthorizationError("missing request header", public_message="This request was refused.")
    origin = request.headers.get("origin")
    if origin:
        allowed = request.app.state.settings.cors_origins
        if urlparse(origin).netloc != request.headers.get("host", "") and origin not in allowed:
            raise AuthorizationError("foreign origin", public_message="This request was refused.")


def bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.casefold() == "bearer" else ""


async def authenticate(request: Request, container: AppContainer) -> Principal:
    """The caller's verified identity, or ``AuthenticationError``."""
    api_key = request.headers.get("x-admin-key", "").strip()
    bearer = bearer_token(request)
    cookie = request.cookies.get(SESSION_COOKIE, "")
    if not (api_key or bearer or cookie):
        raise AuthenticationError("no credentials")
    try:
        identity = await container.identity()
        if api_key:
            return (await identity.users.api_key_user(api_key)).principal("api_key")
        if bearer and identity.oidc is not None and identity.oidc.claims_issuer(bearer):
            user = await identity.users.by_email(await identity.oidc.email(bearer))
            if user is None or not identity.users.usable(user):
                raise AuthenticationError("no active account for this company identity")
            return user.principal("oidc")
        claims = identity.tokens.verify(bearer or cookie)
        user = await identity.users.session_user(claims.user_id, claims.version)
        return user.principal("bearer" if bearer else "cookie")
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"sign-in unavailable: {type(exc).__name__}") from exc


async def current_principal(
    request: Request,
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
) -> Principal:
    try:
        principal = await authenticate(request, container)
        if principal.via == "cookie" and request.method not in SAFE_METHODS:
            check_browser_origin(request)
    except (AuthenticationError, AuthorizationError) as exc:
        await container.audit_safely(
            "auth_fail",
            actor="unidentified",
            subject=request.url.path,
            request_id=request_id,
            outcome=type(exc).__name__,
        )
        raise
    return principal


async def active_principal(principal: Principal = Depends(current_principal)) -> Principal:
    """Signed in and not still on a temporary password."""
    if principal.must_change_password:
        raise AuthorizationError("temporary password", public_message=PASSWORD_CHANGE_REQUIRED)
    return principal


async def current_user(principal: Principal = Depends(active_principal)) -> UserProfile:
    """The authenticated user, never a caller-supplied identity."""
    return principal.profile


def require_role(*roles: str) -> Callable[..., Awaitable[Principal]]:
    """A dependency that admits only the given roles (403 for anyone else)."""

    async def dependency(
        request: Request,
        principal: Principal = Depends(active_principal),
        container: AppContainer = Depends(get_container),
        request_id: str = Depends(get_request_id),
    ) -> Principal:
        if principal.role not in roles:
            await container.audit_safely(
                "auth_fail",
                actor=principal.profile.user_id,
                subject=request.url.path,
                request_id=request_id,
                outcome="wrong_role",
            )
            raise AuthorizationError("role not allowed")
        return principal

    return dependency
