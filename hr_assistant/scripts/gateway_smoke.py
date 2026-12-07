"""Live check of the model providers: one tiny call per route, or per provider.

    python -m hr_assistant.scripts.gateway_smoke                      # assistant, guard, judge
    python -m hr_assistant.scripts.gateway_smoke --provider cloudflare  # the assistant route there only

Exit code 1 if any call fails. Prints provider, model and status, never a key.
"""

from __future__ import annotations

import argparse
import asyncio

from hr_assistant.core.settings import Settings
from hr_assistant.gateway.client import LLMGateway


async def main(requests: int, provider: str | None, route: str | None) -> int:
    settings = Settings()
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.secret("redis_url"))
    gateway = LLMGateway(settings, redis=redis)
    routes = [route] if route else (["assistant"] if provider else ["assistant", "guard", "judge"])
    failed = 0
    try:
        for name in routes:
            for _ in range(requests):
                try:
                    response = await gateway.chat(
                        name,
                        [{"role": "user", "content": "Reply with the single word OK."}],
                        request_id="gateway-smoke",
                        user_id="gateway-smoke",
                        budget=gateway.request_budget(),
                        max_tokens=200,
                        provider=provider,
                    )
                except Exception as exc:  # noqa: BLE001 - reported
                    failed += 1
                    status = getattr(exc, "status_code", "")
                    print(f"FAIL {name}: {type(exc).__name__} {status}")
                    continue
                text = (response.choices[0].message.content or "").strip()[:40]
                used = getattr(response.usage, "total_tokens", "?")
                print(f"ok   {name}: model={response.model} tokens={used} reply={text!r}")
    finally:
        await gateway.aclose()
        await redis.aclose()
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live check of the model providers")
    parser.add_argument("--requests", type=int, default=1)
    parser.add_argument("--provider", help="send to this provider only: groq, cloudflare, mesh or custom")
    parser.add_argument("--route", help="one route: assistant, grader, guard, judge or summarizer")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.requests, args.provider, args.route)))
