"""Tells HR reviewers that a review is waiting (email, Slack or Teams webhooks).

A notification carries the review id, kind, reason, deadline and a link to the review panel.
It never carries the employee's question, the draft answer or the employee's id: those stay
in the review queue, behind the admin routes.

Sending never fails the caller: :class:`CompositeNotifier` returns the names of the channels
that failed, and the review service records them in the audit trail.
"""

from __future__ import annotations

import asyncio
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Protocol

import anyio

from hr_assistant.core.settings import Settings
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)

_SMTP_LIMITER = anyio.CapacityLimiter(2)


@dataclass(frozen=True)
class Notification:
    review_id: str
    kind: str
    reason: str
    due_at: str
    event: str  # "created" or "overdue"


def render(note: Notification, base_url: str) -> tuple[str, str]:
    """(subject, body). Only fixed fields: nothing an employee typed."""
    overdue = note.event == "overdue"
    subject = f"[HR assistant] {'OVERDUE ' if overdue else ''}review needed: {note.reason} ({note.kind})"
    body = (
        f"{'An HR review is overdue.' if overdue else 'A new HR review is waiting.'}\n"
        f"Review: {note.review_id}\nKind: {note.kind}\nReason: {note.reason}\nDue: {note.due_at}\n"
        f"Open the review panel: {base_url}/admin/reviews"
    )
    return subject, body


class Notifier(Protocol):
    name: str

    async def notify(self, note: Notification) -> None: ...


class EmailNotifier:
    name = "email"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def notify(self, note: Notification) -> None:
        subject, body = render(note, self._settings.hitl_public_base_url)
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self._settings.hitl_notify_email_from
        message["To"] = ", ".join(self._settings.hitl_notify_email_to)
        message.set_content(body)
        await anyio.to_thread.run_sync(self._send, message, limiter=_SMTP_LIMITER)

    def _send(self, message: EmailMessage) -> None:
        s = self._settings
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.secret("smtp_password"))
            smtp.send_message(message)


class WebhookNotifier:
    """Slack and Teams incoming webhooks both accept ``{"text": ...}``."""

    def __init__(self, settings: Settings, http: Any) -> None:
        self._settings = settings
        self._http = http
        self.name = settings.hitl_webhook_kind

    async def notify(self, note: Notification) -> None:
        subject, body = render(note, self._settings.hitl_public_base_url)
        text = f"*{subject}*\n{body}" if self.name == "slack" else f"**{subject}**\n\n{body}"
        response = await self._http.post(
            self._settings.secret("hitl_webhook_url"), json={"text": text}, timeout=10.0
        )
        response.raise_for_status()


class MemoryNotifier:
    """Records notifications (tests and local runs without a mailbox)."""

    name = "memory"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def notify(self, note: Notification) -> None:
        self.sent.append(note)


class CompositeNotifier:
    def __init__(self, notifiers: list[Any]) -> None:
        self.notifiers = notifiers

    async def notify(self, note: Notification) -> list[str]:
        """Send on every channel at once; return the names of the channels that failed."""
        results = await asyncio.gather(*(n.notify(note) for n in self.notifiers), return_exceptions=True)
        failed = []
        for notifier, result in zip(self.notifiers, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "review notification failed channel=%s error=%s review_id=%s",
                    notifier.name,
                    type(result).__name__,
                    note.review_id,
                )
                failed.append(notifier.name)
        return failed


def build_notifier(settings: Settings, http: Any) -> CompositeNotifier:
    notifiers: list[Any] = []
    if settings.smtp_host and settings.hitl_notify_email_to:
        notifiers.append(EmailNotifier(settings))
    if settings.hitl_webhook_url:
        notifiers.append(WebhookNotifier(settings, http))
    if not notifiers:
        logger.warning("No HR review notification channel is configured (SMTP_HOST or HITL_WEBHOOK_URL)")
    return CompositeNotifier(notifiers)
