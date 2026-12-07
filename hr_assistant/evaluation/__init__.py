"""Evaluation (Stage 8).

* ``python -m hr_assistant.evaluation``: the offline eval on ``pydantic-evals`` (``runner.py``):
  every case kind in ``data/eval/cases.yaml`` through the real graph, scored by the evaluators in
  ``evaluators.py``, reported to Logfire, exit code 0 only when every threshold is met.
* ``online.py``: a sample of live answers judged for groundedness in the background.
* ``langsmith_baseline.py``: the Stage 5 LangSmith runner, kept for comparisons with the Code A
  baseline (``python -m hr_assistant.evaluation.langsmith_baseline``).
"""

from __future__ import annotations

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.core.settings import Settings


def eval_user(settings: Settings) -> UserProfile:
    """The evaluation's synthetic user (``DEV_USER_*``); access-control cases override attributes."""
    return UserProfile(
        user_id=settings.dev_user_id,
        role=settings.dev_user_role,
        country=settings.dev_user_country,
        department=settings.dev_user_department,
        grade=settings.dev_user_grade,
        employment_type=settings.dev_user_employment_type,
    )
