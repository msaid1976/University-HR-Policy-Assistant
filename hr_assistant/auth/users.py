"""User accounts in the app database (Postgres, or SQLite in development and tests).

* Accounts are created by an administrator (or the ``create_admin`` script) with a temporary
  password that must be changed at the first sign-in.
* User ids are random hex (no dots: they name LangGraph store namespaces).
* Wrong passwords lock the account for a while; every failure answers the same way, so the
  sign-in page does not reveal which emails exist.
* Role, attribute, activation and password changes raise ``token_version``, which ends the
  account's existing sessions.
* The last active ``hr_admin`` cannot be demoted or deactivated, and nobody can do either to
  their own account. This is checked under a per-process lock (Stage 12: several workers).
"""

from __future__ import annotations

import asyncio
import functools
import re
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import anyio

from hr_assistant.auth import admin_keys
from hr_assistant.auth.passwords import (
    DUMMY_HASH,
    hash_password,
    password_problem,
    temporary_password,
    verify_password,
)
from hr_assistant.auth.rbac import ROLES, Principal, Role, UserProfile
from hr_assistant.core.coordination import RedisCoordinator, guarded
from hr_assistant.core.exceptions import (
    AuthenticationError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
)
from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.memory.sql import Database
from hr_assistant.retrieval.access_filter import ATTRIBUTES, normalise

