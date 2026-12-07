"""FastAPI dependencies shared by the routers."""

from __future__ import annotations

from fastapi import Request

from hr_assistant.core.container import AppContainer


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


def get_request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "-")
