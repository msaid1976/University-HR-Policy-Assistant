"""Roles, the user context shared by routes and services, and the signed-in principal.

Roles (Stage 11):

* ``employee``: the chat, their own conversations, feedback and data requests.
* ``hr_reviewer``: also the HR review queue for answers, and the feedback candidates.
* ``hr_admin``: everything a reviewer can do, plus policy documents, costs and user accounts.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, Field


class Role(StrEnum):
    EMPLOYEE = "employee"
    HR_REVIEWER = "hr_reviewer"
    HR_ADMIN = "hr_admin"


ROLES = tuple(role.value for role in Role)
STAFF_ROLES = (Role.HR_REVIEWER, Role.HR_ADMIN)


class UserProfile(BaseModel):
    """The minimal, non-secret identity context used by application code.

    ``country``, ``department``, ``grade`` and ``employment_type`` decide which policy
    documents the user may see (``retrieval/access_filter.py``).
    """

    user_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    country: str = "*"
    department: str = "*"
    grade: str = "*"
    employment_type: str = "*"


@dataclass(frozen=True)
class Principal:
    """Who is calling, established from verified credentials only."""

    profile: UserProfile
    role: str  # from the user database, never from the caller
    via: str  # "cookie", "bearer", "api_key" or "oidc"
    email: str = ""
    display_name: str = ""
    must_change_password: bool = False

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES
