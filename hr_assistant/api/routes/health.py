"""Liveness and readiness probes.

* ``GET /api/health`` - **liveness**: the process is up. It never touches
  dependencies, so a slow database cannot get the container killed.
* ``GET /api/ready`` - **readiness**: every dependency is checked
  concurrently with a timeout. Returns 503 if a *required* one fails, so a
  load balancer stops sending traffic.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from hr_assistant import __version__
from hr_assistant.api.dependencies import get_container
from hr_assistant.api.schemas import HealthResponse, ReadinessResponse
from hr_assistant.core.container import AppContainer

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health(container: AppContainer = Depends(get_container)) -> HealthResponse:
    settings = container.settings
    return HealthResponse(
        service=settings.app_name,
        version=__version__,
        environment=settings.app_env.value,
    )


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def ready(container: AppContainer = Depends(get_container)) -> JSONResponse:
    report = await container.check_readiness()
    return JSONResponse(status_code=200 if report.ready else 503, content=report.as_dict())
