"""Password hashing (scrypt from the standard library) and the password rules.

A stored hash is ``scrypt$n$r$p$salt$key`` (salt and key in hex), so the cost can be raised
later without breaking existing accounts. Hashing is deliberately slow: callers run it in a
worker thread.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

MIN_LENGTH = 12
MAX_LENGTH = 128
_N, _R, _P, _KEY_BYTES, _SALT_BYTES = 2**14, 8, 1, 32, 16
_MAXMEM = 64 * 1024 * 1024


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=_KEY_BYTES)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${_derive(password, salt, _N, _R, _P).hex()}"


# Verified against for unknown accounts, so a wrong email costs the same time as a wrong password.
DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt" or len(password) > MAX_LENGTH:
            return False
        derived = _derive(password, bytes.fromhex(salt), int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, bytes.fromhex(key))


def password_problem(password: str, email: str) -> str:
    """Why a chosen password is not acceptable, or ""."""
    if len(password) < MIN_LENGTH:
        return f"The password must be at least {MIN_LENGTH} characters."
    if len(password) > MAX_LENGTH:
        return f"The password must be at most {MAX_LENGTH} characters."
    if len(set(password)) < 5:
        return "The password repeats too few characters."
    name = email.split("@")[0].casefold()
    if len(name) >= 4 and name in password.casefold():
        return "The password must not contain your email name."
    return ""


def temporary_password() -> str:
    """For new and reset accounts; it must be changed at the first sign-in."""
    return secrets.token_urlsafe(15)
