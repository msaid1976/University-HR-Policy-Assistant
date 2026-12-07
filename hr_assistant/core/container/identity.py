"""Sign-in, the audit log and the blocked-question log."""

from __future__ import annotations

from typing import Any

import anyio

from hr_assistant.core.container.common import logger
from hr_assistant.observability import metrics


class IdentityMixin:
    """Sign-in, the audit log and the blocked-question log."""

    async def _audit_log(self, memory: Any) -> Any:
        if self._audit is None:
            from hr_assistant.cache.keys import cache_secret
            from hr_assistant.observability.audit import AuditService

            audit = AuditService(memory.database, secret=cache_secret(self.settings))
            await audit.setup()
            self._audit = self._audit or audit
        return self._audit

    async def _blocked_log(self, memory: Any) -> Any:
        if self._blocked is None:
            from hr_assistant.guardrails.blocked import BlockedQuestionLog

            log = BlockedQuestionLog(memory.database, enabled=self.settings.security_review_enabled)
            await log.setup()
            self._blocked = self._blocked or log
        return self._blocked

    async def blocked_questions(self) -> Any:
        await self.chat_service()
        return self._blocked

    async def record_blocked(self, **fields: Any) -> None:
        """Keep a pre-screen block for review, if the log is ready; never raises."""
        if self._blocked is None:
            logger.warning("blocked-question log not ready: not stored")
            return
        if self._chat_service is None:  # no deletion can be running without it
            await self._blocked.record_safely(**fields)
            return
        try:
            # Counted as one of the user's turns: refused while their data is being deleted,
            # and a deletion waits for it.
            async with self._chat_service.turn(fields["user_id"]):
                await self._blocked.record_safely(**fields)
        except Exception as exc:  # noqa: BLE001 - the refusal must still reach the employee
            logger.warning("blocked question not stored: %s", type(exc).__name__)

    async def identity(self) -> Any:
        """Users and sign-in. Built without the chat graph, so signing in works even while
        search or the models are down."""
        if self._identity is None:
            async with self._identity_lock:
                if self._identity is None:
                    from hr_assistant.auth.identity import build_identity

                    with anyio.fail_after(self.settings.assistant_build_timeout_seconds):
                        memory = await self.memory()
                        await self._audit_log(memory)
                        await self._blocked_log(memory)
                        self._identity = await build_identity(
                            self.settings, memory.database, coordinator=self.coordinator
                        )
        return self._identity

    def session_user_id(self, request: Any) -> str:
        """The user id of a validly signed session token on the request, or "" (no database)."""
        if self._identity is None:
            return ""
        from hr_assistant.auth.dependencies import SESSION_COOKIE, bearer_token

        token = bearer_token(request) or request.cookies.get(SESSION_COOKIE, "")
        try:
            return self._identity.tokens.verify(token).user_id if token else ""
        except Exception:  # noqa: BLE001 - an invalid token is simply not a user
            return ""

    async def signed_in_user(self, request: Any) -> str:
        """The caller's user id if they may use the app now, else "" (never raises)."""
        from hr_assistant.auth.dependencies import authenticate, check_browser_origin

        try:
            principal = await authenticate(request, self)
            if principal.via == "cookie":
                check_browser_origin(request)
        except Exception:  # noqa: BLE001 - the route refuses with the proper error
            return ""
        return "" if principal.must_change_password else principal.profile.user_id

    async def current_profile(self, user_id: str) -> Any:
        """The account's profile now; False if it can no longer sign in; None without one."""
        users = (await self.identity()).users
        user = await users.get(user_id)
        if user is None:
            return None
        return user.profile() if users.usable(user) else False

    async def audit_safely(self, event: str, **fields: Any) -> None:
        """Append an audit row if the audit log is ready; never raises (see ``AuditService``).

        It does not build the chat service: a refused request must stay cheap."""
        if self._audit is None:
            logger.warning("audit log not ready: event=%s not recorded", event)
            metrics.count("hr_audit_write_failures", event=event)
            return
        await self._audit.record_safely(event, **fields)
