"""Load test (Stage 12). Run against staging, never production.

    uv pip install --python .venv\\Scripts\\python.exe -r requirements-load.txt
    set LOAD_ACCOUNTS=tester1@acme.example:password one,tester2@acme.example:password two
    set LOAD_ADMIN=admin@acme.example:password      # optional: cost per question
    .venv\\Scripts\\python.exe -m locust -f tests/load/locustfile.py --host https://hr-staging.example.com \\
        --headless --users 20 --spawn-rate 2 --run-time 10m

Use at least one account per two users: each is rate limited (GUARD_RATE_LIMIT_REQUESTS a
minute) and has a daily token quota. Most questions carry a changing number so that the model
answers them (a few repeat, to measure the cache). The process exits 1 when a service-level
objective is missed, or when too few uncached answers were measured (LOAD_MIN_ANSWERS).
Every question costs model usage.
"""

from __future__ import annotations

import itertools
import os
import random

from locust import HttpUser, between, events, task

from tests.load.slo import MIN_UNCACHED_ANSWERS, P95_ANSWER_SECONDS, Measured, breaches

QUESTIONS = (
    "How many days of paid annual leave do I get per year?",
    "How many days of unused annual leave can be carried forward?",
    "How many paid sick days do I get per year?",
    "How many days per week can I work from home?",
    "How long is the probation period?",
    "What is the notice period if I resign?",
)


def _accounts(name: str) -> list[tuple[str, str]]:
    pairs = [item.split(":", 1) for item in os.environ.get(name, "").split(",") if ":" in item]
    return [(email.strip(), password) for email, password in pairs]


_next_account = itertools.cycle(_accounts("LOAD_ACCOUNTS") or [("", "")])
_state: dict[str, float] = {}


class Employee(HttpUser):
    wait_time = between(5, 15)

    def on_start(self) -> None:
        email, password = next(_next_account)
        with self.client.post(
            "/api/auth/token",
            json={"email": email, "password": password},
            name="sign in",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"sign-in failed: {response.status_code} (set LOAD_ACCOUNTS)")
                self.stop()
                return
            self.client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"

    @task(4)
    def ask_something_new(self) -> None:
        # The number makes it a different question: neither cache may answer it.
        self._ask(f"{random.choice(QUESTIONS)} (case {random.randint(1000, 999999)})")

    @task(1)
    def ask_again(self) -> None:
        self._ask(QUESTIONS[0])

    def _ask(self, question: str) -> None:
        with self.client.post(
            "/api/chat", json={"question": question}, name="answer", catch_response=True
        ) as response:
            if response.status_code != 200:
                response.failure(str(response.status_code))
                return
            body = response.json()
            if body.get("cached"):
                response.request_meta["name"] = "cached answer"
            elif body.get("source_used") == "guardrails":
                response.failure("refused: a guard blocked or could not be reached")


def _cost(environment) -> tuple[float, int] | None:
    """Today's total cost and requests from the admin cost report, if LOAD_ADMIN is set."""
    import requests

    for email, password in _accounts("LOAD_ADMIN")[:1]:
        token = requests.post(
            f"{environment.host}/api/auth/token", json={"email": email, "password": password}, timeout=30
        ).json()["access_token"]
        report = requests.get(
            f"{environment.host}/api/admin/costs?days=1",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        ).json()
        day = report["days"][0] if report["days"] else {"cost_usd": 0.0, "requests": 0}
        return float(day["cost_usd"]), int(day["requests"])
    return None


@events.test_start.add_listener
def _remember_cost(environment, **_):
    before = _cost(environment)
    if before:
        _state["cost"], _state["requests"] = before


@events.quitting.add_listener
def _judge(environment, **_):
    stats = environment.stats

    def count(name: str) -> int:
        entry = stats.entries.get((name, "POST"))
        return entry.num_requests if entry else 0

    def p95(name: str) -> float | None:
        entry = stats.entries.get((name, "POST"))
        return entry.get_response_time_percentile(0.95) / 1000 if entry and entry.num_requests else None

    after = _cost(environment) if "cost" in _state else None
    measured = Measured(
        requests=stats.total.num_requests,
        failures=stats.total.num_failures,
        p95_answer=p95("answer"),
        p95_cached=p95("cached answer"),
        cost_usd=after[0] - _state["cost"] if after else None,
        questions=int(after[1] - _state["requests"]) if after else 0,
        answers=count("answer"),
    )
    limit = float(os.environ.get("LOAD_P95_SECONDS", P95_ANSWER_SECONDS))
    needed = int(os.environ.get("LOAD_MIN_ANSWERS", MIN_UNCACHED_ANSWERS))
    problems = breaches(measured, p95_answer=limit, min_answers=needed)
    print(f"\np95 answer: {measured.p95_answer}  p95 cached: {measured.p95_cached}")
    print(f"cost per question (USD): {measured.cost_per_question}")
    print("SLOs met" if not problems else "SLOs MISSED: " + "; ".join(problems))
    environment.process_exit_code = 1 if problems else 0
