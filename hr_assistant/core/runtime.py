"""Event-loop helpers.

psycopg's async driver (Postgres: health checks now, LangGraph checkpointer
in Stage 5) cannot run on Windows' default *Proactor* event loop. On
Windows we use the *Selector* loop. Linux/macOS and the Docker image keep
the default (uvloop under uvicorn[standard]).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable


def loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    """Loop factory for ``asyncio.run(..., loop_factory=...)`` (None = default)."""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop
    return None