LOCK_AFTER_FAILURES = 5
LOCK_MINUTES = 15
MAX_USERS_LISTED = 500
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$")
_ATTRIBUTE = re.compile(r"^(\*|[\w .&/-]{1,64})$")
WRONG_LOGIN = "Wrong email or password, or the account is locked."
# The development default account: a plain username with a well-known password. Usernames
# without "@" exist only for it, and cannot be used at all in staging or production.
DEV_ADMIN_LOGIN = "admin"
DEV_ADMIN_PASSWORD = "admin"  # noqa: S105 - deliberately public, development only

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL,
        country TEXT NOT NULL,
        department TEXT NOT NULL,
        grade TEXT NOT NULL,
        employment_type TEXT NOT NULL,
        active INTEGER NOT NULL,
        must_change_password INTEGER NOT NULL,
        token_version INTEGER NOT NULL,
        failed_logins INTEGER NOT NULL,
        locked_until TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_login_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS user_api_keys (
        key_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        key_hash TEXT NOT NULL,
        label TEXT NOT NULL,
        created_at TEXT NOT NULL,
        revoked_at TEXT NOT NULL
    )""",
)


@dataclass(frozen=True)
class UserRecord:
    user_id: str
    email: str
    display_name: str
    password_hash: str
    role: str
    country: str
    department: str
    grade: str
    employment_type: str
    active: int
    must_change_password: int
    token_version: int
    failed_logins: int
    locked_until: str
    created_at: str
    updated_at: str
    last_login_at: str

    def profile(self) -> UserProfile:
        return UserProfile(
            user_id=self.user_id, role=self.role, **{name: getattr(self, name) for name in ATTRIBUTES}
        )

    def principal(self, via: str) -> Principal:
        return Principal(
            profile=self.profile(),
            role=self.role,
            via=via,
            email=self.email,
            display_name=self.display_name,
            # The forced change applies to people signing in with that password.
            must_change_password=bool(self.must_change_password) and via in {"cookie", "bearer"},
        )

    def public(self) -> dict[str, Any]:
        """What may leave the service: never the password hash or lock counters."""
        return {
            "user_id": self.user_id,
            "email": self.email,
            "display_name": self.display_name,
            "role": self.role,
            **{name: getattr(self, name) for name in ATTRIBUTES},
            "active": bool(self.active),
            "must_change_password": bool(self.must_change_password),
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
        }


def clean_email(value: str) -> str:
    email = (value or "").strip().casefold()
    if not _EMAIL.fullmatch(email):
        raise InvalidRequestError("invalid email", public_message="Enter a valid email address.")
    return email


def _clean_name(value: str) -> str:
    name = " ".join((value or "").split())
    if not 1 <= len(name) <= 100:
        raise InvalidRequestError("invalid name", public_message="Enter a name of up to 100 characters.")
    return name


def _clean_role(value: str) -> str:
    if value not in ROLES:
        raise InvalidRequestError("invalid role", public_message="Choose a valid role.")
    return str(value)


def _clean_attribute(name: str, value: str) -> str:
    cleaned = normalise(name, value)
    if not _ATTRIBUTE.fullmatch(cleaned):
        raise InvalidRequestError(
            "invalid attribute", public_message=f"The {name.replace('_', ' ')} is not valid."
        )
    return cleaned


class UserService:
    def __init__(
        self,
        db: Database,
        *,
        clock: Callable[[], datetime] = utc_now,
        dev_logins: bool = False,
        coordinator: RedisCoordinator | None = None,
    ) -> None:
        self._coordinator = coordinator  # Stage 12: set when several instances run
        self._dev_logins = dev_logins  # development and test only
        self._db = db
        self._clock = clock
        self._admin_lock = asyncio.Lock()
        self._attempt_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._session_failures: dict[str, int] = {}  # wrong "current password" from a session

    async def setup(self) -> None:
        await self._db.setup(SCHEMA)

    async def _hash(self, password: str) -> str:
        return await anyio.to_thread.run_sync(hash_password, password)

    async def _verify(self, password: str, stored: str) -> bool:
        return await anyio.to_thread.run_sync(functools.partial(verify_password, password, stored))

    # ---- read ----------------------------------------------------------------------
    async def get(self, user_id: str) -> UserRecord | None:
        row = await self._db.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return UserRecord(**row) if row else None

    async def by_email(self, email: str) -> UserRecord | None:
        row = await self._db.fetchone("SELECT * FROM users WHERE email = ?", (email.strip().casefold(),))
        return UserRecord(**row) if row else None

    async def require(self, user_id: str) -> UserRecord:
        user = await self.get(user_id)
        if user is None:
            raise NotFoundError("user not found")
        return user

    async def list_users(self) -> list[UserRecord]:
        rows = await self._db.fetchall("SELECT * FROM users ORDER BY email LIMIT ?", (MAX_USERS_LISTED,))
        return [UserRecord(**row) for row in rows]

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT count(*) AS n FROM users")
        return int(row["n"]) if row else 0

    # ---- create and change -----------------------------------------------------------
    async def create(
        self,
        *,
        email: str,
        display_name: str,
        role: str = Role.EMPLOYEE,
        password: str | None = None,
        must_change_password: bool = True,
        **attributes: str,
    ) -> tuple[UserRecord, str]:
        """Returns the account and its password (generated when none is given)."""
        email = clean_email(email)
        name, role = _clean_name(display_name), _clean_role(role)
        values = {key: _clean_attribute(key, attributes.get(key) or "*") for key in ATTRIBUTES}
        if password is None:
            password = temporary_password()
        elif problem := password_problem(password, email):
            raise InvalidRequestError("weak password", public_message=problem)
        if await self.by_email(email) is not None:
            raise ConflictError("email exists", public_message="An account with this email already exists.")
        now = iso(self._clock())
        user_id = uuid4().hex
        await self._db.execute(
            "INSERT INTO users (user_id, email, display_name, password_hash, role, country, department, "
            "grade, employment_type, active, must_change_password, token_version, failed_logins, "
            "locked_until, created_at, updated_at, last_login_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (email) DO NOTHING",
            (
                user_id,
                email,
                name,
                await self._hash(password),
                role,
                *(values[key] for key in ATTRIBUTES),
                1,
                int(must_change_password),
                1,
                0,
                "",
                now,
                now,
                "",
            ),
        )
        created = await self.get(user_id)
        if created is None:  # another request created the same email first
            raise ConflictError("email exists", public_message="An account with this email already exists.")
        return created, password

    async def update(self, user_id: str, *, actor_id: str, **changes: Any) -> UserRecord:
        """Change name, role, attributes or activation (only the fields given)."""
        async with guarded(self._admin_lock, self._coordinator, "admins"):
            user = await self.require(user_id)
            values: dict[str, Any] = {}
            if changes.get("display_name") is not None:
                values["display_name"] = _clean_name(changes["display_name"])
            if changes.get("role") is not None:
                values["role"] = _clean_role(changes["role"])
            for name in ATTRIBUTES:
                if changes.get(name) is not None:
                    values[name] = _clean_attribute(name, changes[name])
            if changes.get("active") is not None:
                values["active"] = int(bool(changes["active"]))
            values = {key: value for key, value in values.items() if value != getattr(user, key)}
            if not values:
                return user
            loses_admin = (
                user.role == Role.HR_ADMIN
                and self.usable(user)
                and (values.get("role", user.role) != Role.HR_ADMIN or values.get("active", 1) == 0)
            )
            if loses_admin:
                if user_id == actor_id:
                    raise ConflictError(
                        "self demotion",
                        public_message="You cannot remove your own administrator access.",
                    )
                rows = await self._db.fetchall(
                    "SELECT * FROM users WHERE role = ? AND active = 1 AND user_id <> ?",
                    (Role.HR_ADMIN.value, user_id),
                )
                # Only administrators who can actually sign in count.
                if not any(self.usable(UserRecord(**row)) for row in rows):
                    raise ConflictError("last admin", public_message="This is the last active administrator.")
            ends_sessions = bool(set(values) - {"display_name"})
            if values.get("active") == 1:
                values.update(failed_logins=0, locked_until="")
            await self._write(user_id, values, end_sessions=ends_sessions)
        return await self.require(user_id)

    async def reset_password(self, user_id: str) -> tuple[UserRecord, str]:
        """A new temporary password. Every session and API key of the account stops working."""
        await self.require(user_id)
        password = temporary_password()
        await self._write(
            user_id,
            {
                "password_hash": await self._hash(password),
                "must_change_password": 1,
                "failed_logins": 0,
                "locked_until": "",
            },
            end_sessions=True,
        )
        await self._db.execute(
            "UPDATE user_api_keys SET revoked_at = ? WHERE user_id = ? AND revoked_at = ?",
            (iso(self._clock()), user_id, ""),
        )
        return await self.require(user_id), password

    async def change_password(self, user_id: str, current: str, new: str) -> UserRecord:
        async with self._attempts(user_id):
            user = await self.require(user_id)
            if self._locked(user):  # perhaps by someone else's guesses: this session stays
                raise InvalidRequestError(
                    "account locked",
                    public_message=f"Too many wrong passwords. Try again in {LOCK_MINUTES} minutes.",
                )
            if not await self._verify(current, user.password_hash):
                mistakes = self._session_failures.get(user_id, 0) + 1
                self._session_failures[user_id] = mistakes
                if mistakes >= LOCK_AFTER_FAILURES:  # guessing from a signed-in session
                    self._session_failures.pop(user_id)
                    await self._lock_account(user_id, end_sessions=True)
                else:
                    await self._failed(user_id)
                raise InvalidRequestError("wrong password", public_message="The current password is wrong.")
            self._session_failures.pop(user_id, None)
            await self._write(user_id, {"failed_logins": 0})
        if problem := password_problem(new, user.email):
            raise InvalidRequestError("weak password", public_message=problem)
        if new == current:
            raise InvalidRequestError("same password", public_message="Choose a different password.")
        # Only if nothing changed meanwhile: a reset or deactivation by an administrator wins.
        row = await self._db.fetchone(
            "UPDATE users SET password_hash = ?, must_change_password = 0, "
            "token_version = token_version + 1, updated_at = ? "
            "WHERE user_id = ? AND password_hash = ? AND token_version = ? AND active = 1 "
            "RETURNING user_id",
            (await self._hash(new), iso(self._clock()), user_id, user.password_hash, user.token_version),
        )
        if row is None:
            raise ConflictError(
                "account changed", public_message="Your account was changed meanwhile. Sign in again."
            )
        return await self.require(user_id)

    async def end_sessions(self, user_id: str) -> None:
        """Sign-out: every session token of the account stops working."""
        await self._write(user_id, {}, end_sessions=True)

    async def _write(self, user_id: str, values: dict[str, Any], *, end_sessions: bool = False) -> None:
        # Column names come from this module only, never from a request.
        assignments = [f"{name} = ?" for name in (*values, "updated_at")]
        if end_sessions:  # incremented in the database, so concurrent changes cannot undo it
            assignments.append("token_version = token_version + 1")
        await self._db.execute(
            f"UPDATE users SET {', '.join(assignments)} WHERE user_id = ?",  # noqa: S608  # nosec B608
            (*values.values(), iso(self._clock()), user_id),
        )

    async def ensure_dev_admin(self) -> UserRecord:
        """Create or restore the ``admin`` / ``admin`` administrator (development and test)."""
        if not self._dev_logins:
            raise ConflictError(
                "dev admin refused",
                public_message="The default admin account exists only in development and test.",
            )
        digest = await self._hash(DEV_ADMIN_PASSWORD)
        now = iso(self._clock())
        existing = await self.by_email(DEV_ADMIN_LOGIN)
        if existing is None:
            await self._db.execute(
                "INSERT INTO users (user_id, email, display_name, password_hash, role, country, "
                "department, grade, employment_type, active, must_change_password, token_version, "
                "failed_logins, locked_until, created_at, updated_at, last_login_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uuid4().hex, DEV_ADMIN_LOGIN, "Administrator", digest, Role.HR_ADMIN.value)
                + ("*", "*", "*", "*", 1, 0, 1, 0, "", now, now, ""),
            )
        else:
            await self._write(
                existing.user_id,
                {
                    "password_hash": digest,
                    "role": Role.HR_ADMIN.value,
                    "active": 1,
                    "must_change_password": 0,
                    "token_version": existing.token_version + 1,
                    "failed_logins": 0,
                    "locked_until": "",
                },
            )
        user = await self.by_email(DEV_ADMIN_LOGIN)
        assert user is not None
        return user

    def usable(self, user: UserRecord) -> bool:
        """Active, and not a development username outside development and test."""
        return bool(user.active) and (self._dev_logins or "@" in user.email)

    # ---- sign-in ----------------------------------------------------------------------
    async def authenticate(self, email: str, password: str) -> UserRecord:
        user = await self.by_email(email)
        if user is None or not self.usable(user):
            await self._verify(password, DUMMY_HASH)  # the same time as a wrong password
            raise AuthenticationError("unknown or inactive account", public_message=WRONG_LOGIN)
        # One password check per account at a time, so parallel guesses cannot all run before
        # the failures are counted (per process; Stage 12: several workers).
        async with self._attempts(user.user_id):
            user = await self.require(user.user_id)
            if self._locked(user):
                await self._verify(password, DUMMY_HASH)
                raise AuthenticationError("account locked", public_message=WRONG_LOGIN)
            if not await self._verify(password, user.password_hash):
                await self._failed(user.user_id)
                raise AuthenticationError("wrong password", public_message=WRONG_LOGIN)
            await self._write(user.user_id, {"failed_logins": 0, "last_login_at": iso(self._clock())})
        return await self.require(user.user_id)

    def _attempts(self, user_id: str) -> Any:
        lock = self._attempt_locks.get(user_id)
        if lock is None:
            lock = self._attempt_locks[user_id] = asyncio.Lock()
        return guarded(lock, self._coordinator, f"password:{user_id}")

    def _locked(self, user: UserRecord) -> bool:
        return bool(user.locked_until) and user.locked_until > iso(self._clock())

    async def _failed(self, user_id: str) -> None:
        row = await self._db.fetchone(
            "UPDATE users SET failed_logins = failed_logins + 1 WHERE user_id = ? RETURNING failed_logins",
            (user_id,),
        )
        if row and int(row["failed_logins"]) >= LOCK_AFTER_FAILURES:
            await self._lock_account(user_id)

    async def _lock_account(self, user_id: str, *, end_sessions: bool = False) -> None:
        until = iso(self._clock() + timedelta(minutes=LOCK_MINUTES))
        await self._write(user_id, {"failed_logins": 0, "locked_until": until}, end_sessions=end_sessions)

    async def session_user(self, user_id: str, version: int) -> UserRecord:
        """The account behind a session token, only while that token is still current."""
        user = await self.get(user_id)
        if user is None or not self.usable(user) or user.token_version != version:
            raise AuthenticationError("session no longer valid")
        return user

    # ---- API keys ----------------------------------------------------------------------
    async def create_api_key(self, user_id: str, label: str = "") -> tuple[str, str]:
        """``(key_id, key)``; the key is not stored and cannot be shown again."""
        user = await self.require(user_id)
        if user.role != Role.HR_ADMIN or not user.active:
            raise ConflictError("not an admin", public_message="Only an active administrator can have keys.")
        key_id, key, digest = admin_keys.new_key()
        await self._db.execute(
            "INSERT INTO user_api_keys (key_id, user_id, key_hash, label, created_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (key_id, user_id, digest, label[:100], iso(self._clock()), ""),
        )
        return key_id, key

    async def api_keys(self, user_id: str) -> list[dict[str, Any]]:
        """The account's keys, without their hashes."""
        await self.require(user_id)
        return await self._db.fetchall(
            "SELECT key_id, label, created_at, revoked_at FROM user_api_keys WHERE user_id = ? "
            "ORDER BY created_at, key_id",
            (user_id,),
        )

    async def revoke_api_key(self, key_id: str) -> None:
        row = await self._db.fetchone(
            "UPDATE user_api_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at = ? RETURNING key_id",
            (iso(self._clock()), key_id, ""),
        )
        if row is None:
            raise NotFoundError("key not found or already revoked")

    async def api_key_user(self, key: str) -> UserRecord:
        row = await self._db.fetchone(
            "SELECT user_id, key_hash, revoked_at FROM user_api_keys WHERE key_id = ?",
            (admin_keys.key_id_of(key),),
        )
        if row is None or row["revoked_at"] or not admin_keys.matches(key, row["key_hash"]):
            raise AuthenticationError("unknown or revoked API key")
        user = await self.get(row["user_id"])
        if user is None or not self.usable(user):
            raise AuthenticationError("API key of an inactive account")
        return user
