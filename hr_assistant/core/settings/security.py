"""Privacy, guardrails and sign-in."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import NoDecode


class SecuritySettings(BaseModel):
    """Privacy, guardrails and sign-in."""

    # ---- Privacy and compliance (Stage 9) -------------------------------------------
    # Mask emails, phone, IC, card, bank, passport and staff numbers in the employee's text
    # before any model, search or storage sees it (privacy/redaction.py).
    pii_redaction_enabled: bool = True
    # Retention periods in days (proposed: confirm for your organisation). Deleted by
    # ``python -m hr_assistant.scripts.retention_job --apply``.
    retention_threads_days: int = 90  # conversations, from their last turn
    retention_feedback_days: int = 180
    retention_reviews_days: int = 365  # decided or cancelled HR reviews
    retention_audit_days: int = 730
    retention_logs_days: int = 30
    retention_archived_document_days: int = 365  # withdrawn or replaced policy versions
    retention_pending_upload_days: int = 30  # uploads never approved
    retention_security_events_days: int = 90  # blocked questions awaiting or after review
    # Keep questions blocked as attacks (identifiers masked) for an administrator to review.
    security_review_enabled: bool = True
    # What leaves the app. Both are off unless set: they send question and answer text.

    langsmith_content_tracing: bool = False  # LangSmith receives every graph run, with text
    logfire_base_url: str | None = None
    # ---- Guardrails --------------------------------------------------------
    guard_rate_limit_requests: int = 30
    guard_rate_limit_window_seconds: int = 60
    support_contact: str = "HR or the employee assistance programme"
    # Comma-separated; links in answers to any other domain are blocked.
    trusted_link_domains: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["hr.company.example"]
    )
    # ---- The evaluation's synthetic user (and, before Stage 11, the app's only user) ----
    dev_user_id: str = "dev-user"
    dev_user_role: str = "employee"
    dev_user_country: str = "*"
    dev_user_department: str = "*"
    dev_user_grade: str = "*"
    dev_user_employment_type: str = "*"
    # ---- Sign-in (Stage 11) ------------------------------------------
    # Signs the session tokens. At least 32 random characters; required in staging/production
    # (development and test use a random one per process if unset: restarts sign users out).
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_issuer: str = "hr-policy-assistant"
    jwt_audience: str = "hr-policy-assistant"
    auth_session_minutes: int = 480
    auth_login_attempts_per_minute: int = 20  # per client address
    # Company sign-in tokens (OIDC). All of issuer, audience and JWKS URL, or none.
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    oidc_email_claim: str = "email"
    oidc_verified_claim: str = "email_verified"  # must be true (Azure AD: configure xms_edov)
    # Host names the app answers to, besides localhost in development and test. Empty in
    # staging/production: not checked here (the load balancer does).
    trusted_hosts: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # The "admin" / "admin" account. Works only when this is true AND APP_ENV is explicitly
    # development or test AND no extra trusted host is configured.
    allow_dev_admin: bool = False
