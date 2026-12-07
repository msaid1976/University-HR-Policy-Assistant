"""Local dev server:  python -m hr_assistant.api [--port 8080] [--reload]

Uses the Selector event loop on Windows (required by psycopg async), which
plain ``uvicorn`` does not do. In Docker/Linux the image runs uvicorn
directly (see Dockerfile).
"""

from __future__ import annotations

import argparse
import asyncio

import uvicorn

from hr_assistant.core.runtime import loop_factory


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the HR Policy Assistant API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    config = uvicorn.Config(
        "hr_assistant.api.main:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        loop="none",  # we provide the loop below
        proxy_headers=True,
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve(), loop_factory=loop_factory())


if __name__ == "__main__":
    main()
