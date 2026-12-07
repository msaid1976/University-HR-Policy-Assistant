"""Application exception hierarchy.

API handlers map these to HTTP responses with *safe* messages. Internal
details never reach the client; they go to logs and traces with the
request id.
"""

from __future__ import annotations


class HRAssistantError(Exception):
    """Base class for all expected application errors."""

    status_code: int = 500
    public_message: str = "Something went wrong. Please try again later."
    code: str = ""  # a stable identifier the UI may act on

    def __init__(self, message: str | None = None, *, public_message: str | None = None):
        super().__init__(message or self.public_message)
        if public_message is not None:
            self.public_message = public_message


class ConfigurationError(HRAssistantError):
    """A required setting is missing or invalid."""

    public_message = "The service is not configured correctly."


class DependencyUnavailableError(HRAssistantError):
    """A backing service (Qdrant, Redis, Postgres, LLM gateway) is unavailable."""

    status_code = 503
    public_message = "The service is temporarily unavailable. Please try again shortly."


class AuthenticationError(HRAssistantError):
    """No valid credentials."""

    status_code = 401
    public_message = "Sign in to continue."


class AuthorizationError(HRAssistantError):
    """Signed in, but not allowed."""

    status_code = 403
    public_message = "You do not have access to this."


class TooManyRequestsError(HRAssistantError):
    status_code = 429
    public_message = "Too many attempts. Wait a minute and try again."


class BudgetExceededError(HRAssistantError):
    """A request or daily LLM usage limit was exceeded."""

    status_code = 429
    public_message = "This request exceeds the assistant usage limit. Please try again later."


class NotFoundError(HRAssistantError):
    """A resource does not exist, or belongs to another user (the two are indistinguishable)."""

    status_code = 404
    public_message = "Not found."


class ConflictError(HRAssistantError):
    """The request clashes with the resource's current state (for example, a decided review)."""

    status_code = 409
    public_message = "This request conflicts with the current state. Refresh and try again."


class DuplicateDocumentError(ConflictError):
    """An upload looks like a new copy of a document that already exists."""

    code = "possible_duplicate"


class InvalidRequestError(HRAssistantError):
    """A well-formed request that the current resource cannot accept."""

    status_code = 422
    public_message = "Invalid request."


class PayloadTooLargeError(HRAssistantError):
    status_code = 413
    public_message = "Request body is too large."
