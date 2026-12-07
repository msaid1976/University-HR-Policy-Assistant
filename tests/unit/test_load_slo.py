"""Stage 12: the load test's pass rules."""

from __future__ import annotations

import pytest

from tests.load.slo import Measured, breaches


def run(**changes):
    values = {"requests": 200, "failures": 0, "p95_answer": 10.0, "p95_cached": 1.0, "answers": 150}
    values |= changes
    return Measured(**values)


def test_a_run_within_the_objectives_passes():
    assert breaches(run()) == []


@pytest.mark.parametrize(
    "changes", [{"failures": 3}, {"p95_answer": 15.1}, {"p95_cached": 2.5}, {"requests": 0}]
)
def test_each_missed_objective_is_reported(changes):
    assert len(breaches(run(**changes))) == 1


@pytest.mark.parametrize("changes", [{"p95_answer": None, "answers": 0}, {"answers": 5}])
def test_a_run_served_from_the_cache_does_not_pass(changes):
    assert any("uncached" in line for line in breaches(run(**changes)))


def test_cost_per_question_needs_a_cost_report():
    assert run().cost_per_question is None
    assert run(cost_usd=1.0, questions=200).cost_per_question == pytest.approx(0.005)
