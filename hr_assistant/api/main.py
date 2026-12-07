"""FastAPI application factory.

Run:  uvicorn hr_assistant.api.main:create_app --factory --host 0.0.0.0 --port 8080

Factory mode means importing this module has no side effects (no Logfire
configuration, no client creation). Tests build isolated apps with their
own settings and fake container.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware

from hr_assistant import __version__
from hr_assistant.api.middleware import (
    BodySizeLimitMiddleware,
    ClientAddressMiddleware,
    HostCheckMiddleware,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
)
from hr_assistant.api.routes import admin, auth, chat, feedback, health, privacy, ui, users
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import HRAssistantError
from hr_assistant.core.settings import Settings, get_settings
from hr_assistant.guardrails.middleware import ContentFilterMiddleware
from hr_assistant.observability.logfire_setup import ObservabilityManager
from hr_assistant.observability.logger import configure_logging, get_logger
from hr_assistant.observability.rius_setup import RiusTracing

logger = get_logger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    settings: Settings | None = None,
    container: AppContainer | None = None,
    *,
    configure_observability: bool = True,
) -> FastAPI:
    """Build the app. Tests pass their own settings/container and skip Logfire."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.logs_dir, **settings.log_destinations)
    observability = ObservabilityManager(settings)
    if configure_observability:
        observability.configure()
        RiusTracing.configure(settings)  # after Logfire, so Logfire keeps the global tracer

    app_container = container or AppContainer(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await app_container.startup()
        try:
            yield
        finally:
            await app_container.shutdown()
            if configure_observability:
                await anyio.to_thread.run_sync(RiusTracing.shutdown)  # flushes pending spans

    show_docs = not settings.is_production
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if show_docs else None,
        redoc_url="/redoc" if show_docs else None,
        openapi_url="/openapi.json" if show_docs else None,
    )
    app.state.container = app_container
    app.state.settings = settings

    # Middleware: the LAST one added is the OUTERMOST.
    # Resulting order (outermost first): SecurityHeaders -> CORS -> RequestId -> BodySize.
    # SecurityHeaders and CORS sit outside RequestId, so even the safe 500 that
    # RequestIdMiddleware builds carries security and CORS headers.
    app.add_middleware(
        ContentFilterMiddleware,
        settings=settings,
        redis_getter=lambda: app_container.redis,
        audit=app_container.audit_safely,
        blocked=app_container.record_blocked,
        user_of=app_container.session_user_id,
        # Looked up at call time, so a container (or a test) can replace it.
        signed_in=lambda request: app_container.signed_in_user(request),
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.max_body_bytes,
        # Multipart overhead on top of the document size limit (enforced again while reading).
        path_limits={admin.UPLOAD_PATH: settings.ingestion_max_upload_bytes + 65_536},
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Authorization", "X-Request-ID", "X-Admin-Key"],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(HostCheckMiddleware, allowed_hosts=settings.allowed_hosts)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.add_middleware(ClientAddressMiddleware, hops=settings.trusted_proxy_hops)  # outermost

    _register_exception_handlers(app)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(chat.router)
    app.include_router(feedback.router)
    app.include_router(privacy.router)
    app.include_router(admin.router)
    app.include_router(ui.router)

    if configure_observability:
        observability.instrument_app(app)
    return app


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(HRAssistantError)
    async def _app_error(request: Request, exc: HRAssistantError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        if exc.status_code >= 500:
            logger.error("%s: %s", type(exc).__name__, exc)
        content = {"detail": exc.public_message, "request_id": request_id}
        if exc.code:
            content["code"] = exc.code
        return JSONResponse(
            status_code=exc.status_code,
            content=content,
            headers={"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Field locations and messages only: never echo the submitted input.
        errors = [{"loc": list(err.get("loc", [])), "msg": err.get("msg", "")} for err in exc.errors()]
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Invalid request.",
                "errors": errors,
                "request_id": getattr(request.state, "request_id", None),
            },
        )
