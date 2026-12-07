"""The app's own signed session tokens (PyJWT, HMAC).

A token carries only the user id (``sub``) and the account's ``ver`` (token version). The
role and attributes are read from the user database on every request, and changing a role,
deactivating an account or resetting a password raises the version, so older tokens stop
working at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from hr_assistant.core.exceptions import AuthenticationError

MIN_SECRET_LENGTH = 32
REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud", "sub")


@dataclass(frozen=True)
class SessionClaims:
    user_id: str
    version: int


class TokenService:
    def __init__(self, secret: str, *, algorithm: str, issuer: str, audience: str, minutes: int) -> None:
        if len(secret) < MIN_SECRET_LENGTH:
            raise ValueError(f"the token secret must be at least {MIN_SECRET_LENGTH} characters")
        self._secret = secret
        self._algorithm = algorithm
        self._issuer = issuer
        self._audience = audience
        self.lifetime = timedelta(minutes=minutes)

    def issue(self, user_id: str, version: int, *, now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        claims = {
            "sub": user_id,
            "ver": version,
            "iat": now,
            "exp": now + self.lifetime,
            "iss": self._issuer,
            "aud": self._audience,
        }
        return jwt.encode(claims, self._secret, algorithm=self._algorithm)

    def verify(self, token: str) -> SessionClaims:
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[self._algorithm],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": list(REQUIRED_CLAIMS)},
            )
            return SessionClaims(str(claims["sub"]), int(claims.get("ver", -1)))
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise AuthenticationError(f"invalid session token: {type(exc).__name__}") from exc
