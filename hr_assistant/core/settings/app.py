"""The web app, its limits, pages, database, cache and scaling."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import NoDecode

from hr_assistant.core.settings.base import BASE_DIR, AppEnv


class AppSettings(BaseModel):
    """The web app, its limits, pages, database, cache and scaling."""

    # ---- App -------------------------------------------------------------
    app_name: str = "HR Policy Assistant"
    app_env: AppEnv = AppEnv.DEVELOPMENT
    log_level: str = "INFO"
    logs_dir: Path = BASE_DIR / "logs"
    # Where log lines go. At least one must be on. Logfire also needs LOGFIRE_TOKEN; switching
    # its log lines off leaves its traces, metrics and events (alerts, dashboards) in place.
    log_to_console: bool = True
    log_to_file: bool = True
    log_to_logfire: bool = True
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:8080", "http://127.0.0.1:8080"]
    )
    max_body_bytes: int = 1_048_576  # 1 MiB for JSON requests
    readiness_timeout_seconds: float = 3.0
    # ---- Chat backend limits --------------------------------------------------
    chat_timeout_seconds: float = 120.0  # overall deadline for one answer
    chat_max_concurrency: int = 8  # worker threads reserved for blocking chat work
    assistant_warmup: bool = True  # build the chat graph in the background at startup
    assistant_build_timeout_seconds: float = 180.0
    assistant_retry_backoff_seconds: float = 30.0  # wait before rebuilding after a failure
    # ---- Infrastructure ------------------------------------------------------
    database_url: SecretStr | None = None  # postgresql://user:pass@host:5432/db
    redis_url: SecretStr | None = None  # redis://host:6379/0
    # ---- UI and disclosures (Stage 10) ---------------------------------------
    # The privacy notice the UI links to. Empty: the built-in draft at /privacy.
    privacy_notice_url: str = ""
    # Who employees contact about their data; shown on the built-in notice.
    privacy_contact: str = ""
    # ---- Running several instances (Stage 12) ----------------------------------
    # auto: redis in staging/production, in-process in development and test.
    coordination_backend: Literal["auto", "memory", "redis"] = "auto"
    # How many trusted proxies (load balancer, cloud ingress) append to X-Forwarded-For.
    # 0: the connecting address is the client. The Terraform modules set 1.
    trusted_proxy_hops: int = 0
    # Used once by ``create_admin --from-env`` in a cloud job; unset otherwise.
    bootstrap_admin_email: str = ""
    bootstrap_admin_password: SecretStr | None = None
