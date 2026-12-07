"""Boot the real production factory (Logfire ON) in a clean subprocess.

Other API tests build apps with ``configure_observability=False``. This one
runs the exact code path uvicorn runs, so configuration bugs (e.g. an
invalid scrubbing regex) fail here instead of crash-looping the container.
It is a subprocess because ``logfire.configure`` is process-global.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCRIPT = """
import os
# Settings the boot must not pick up from the developer's environment.
prefixes = (
    "LOGFIRE_", "QDRANT_", "PORTKEY_", "GROQ_", "CLOUDFLARE_", "MESH_", "LLM_", "GATEWAY_", "JINA_",
    "DATABASE_", "REDIS_",
)
for name in list(os.environ):
    if name.startswith(prefixes):
        del os.environ[name]
from fastapi.testclient import TestClient
from hr_assistant.core.settings import Settings
import hr_assistant.core.settings as s
s.get_settings.cache_clear()
settings = Settings(_env_file=None, assistant_warmup=False)
s.get_settings = lambda: settings
from hr_assistant.api.main import create_app
app = create_app(settings)          # configure_observability=True (production path)
with TestClient(app) as client:
    r = client.get("/api/health")
    assert r.status_code == 200, r.status_code
    assert r.headers.get("x-request-id")
print("BOOT_OK")
"""


def test_production_factory_boots_with_logfire():
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "BOOT_OK" in result.stdout, result.stderr[-2000:]
