"""The two web interfaces. Each has its own layout and its own sign-in page.

* **Employee app**: ``/`` (chat), ``/account``, ``/privacy``; sign in at ``/login``.
* **Admin console** (HR staff only): ``/admin/reviews`` for reviewers and administrators;
  ``/admin/documents``, ``/admin/users`` and ``/admin/costs`` for administrators; sign in at
  ``/admin/login``.

A page without a session redirects to its sign-in page; a signed-in account without the role
gets a 403 page. The pages are shells: every datum comes from the protected API, which checks
the caller again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from hr_assistant.api.dependencies import get_container
from hr_assistant.auth.dependencies import authenticate
from hr_assistant.auth.rbac import Principal, Role
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import AuthenticationError, AuthorizationError
from hr_assistant.gateway.routes import routes_from_settings
from hr_assistant.services.chat_service import THREAD_LIST_LIMIT

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
BUILT_IN_NOTICE = "/privacy"
PROVIDER_NAMES = {
    "groq": "Groq",
    "cloudflare": "Cloudflare",
    "mesh": "Mesh API",
    "custom": "another AI provider",
}
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["ui"], include_in_schema=False)
ADMIN_ONLY = (Role.HR_ADMIN,)
STAFF = (Role.HR_REVIEWER, Role.HR_ADMIN)


async def page_principal(
    request: Request, container: AppContainer = Depends(get_container)
) -> Principal | None:
    """Who is looking at a page, or None (the page then redirects to its sign-in)."""
    try:
        return await authenticate(request, container)
    except (AuthenticationError, AuthorizationError):
        return None


def _page(
    request: Request,
    container: AppContainer,
    template: str,
    page: str,
    principal: Principal | None,
    *,
    status_code: int = 200,
    **extra: Any,
) -> HTMLResponse:
    settings = container.settings
    context = {
        "app_name": settings.app_name,
        "page": page,
        "me": principal,
        "is_staff": principal is not None and principal.is_staff,
        "is_admin": principal is not None and principal.role == Role.HR_ADMIN,
        "notice_url": settings.privacy_notice_url or BUILT_IN_NOTICE,
        **extra,
    }
    response = templates.TemplateResponse(request, template, context, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"  # nothing of one user's session is reused
    return response


def _model_providers(settings: Any) -> str:
    """The companies that actually receive model calls (every route's providers)."""
    try:
        routes = routes_from_settings(settings)
    except ValueError:  # not set up yet
        return PROVIDER_NAMES[settings.llm_primary_provider]
    return " and ".join(sorted({PROVIDER_NAMES[t.provider] for r in routes.values() for t in r.targets}))


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# ---- sign-in ------------------------------------------------------------------------------
def _sign_in_page(request: Request, container: AppContainer, portal: str) -> HTMLResponse:
    layout = "base_admin.html" if portal == "admin" else "base.html"
    return _page(request, container, "login.html", "login", None, layout=layout, portal=portal)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, container: AppContainer = Depends(get_container)) -> HTMLResponse:
    return _sign_in_page(request, container, "app")


@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(
    request: Request, container: AppContainer = Depends(get_container)
) -> HTMLResponse:
    return _sign_in_page(request, container, "admin")


# ---- employee app -----------------------------------------------------------------------------
@router.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    if principal is None:
        return _redirect("/login")
    if principal.must_change_password:
        return _redirect("/account")
    return _page(request, container, "index.html", "chat", principal)


@router.get("/account", response_class=HTMLResponse)
async def account(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    if principal is None:
        return _redirect("/login")
    return _page(request, container, "account.html", "account", principal, layout="base.html", portal="app")


@router.get(BUILT_IN_NOTICE, response_class=HTMLResponse)
async def privacy_notice(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> HTMLResponse:
    """The built-in draft privacy notice (public). Its periods and switches come from the settings."""
    s = container.settings
    retention = [
        (
            "Conversations, after their last message (kept while HR still has to answer)",
            s.retention_threads_days,
        ),
        ("Feedback", s.retention_feedback_days),
        ("HR reviews, after they are decided or cancelled", s.retention_reviews_days),
        ("Audit records (events and times, never your question text)", s.retention_audit_days),
        ("Technical log files", s.retention_logs_days),
        ("Questions blocked as misuse, which an HR administrator may read", s.retention_security_events_days),
        ("Usage and cost counters", s.cost_retention_days),
    ]
    return _page(
        request,
        container,
        "privacy.html",
        "privacy",
        principal,
        contact=s.privacy_contact,
        retention=retention,
        masking=s.pii_redaction_enabled,
        content_tracing=s.langsmith_content_tracing,
        model_providers=_model_providers(s),
        thread_list_limit=THREAD_LIST_LIMIT,
    )


# ---- admin console ----------------------------------------------------------------------------
def _console(
    request: Request,
    container: AppContainer,
    principal: Principal | None,
    template: str,
    page: str,
    roles: tuple[str, ...],
) -> Response:
    if principal is None:
        return _redirect("/admin/login")
    if principal.must_change_password:
        return _redirect("/admin/account")
    if principal.role not in roles:
        return _page(request, container, "forbidden.html", "forbidden", principal, status_code=403)
    return _page(request, container, template, page, principal)


@router.get("/admin")
async def admin_home() -> RedirectResponse:
    return _redirect("/admin/reviews")


@router.get("/admin/account", response_class=HTMLResponse)
async def admin_account(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    if principal is None or not principal.is_staff:
        return _redirect("/admin/login")
    return _page(
        request, container, "account.html", "account", principal, layout="base_admin.html", portal="admin"
    )


@router.get("/admin/reviews", response_class=HTMLResponse)
async def review_panel(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    return _console(request, container, principal, "admin.html", "reviews", STAFF)


@router.get("/admin/documents", response_class=HTMLResponse)
async def document_panel(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    return _console(request, container, principal, "documents.html", "documents", ADMIN_ONLY)


@router.get("/admin/users", response_class=HTMLResponse)
async def user_panel(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    return _console(request, container, principal, "users.html", "users", ADMIN_ONLY)


@router.get("/admin/security", response_class=HTMLResponse)
async def security_panel(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    return _console(request, container, principal, "security.html", "security", ADMIN_ONLY)


@router.get("/admin/costs", response_class=HTMLResponse)
async def cost_dashboard(
    request: Request,
    container: AppContainer = Depends(get_container),
    principal: Principal | None = Depends(page_principal),
) -> Response:
    return _console(request, container, principal, "costs.html", "costs", ADMIN_ONLY)
