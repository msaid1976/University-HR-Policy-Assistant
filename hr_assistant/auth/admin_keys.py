"""API keys for automation, one set per administrator.

A key is shown once. Only its SHA-256 is stored (the key is 256 random bits, so a slow hash
adds nothing), compared in constant time. Revoking it, or deactivating its owner, stops it
at once; its permissions are its owner's current role.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

PREFIX = "hrk"


def new_key() -> tuple[str, str, str]:
    """``(key_id, key, key_hash)``. The key is ``hrk.<key_id>.<secret>``."""
    key_id = secrets.token_hex(8)
    key = f"{PREFIX}.{key_id}.{secrets.token_urlsafe(32)}"
    return key_id, key, hash_key(key)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_id_of(key: str) -> str:
    parts = key.split(".")
    return parts[1] if len(parts) == 3 and parts[0] == PREFIX and parts[1] and parts[2] else ""


def matches(key: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_key(key), stored_hash)
