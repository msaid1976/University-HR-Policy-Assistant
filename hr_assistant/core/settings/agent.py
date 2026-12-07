"""The graph, memory, human review, caching, cost, prompts and evaluation."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import NoDecode

from hr_assistant.core.settings.base import BASE_DIR


class AgentSettings(BaseModel):
    """The graph, memory, human review, caching, cost, prompts and evaluation."""

    # ---- Agent graph and conversation memory (Stage 5) -----------------------
    # auto: postgres in production/staging, sqlite in development, memory in test.
    memory_backend: Literal["auto", "memory", "sqlite", "postgres"] = "auto"
    memory_sqlite_path: Path = BASE_DIR / ".data" / "memory.sqlite"
    memory_pool_max_size: int = 5
    # Stored history per thread; older turns are folded into a rolling summary.
    memory_max_history_tokens: int = 1500
    graph_max_rewrites: int = 1  # query rewrites when the evidence is weak
    graph_max_regenerations: int = 1  # regenerations when the answer is not grounded
    # One guard-model call per turn for all retrieved chunks (the deterministic scan always runs).
    context_guard_model_check: bool = True
    # One chat turn's budget for the graph's model calls (guard calls have their own).
    # Worst case: contextualize, route, grade, generate, groundedness and summarize (6),
    # plus 2 per rewrite (rewrite + re-grade) and 2 per regeneration (generate + re-check).
    graph_turn_max_llm_calls: int = 10
    # Reserved per call: prompt size / 4 + max_tokens, reconciled to actual usage afterwards.
    graph_turn_max_tokens: int = 20_000
    # ---- Human-in-the-loop, notifications, feedback (Stage 6) -------------------
    # Off: the graph behaves as in Stage 5 (no answer is held for HR review).
    hitl_enabled: bool = True
    hitl_review_sla_minutes: int = 240  # a review not decided by then is escalated
    hitl_sla_check_seconds: int = 60  # how often overdue reviews are looked for
    hitl_public_base_url: str = "http://127.0.0.1:8080"  # links in notifications
    hitl_notify_email_to: Annotated[list[str], NoDecode] = Field(default_factory=list)
    hitl_notify_email_from: str = "hr-assistant@localhost"
    hitl_webhook_url: SecretStr | None = None  # Slack or Teams incoming webhook
    hitl_webhook_kind: Literal["slack", "teams"] = "slack"
    smtp_host: str = ""  # empty: no email notifications
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = False
    smtp_timeout_seconds: float = 10.0
    ticketing_backend: Literal["none", "servicenow", "jira"] = "none"
    # ---- Caching and cost tracking (Stage 7) ----------------------------------------
    # auto: redis when REDIS_URL is set, else an in-process cache (development and tests).
    cache_backend: Literal["auto", "redis", "memory"] = "auto"
    # Answers: exact (normalised standalone question) and semantic (similar question).
    answer_cache_enabled: bool = True
    answer_cache_ttl_seconds: int = 86_400
    semantic_cache_enabled: bool = True
    semantic_cache_threshold: float = 0.95  # cosine similarity of the two questions
    semantic_cache_collection: str = "hr_answer_cache"  # Qdrant collection (redis backend)
    # Jina embeddings (LangChain CacheBackedEmbeddings over Redis).
    embedding_cache_enabled: bool = True
    embedding_cache_ttl_seconds: int = 604_800
    # Cost per request from the gateway's token usage, per user and per day.
    cost_tracking_enabled: bool = True
    cost_retention_days: int = 90
    # USD per 1M tokens, [input, output], by model. JSON; merged over the built-in table.
    llm_prices: Annotated[dict[str, tuple[float, float]], NoDecode] = Field(default_factory=dict)
    # ---- Prompts, evaluation and monitoring (Stage 8) ------------------------------------
    # The prompt set (hr_assistant/prompts/templates/<version>.yaml). Roll back by setting it back.
    prompt_version: str = "v2"
    # Offline eval (python -m hr_assistant.evaluation): pass thresholds, pacing, case limit.
    eval_min_correctness: float = 0.9
    eval_min_groundedness: float = 0.9
    eval_min_behaviour: float = 1.0  # refusals, routes, citations and HR holds must all be right
    eval_max_p95_seconds: float = 30.0
    eval_case_delay_seconds: float = 65.0  # guard model: 3 requests a minute (B3)
    eval_limit: int | None = None  # run only the first N cases
    # Online eval: the share of live KB answers whose groundedness is judged in the background.
    online_eval_sample_rate: float = 0.05
    online_eval_max_concurrency: int = 2
