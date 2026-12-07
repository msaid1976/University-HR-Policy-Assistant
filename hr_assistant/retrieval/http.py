"""POST with backoff on 429/5xx for the Jina APIs.

``httpx.AsyncHTTPTransport(retries=...)`` only retries failed connections, so
rate limits and server errors are retried here, honouring ``Retry-After``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
ATTEMPTS = 3
BACKOFF_SECONDS = 0.5
MAX_DELAY_SECONDS = 10.0


async def post_json(
    client: httpx.AsyncClient, url: str, *, headers: dict[str, str], json: Any
) -> httpx.Response:
    """POST and return the response; raise ``httpx.HTTPStatusError`` once retries are used up."""
    for attempt in range(ATTEMPTS):
        response = await client.post(url, headers=headers, json=json)
        if response.status_code not in RETRYABLE_STATUS or attempt == ATTEMPTS - 1:
            response.raise_for_status()
            return response
        retry_after = response.headers.get("retry-after", "")
        delay = float(retry_after) if retry_after.isdigit() else BACKOFF_SECONDS * 2**attempt
        await asyncio.sleep(min(delay, MAX_DELAY_SECONDS))
    raise AssertionError("unreachable")
