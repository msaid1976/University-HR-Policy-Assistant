"""Company sign-in tokens (OpenID Connect): Azure AD, Google or any standard provider.

The provider proves **who** the caller is. What they may do comes from the user database:
the token's email must match an active account that an administrator created, and the
account's role and attributes are used. Nothing in the token grants a role.

Only bearer ID/access tokens are verified here. The browser redirect to a provider is added
when one is chosen.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import anyio
import jwt

from hr_assistant.core.exceptions import AuthenticationError

ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384"]  # never HMAC or "none"


REFRESH_PAUSE_SECONDS = 30.0


def throttled_lookup(
    cached: Callable[[], list[Any]],
    refresh: Callable[[], list[Any]],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[str], Any]:
    """Find a token's key in the keys already downloaded; only for an unknown key id are they
    downloaded again, one download at a time and at most once per pause. Anyone can send an
    unknown id, and that must never stop known keys from working."""
    refreshed_at = [float("-inf")]
    one_download = threading.Lock()

    def key_for(token: str) -> Any:
        kid = jwt.get_unverified_header(token).get("kid")

        def find(keys: list[Any]) -> Any:
            return next((item.key for item in keys if item.key_id == kid), None)

        key = find(cached())
        if key is None:
            with one_download:
                if clock() - refreshed_at[0] >= REFRESH_PAUSE_SECONDS:
                    refreshed_at[0] = clock()
                    refresh()
            key = find(cached())  # the download may have been another request's
        if key is None:
            raise jwt.PyJWKClientError("unknown key id")
        return key

    return key_for


class OidcVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        email_claim: str = "email",
        verified_claim: str = "email_verified",
        key_for: Callable[[str], Any] | None = None,
    ) -> None:
        self.issuer = issuer
        self._audience = audience
        self._email_claim = email_claim
        self._verified_claim = verified_claim
        if key_for is None:
            client = jwt.PyJWKClient(jwks_url, cache_keys=True, timeout=10)
            key_for = throttled_lookup(client.get_signing_keys, lambda: client.get_signing_keys(refresh=True))

        self._key_for = key_for

    def claims_issuer(self, token: str) -> bool:
        """Whether the token claims to come from this provider (checked properly by ``email``)."""
        try:
            return jwt.decode(token, options={"verify_signature": False}).get("iss") == self.issuer
        except jwt.PyJWTError:
            return False

    async def email(self, token: str) -> str:
        """The verified email of the token's subject."""
        try:
            key = await anyio.to_thread.run_sync(self._key_for, token)  # may fetch the JWKS
            claims = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                issuer=self.issuer,
                audience=self._audience,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except Exception as exc:  # noqa: BLE001 - any failure is "not authenticated"
            raise AuthenticationError(f"company token rejected: {type(exc).__name__}") from exc
        email = str(claims.get(self._email_claim) or "").strip().casefold()
        # An address the provider has not verified could be anyone's (accounts are matched on it).
        if "@" not in email or claims.get(self._verified_claim) is not True:
            raise AuthenticationError("company token has no verified email")
        return email
