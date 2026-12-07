"""Ticketing adapters: optionally open an HR ticket (ServiceNow, Jira) for each review.

The default does nothing. The ServiceNow and Jira adapters are stubs until a deployment
provides credentials: they log that they are not configured and return no ticket reference,
so nothing claims a ticket exists when none was created.
"""

from __future__ import annotations

from typing import Protocol

from hr_assistant.core.settings import Settings
from hr_assistant.observability.logger import get_logger

logger = get_logger(__name__)


class Ticketing(Protocol):
    name: str

    async def create(self, *, review_id: str, kind: str, reason: str) -> str | None:
        """Open a ticket; return its reference, or None when no ticket was created."""
        ...


class NoopTicketing:
    name = "none"

    async def create(self, *, review_id: str, kind: str, reason: str) -> str | None:
        return None


class _StubTicketing:
    name = "stub"

    async def create(self, *, review_id: str, kind: str, reason: str) -> str | None:
        logger.warning("%s ticketing is not configured; no ticket for review_id=%s", self.name, review_id)
        return None


class ServiceNowTicketing(_StubTicketing):
    name = "servicenow"


class JiraTicketing(_StubTicketing):
    name = "jira"


def build_ticketing(settings: Settings) -> Ticketing:
    return {"servicenow": ServiceNowTicketing, "jira": JiraTicketing}.get(
        settings.ticketing_backend, NoopTicketing
    )()
