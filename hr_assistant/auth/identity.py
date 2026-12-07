"""Builds the sign-in services the container holds: users, session tokens and company sign-in."""

from __future__ import annotations

import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from hr_assistant.auth.jwt import TokenService
from hr_assistant.auth.oidc import OidcVerifier
from hr_assistant.auth.users import UserService
from hr_assistant.core.exceptions import ConfigurationError, TooManyRequestsError
from hr_assistant.core.settings import Settings
from hr_assistant.memory.sql import Database
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

MAX_TRACKED_CLIENTS = 10_000


class LoginLimiter:
    """Sign-in attempts per client address in the last minute (per process)."""

    def __init__(self, per_minute: int) -> None:
        self._limit = per_minute
        self._seen: dict[str, deque[float]] = {}

    def check(self, client: str) -> None:
        now = time.monotonic()
        if client not in self._seen:
            while len(self._seen) >= MAX_TRACKED_CLIENTS:
                del self._seen[next(iter(self._seen))]  # the longest-tracked address goes
        times = self._seen.setdefault(client, deque())
        while times and now - times[0] >= 60:
            times.popleft()
        if len(times) >= self._limit:
            raise TooManyRequestsError("login attempts")
        times.append(now)


@dataclass
class Identity:
    users: UserService
    tokens: TokenService
    limiter: LoginLimiter
    oidc: OidcVerifier | None = field(default=None)


async def build_identity(settings: Settings, database: Database, *, coordinator: Any = None) -> Identity:
    secret = settings.secret("jwt_secret")
    if not secret:
        if settings.is_production:
            raise ConfigurationError("JWT_SECRET is not set")
        logger.warning("JWT_SECRET is not set: using a random one; sessions end when the app restarts")
        secret = secrets.token_urlsafe(48)
    users = UserService(database, dev_logins=settings.dev_admin_enabled, coordinator=coordinator)
    await users.setup()
    if settings.dev_admin_enabled:
        logger.warning('the development default account "admin" / "admin" may be used on this machine')
    oidc = None
    if settings.oidc_issuer:
        oidc = OidcVerifier(
            issuer=settings.oidc_issuer,
            audience=settings.oidc_audience,
            jwks_url=settings.oidc_jwks_url,
            email_claim=settings.oidc_email_claim,
            verified_claim=settings.oidc_verified_claim,
        )
    tokens = TokenService(
        secret,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        minutes=settings.auth_session_minutes,
    )
    return Identity(users, tokens, LoginLimiter(settings.auth_login_attempts_per_minute), oidc)
