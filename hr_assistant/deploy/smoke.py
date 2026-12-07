"""Checks a deployed instance without signing in: healthy, dependencies ready, and closed to
anonymous callers (including the development default account)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from hr_assistant.deploy.runner import DeployError

Fetch = Callable[[str, str, bytes | None], tuple[int, str]]


def fetch(method: str, url: str, body: bytes | None = None) -> tuple[int, str]:
    if not url.startswith("https://"):
        raise DeployError(f"refusing to check a non-https address: {url}")
    request = urllib.request.Request(url, data=body, method=method)  # noqa: S310 - https only
    request.add_header("Content-Type", "application/json")
    request.add_header("X-Requested-With", "hr-assistant")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # nosec B310
            return response.status, response.read(20_000).decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, type(exc).__name__


def _ready(status: int, body: str) -> bool:
    try:
        return status == 200 and json.loads(body).get("status") == "ready"
    except ValueError:
        return False


def smoke(
    base_url: str,
    *,
    candidate: bool = False,
    get: Fetch = fetch,
    attempts: int = 30,
    pause: float = 10.0,
    echo=print,
) -> None:
    """Raise ``DeployError`` unless every check passes. A ``candidate`` revision is reached by
    its own address, which only the health endpoints accept."""
    base = base_url.rstrip("/")
    for attempt in range(1, attempts + 1):
        status, body = get("GET", f"{base}/api/ready", None)
        if _ready(status, body):
            break
        if attempt == attempts:
            raise DeployError(f"not ready after {attempts} attempts (last status {status})")
        time.sleep(pause)
    checks: list[tuple[str, str, str, bytes | None, int]] = [("liveness", "GET", "/api/health", None, 200)]
    if not candidate:
        admin = json.dumps({"email": "admin", "password": "admin", "portal": "admin"}).encode()
        checks += [
            ("sign-in page", "GET", "/login", None, 200),
            ("anonymous chat refused", "POST", "/api/chat", b'{"question": "How much leave?"}', 401),
            ("no default admin", "POST", "/api/auth/login", admin, 401),
            ("no API docs", "GET", "/docs", None, 404),
        ]
    failed = []
    for name, method, path, body, expected in checks:
        status, _ = get(method, base + path, body)
        echo(f"  {'ok  ' if status == expected else 'FAIL'} {name}: {status}")
        if status != expected:
            failed.append(name)
    if failed:
        raise DeployError("smoke test failed: " + ", ".join(failed))
