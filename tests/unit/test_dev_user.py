"""Stage 11 replaced the development-user placeholder: the user is the signed-in one."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from hr_assistant.auth.dependencies import current_principal, current_user
from hr_assistant.auth.rbac import Principal, UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import AuthenticationError, AuthorizationError


async def test_current_user_comes_from_the_principal_not_the_settings(make_settings):
    principal = Principal(
        profile=UserProfile(user_id="signed-in", role="employee", department="people"),
        role="employee",
        via="cookie",
    )

    profile = await current_user(principal)

    assert (profile.user_id, profile.department) == ("signed-in", "people")


async def test_a_temporary_password_cannot_use_the_app():
    from hr_assistant.auth.dependencies import active_principal

    principal = Principal(
        profile=UserProfile(user_id="new", role="employee"),
        role="employee",
        via="cookie",
        must_change_password=True,
    )

    with pytest.raises(AuthorizationError):
        await active_principal(principal)


@pytest.mark.parametrize("env", ["development", "test", "production"])
async def test_no_environment_has_a_user_without_credentials(make_settings, env):
    request = Request({"type": "http", "method": "GET", "path": "/api/chat", "headers": []})

    with pytest.raises(AuthenticationError):
        await current_principal(request, AppContainer(make_settings(app_env=env)), "request-1")
