"""Create or restore accounts from the command line: the first administrator, and API keys.

    python -m hr_assistant.scripts.create_admin --email you@company.com --name "Your Name"
    python -m hr_assistant.scripts.create_admin --email you@company.com --reset-password
    python -m hr_assistant.scripts.create_admin --email you@company.com --api-key "ci job"
    python -m hr_assistant.scripts.create_admin --revoke-key <key_id>
    python -m hr_assistant.scripts.create_admin --seed-test-users     # development and test only
    python -m hr_assistant.scripts.create_admin --dev-admin           # "admin" / "admin", ditto

In the Docker stack: ``docker compose exec app python -m hr_assistant.scripts.create_admin ...``.

An existing account keeps its role unless ``--role`` is given (which also activates it). A password
reset revokes the account's API keys. A new password or
API key is printed once, or written to ``--secret-file``; temporary passwords must be changed
at the first sign-in.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

from hr_assistant.auth.rbac import ROLES, Role
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import HRAssistantError
from hr_assistant.core.runtime import loop_factory
from hr_assistant.core.settings import Settings, get_settings
from hr_assistant.observability.logger import configure_logging

ACTOR = "script:create_admin"
TEST_USERS = (
    ("employee@example.com", "Test Employee", Role.EMPLOYEE, "MY"),
    ("reviewer@example.com", "Test Reviewer", Role.HR_REVIEWER, "*"),
    ("admin@example.com", "Test Admin", Role.HR_ADMIN, "*"),
)


async def ensure_account(
    users: Any, email: str, name: str, role: str | None, *, reset: bool
) -> tuple[Any, str]:
    """``(account, new password or "")``. A new account is ``hr_admin`` unless ``role`` says
    otherwise; an existing one changes role (and is activated) only if ``role`` is given."""
    existing = await users.by_email(email)
    if existing is None:
        return await users.create(
            email=email, display_name=name or email.split("@")[0], role=role or Role.HR_ADMIN.value
        )
    user = existing
    if role is not None:
        user = await users.update(existing.user_id, actor_id=ACTOR, role=role, active=True)
    if reset:
        return await users.reset_password(user.user_id)
    return user, ""


async def run(args: argparse.Namespace, settings: Settings, *, container: Any = None) -> list[str]:
    """The lines to hand to the operator (they may hold a new password or key)."""
    container = container or AppContainer(settings)
    out: list[str] = []
    try:
        identity = await container.identity()
        users = identity.users

        async def record(subject: str, outcome: str) -> None:
            await container.audit_safely("user_admin", actor="system", subject=subject, outcome=outcome)

        if args.revoke_key:
            await users.revoke_api_key(args.revoke_key)
            await record(f"key:{args.revoke_key}", "api_key_revoked")
            out.append(f"Revoked API key {args.revoke_key}.")
        if args.seed_test_users:
            if settings.is_production:
                raise SystemExit("--seed-test-users is for development and test only")
            for email, name, role, country in TEST_USERS:
                user, password = await ensure_account(users, email, name, role, reset=True)
                await users.update(user.user_id, actor_id=ACTOR, country=country)
                await record(f"user:{user.user_id}", "seeded")
                out.append(f"{email}  role={role}  temporary password: {password}")
        if args.dev_admin:
            if not settings.dev_admin_enabled:
                raise SystemExit(
                    "--dev-admin needs ALLOW_DEV_ADMIN=true and APP_ENV=development or test, "
                    "with no TRUSTED_HOSTS"
                )
            user = await users.ensure_dev_admin()
            await record(f"user:{user.user_id}", "dev_admin_set")
            out.append('Development administrator ready: username "admin", password "admin".')
        if args.from_env:
            email = settings.bootstrap_admin_email
            password = settings.secret("bootstrap_admin_password")
            if not (email and password):
                raise SystemExit("--from-env needs BOOTSTRAP_ADMIN_EMAIL and BOOTSTRAP_ADMIN_PASSWORD")
            if await users.by_email(email) is not None:
                out.append("The bootstrap administrator already exists. Nothing was changed.")
            else:
                # The password comes from the secret store and is never printed (these jobs
                # log to the cloud); it must be changed at the first sign-in.
                user, _ = await users.create(
                    email=email, display_name="Administrator", role=Role.HR_ADMIN, password=password
                )
                await record(f"user:{user.user_id}", "bootstrap_admin")
                out.append("The bootstrap administrator was created.")
        if args.email:
            if args.api_key is not None:
                existing = await users.by_email(args.email)
                role = args.role or (existing.role if existing else Role.HR_ADMIN.value)
                if role != Role.HR_ADMIN or (existing and not existing.active and args.role is None):
                    raise SystemExit("Only an active hr_admin can have an API key. Nothing was changed.")
            user, password = await ensure_account(
                users, args.email, args.name, args.role, reset=args.reset_password
            )
            await record(f"user:{user.user_id}", "account_set")
            state = "active" if user.active else "deactivated (use --role to activate)"
            out.append(f"Account {user.email}: role={user.role}, {state}.")
            if password:
                out.append(f"Temporary password (change it at first sign-in): {password}")
            if args.api_key is not None:
                key_id, key = await users.create_api_key(user.user_id, args.api_key)
                await record(f"key:{key_id}", "api_key_created")
                out.append(f"API key (shown once; send it as X-Admin-Key): {key}")
        return out
    finally:
        await container.shutdown()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Manage administrator accounts and API keys")
    p.add_argument("--email")
    p.add_argument("--name", default="")
    p.add_argument("--role", choices=ROLES, help="default: hr_admin for a new account")
    p.add_argument("--reset-password", action="store_true", help="issue a new temporary password")
    p.add_argument("--api-key", metavar="LABEL", help="also create an API key for this administrator")
    p.add_argument("--revoke-key", metavar="KEY_ID")
    p.add_argument("--seed-test-users", action="store_true")
    p.add_argument("--dev-admin", action="store_true", help='the "admin" / "admin" account (development)')
    p.add_argument(
        "--from-env", action="store_true", help="create the first administrator from BOOTSTRAP_ADMIN_*"
    )
    p.add_argument("--secret-file", type=Path, help="write the output there instead of printing it")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not (args.email or args.revoke_key or args.seed_test_users or args.dev_admin or args.from_env):
        parser().error("give --email, --from-env, --revoke-key, --seed-test-users or --dev-admin")
    settings = get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    try:
        lines = asyncio.run(run(args, settings), loop_factory=loop_factory())
    except HRAssistantError as exc:
        print(exc.public_message)
        return 1
    text = "\n".join(lines) + "\n"
    if args.secret_file:
        args.secret_file.write_text(text, encoding="utf-8")
        print(f"Written to {args.secret_file}")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
