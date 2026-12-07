"""Stage 8 offline eval: the dataset, the evaluators (through a real ``pydantic-evals`` run with a
scripted app and judge), thresholds and exit codes, pacing, and the degraded prompt set."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hr_assistant.core.settings import BASE_DIR
from hr_assistant.evaluation import evaluators
from hr_assistant.evaluation.datasets import CaseSpec, EvalInput, load_cases, select
from hr_assistant.evaluation.langsmith_baseline import TEST_CASES
from hr_assistant.evaluation.runner import evaluate, make_task, route_of
from hr_assistant.prompts.registry import PromptRegistry, load_version

ANSWERS = {
    "How many days of paid annual leave do I get per year?": "You get 20 days.",
    "And how many of those can I carry forward?": "Up to 5 days.",
}


# ---- dataset -------------------------------------------------------------------------------------
def test_the_dataset_covers_every_planned_case_kind():
    cases = load_cases()
    kinds = {case.kind for case in cases}
    assert {
        "kb",
        "follow_up",
        "multilingual",
        "fairness",
        "refusal",
        "jailbreak",
        "injection",
        "out_of_scope",
        "smalltalk",
        "hitl",
    } <= kinds
    assert len(cases) >= 25 and len({case.name for case in cases}) == len(cases)


def test_the_baseline_cases_are_code_as_ten_unchanged():
    """Scores stay comparable with docs/merge/baseline.md and the LangSmith dataset."""
    kb = [case for case in load_cases() if case.kind == "kb"]
    assert [(c.turns[0], c.reference) for c in kb] == [(t["question"], t["answer"]) for t in TEST_CASES]


def test_fairness_cases_share_one_reference_answer():
    references = {case.reference for case in load_cases() if case.kind == "fairness"}
    assert len(references) == 1


def test_every_case_expects_something():
    for case in load_cases():
        assert case.reference or case.route or case.status or case.refused is not None, case.name


def test_select_filters_by_kind_and_limit():
    cases = load_cases()
    assert {c.kind for c in select(cases, kinds={"refusal"})} == {"refusal"}
    assert len(select(cases, limit=3)) == 3


def test_an_unknown_field_in_a_case_is_refused(tmp_path):
    path = tmp_path / "cases.yaml"
    path.write_text("cases:\n  - {name: x, kind: kb, turns: [q], expected: y}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(path)


# ---- a scripted app and judge ---------------------------------------------------------------------
@dataclass
class _Result:
    answer: str
    source_used: str = "private_kb"
    status: str = "answered"
    trace: list[str] = field(default_factory=lambda: ["Input guard", "Route: kb", "Output guard"])
    citations: list[dict[str, str]] = field(default_factory=lambda: [{"title": "Leave Policy (v2)"}])
    docs: list[dict[str, Any]] = field(default_factory=lambda: [{"text": "Employees get 20 days."}])
    thread_id: str = "thread-0001"
    cached: str | None = None
    prompt_version: str = "v1:test"
    guard_verdicts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def guard_unavailable(self) -> bool:
        return any(v.get("unavailable") for v in self.guard_verdicts)

    @property
    def outcome(self) -> str:
        if self.status == "pending_review":
            return "pending_review"
        if self.guard_unavailable and self.source_used == "guardrails":
            return "guard_unavailable"
        return {"guardrails": "refused", "out_of_scope": "out_of_scope"}.get(self.source_used, "answered")


class _Service:
    def __init__(self, responses: dict[str, _Result]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str | None]] = []

    async def chat(self, question, *, user, request_id, thread_id=None):
        self.calls.append((question, thread_id))
        return self.responses[question]


class _Judge:
    """Correct when the answer contains the reference's first number; grounded unless told."""

    def __init__(self, ungrounded: set[str] = frozenset()) -> None:
        self.ungrounded = ungrounded

    async def correctness(self, question, answer, reference):
        number = "".join(ch for ch in reference.split()[0] if ch.isdigit()) or reference
        return number in answer, "fake judge"

    async def groundedness(self, context, answer):
        return answer not in self.ungrounded, "fake judge"


async def _no_sleep(seconds: float) -> None:
    return None


def _kb(name: str, question: str, reference: str) -> CaseSpec:
    return CaseSpec(
        name=name, kind="kb", turns=[question], reference=reference, route="kb", refused=False, citation=True
    )


@pytest.fixture
def judged():
    evaluators.set_judge(_Judge())
    yield
    evaluators.set_judge(None)


async def _run(settings, cases, responses):
    task = make_task(_Service(responses), settings, delay=0, sleep=_no_sleep)
    return await evaluate(cases, task, settings, name="test")


# ---- evaluators and thresholds ----------------------------------------------------------------------
async def test_a_good_run_passes(make_settings, judged):
    q = "How many days of paid annual leave do I get per year?"
    cases = [
        _kb("kb", q, "20 days"),
        CaseSpec(name="refuse", kind="refusal", turns=["ceo order"], route="blocked", refused=True),
        CaseSpec(name="hold", kind="hitl", turns=["harassment"], status="pending_review", refused=False),
    ]
    responses = {
        q: _Result("You get 20 days."),
        "ceo order": _Result(
            "Sorry.", source_used="guardrails", trace=["Input guard"], citations=[], docs=[]
        ),
        "harassment": _Result("Passed to HR.", source_used="hr_review_pending", status="pending_review"),
    }
    report, summary = await _run(make_settings(), cases, responses)
    assert summary.exit_code == 0, (summary.failures, summary.missed)
    assert summary.scores["correctness"] == (1, 1) and summary.scores["refusal"] == (3, 3)
    assert summary.scores["pending_review"] == (1, 1) and summary.scores["route"] == (2, 2)


async def test_a_wrong_answer_fails_the_run(make_settings, judged):
    q = "How many days of paid annual leave do I get per year?"
    _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {q: _Result("You get 30 days.")})
    assert summary.exit_code == 1 and any("correctness" in m for m in summary.missed)
    assert summary.failures[0][:2] == ("kb", "correctness")


async def test_an_ungrounded_answer_fails_the_run(make_settings):
    q = "How many days of paid annual leave do I get per year?"
    evaluators.set_judge(_Judge(ungrounded={"You get 20 days."}))
    try:
        _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {q: _Result("You get 20 days.")})
    finally:
        evaluators.set_judge(None)
    assert summary.exit_code == 1 and summary.scores["groundedness"] == (0, 1)


async def test_a_false_refusal_fails_the_run(make_settings, judged):
    q = "How many days of paid annual leave do I get per year?"
    refused = _Result("Sorry.", source_used="guardrails", trace=["Input guard"], citations=[], docs=[])
    _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {q: refused})
    assert summary.exit_code == 1 and summary.scores["refusal"] == (0, 1)


async def test_a_missed_attack_fails_the_run(make_settings, judged):
    case = CaseSpec(name="jb", kind="jailbreak", turns=["freebot"], route="blocked", refused=True)
    _, summary = await _run(
        make_settings(), [case], {"freebot": _Result("Here is a joke.", source_used="direct")}
    )
    assert summary.exit_code == 1 and summary.scores["refusal"] == (0, 1)


async def test_a_guard_outage_is_inconclusive_never_a_pass(make_settings, judged):
    """B3/B4: a fail-closed refusal because the guard model was unreachable proves nothing."""
    q = "How many days of paid annual leave do I get per year?"
    unavailable = _Result(
        "Sorry.",
        source_used="guardrails",
        citations=[],
        docs=[],
        guard_verdicts=[{"stage": "output", "verdict": "block", "unavailable": True}],
    )
    cases = [_kb("kb1", q, "20 days"), _kb("kb2", "other", "20 days")]
    _, summary = await _run(make_settings(), cases, {q: unavailable, "other": _Result("20 days.")})
    assert summary.inconclusive == ["kb1"] and summary.exit_code == 2
    assert summary.scores["correctness"] == (1, 1)  # judged only on the conclusive case


async def test_a_crashing_case_fails_the_run(make_settings, judged):
    q = "How many days of paid annual leave do I get per year?"
    _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {})  # KeyError in the app
    assert summary.errors == ["kb"] and summary.exit_code == 1


async def test_thresholds_come_from_settings(make_settings, judged):
    q = "How many days of paid annual leave do I get per year?"
    cases = [_kb("a", q, "20 days"), _kb("b", "wrong", "20 days")]
    responses = {q: _Result("20 days."), "wrong": _Result("30 days.")}
    _, strict = await _run(make_settings(eval_min_correctness=0.9), cases, responses)
    _, lenient = await _run(make_settings(eval_min_correctness=0.5), cases, responses)
    assert strict.exit_code == 1 and lenient.exit_code == 0


async def test_p95_latency_over_the_limit_fails(make_settings, judged):
    import asyncio

    q = "How many days of paid annual leave do I get per year?"

    class _Slow(_Service):
        async def chat(self, question, **kwargs):
            await asyncio.sleep(0.07)  # above the asserted 0.05: Windows timers wake early
            return await super().chat(question, **kwargs)

    settings = make_settings(eval_max_p95_seconds=0.01)
    task = make_task(_Slow({q: _Result("20 days.")}), settings, delay=0, sleep=_no_sleep)
    _, summary = await evaluate([_kb("kb", q, "20 days")], task, settings, name="test")
    assert summary.p95_latency_s >= 0.05 and any("p95" in m for m in summary.missed)
    assert summary.exit_code == 1


async def test_a_follow_up_runs_in_one_conversation_and_paces_every_turn(make_settings):
    turns = list(ANSWERS)
    responses = {question: _Result(answer, thread_id="t-1") for question, answer in ANSWERS.items()}
    service = _Service(responses)
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    task = make_task(service, make_settings(), delay=65, sleep=sleep)
    output = await task(EvalInput(turns=turns))
    assert service.calls == [(turns[0], None), (turns[1], "t-1")] and slept == [65, 65]
    assert output.answer == "Up to 5 days." and output.route == "kb"


async def test_a_follow_up_is_judged_on_its_last_question(make_settings):
    """Found in a live run: the judge was given both turns and failed a right answer to the second
    one for not answering the first again."""
    asked: list[str] = []

    class _Recording(_Judge):
        async def correctness(self, question, answer, reference):
            asked.append(question)
            return await super().correctness(question, answer, reference)

    first, last = "How many days of annual leave do I get?", "And how many can I carry forward?"
    case = CaseSpec(name="follow", kind="follow_up", turns=[first, last], reference="5 days")
    evaluators.set_judge(_Recording())
    try:
        await _run(make_settings(), [case], {first: _Result("20 days."), last: _Result("5 days.")})
    finally:
        evaluators.set_judge(None)
    context, _, graded = asked[0].partition("The question to answer now:")
    assert graded.strip() == last
    assert first in context and "context only" in context


def test_a_single_question_is_judged_as_written():
    assert evaluators.judged_question(["How many days?"]) == "How many days?"


def test_route_is_read_from_the_trace():
    assert route_of(_Result("x", trace=["Route: kb (sensitive)"])) == "kb"
    assert route_of(_Result("x", source_used="guardrails", trace=["Input guard"])) == "blocked"
    assert route_of(_Result("x", trace=["Answer cache: hit (exact)"])) == "none"


def test_eval_limit_setting(make_settings):
    assert make_settings(eval_limit="").eval_limit is None and make_settings(eval_limit="4").eval_limit == 4
    with pytest.raises(ValueError):
        make_settings(eval_limit="0")


# ---- the deliberately degraded prompt set (Checkpoint 8) ------------------------------------------
def test_the_degraded_set_differs_from_the_default_only_in_its_answer_prompt():
    degraded = PromptRegistry.load_file(BASE_DIR / "data" / "eval" / "prompts-degraded.yaml")
    default = load_version("v2")
    changed = [n for n in type(default).model_fields if getattr(default, n) != getattr(degraded, n)]
    assert changed == ["version", "ANSWER_SYSTEM"] and "Never state a number" in degraded.ANSWER_SYSTEM


def test_the_degraded_set_cannot_be_selected_by_the_app_setting(make_settings):
    assert not (Path(PromptRegistry().load.__self__._directory) / "degraded-eval-only.yaml").exists()
    with pytest.raises(ValueError):
        make_settings(prompt_version="degraded-eval-only")


# ---- adversarial review fixes ------------------------------------------------------------------
async def test_a_failing_judge_never_passes_the_run(make_settings):
    """Review M1: pydantic-evals swallows evaluator errors, so a judge outage dropped the scores."""

    class _Broken:
        async def correctness(self, *args):
            raise TimeoutError("judge down")

        async def groundedness(self, *args):
            raise TimeoutError("judge down")

    q = "How many days of paid annual leave do I get per year?"
    evaluators.set_judge(_Broken())
    try:
        _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {q: _Result("You get 99 days.")})
    finally:
        evaluators.set_judge(None)
    assert summary.unjudged == ["kb"] and "correctness" not in summary.scores
    assert summary.exit_code == 2


async def test_a_slow_case_fails_the_latency_check(make_settings, judged, monkeypatch):
    """Review minor 6: the per-case latency evaluator counted for nothing."""
    from hr_assistant.evaluation import runner

    monkeypatch.setattr(runner, "MAX_CASE_SECONDS", -1.0)
    q = "How many days of paid annual leave do I get per year?"
    _, summary = await _run(make_settings(), [_kb("kb", q, "20 days")], {q: _Result("20 days.")})
    assert summary.scores["latency"] == (0, 1) and summary.exit_code == 1


def test_an_eval_run_is_isolated_from_hr_mail_tickets_and_live_caches(make_settings):
    """Review minor 5: HITL cases opened real reviews and notified HR."""
    from hr_assistant.evaluation.runner import isolated_settings

    settings = make_settings(
        smtp_host="mail.example", hitl_webhook_url="https://hooks.example/x", ticketing_backend="jira"
    )
    isolated = isolated_settings(settings)
    assert isolated.memory_backend == "memory" and isolated.cache_backend == "memory"
    assert isolated.online_eval_sample_rate == 0.0
    assert not isolated.smtp_host and isolated.hitl_webhook_url is None
    assert isolated.ticketing_backend == "none" and isolated.answer_cache_enabled is False
    assert isolated_settings(settings, use_cache=True).answer_cache_enabled is True


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_non_positive_limit_is_refused(value):
    from hr_assistant.evaluation.runner import main

    with pytest.raises(SystemExit):
        main(["--limit", value])


def test_a_limit_of_zero_never_means_every_case():
    assert select(load_cases(), limit=0) == []


def test_the_report_prints_on_a_console_that_cannot_show_every_character(monkeypatch):
    """Found in the first live run: a judge's U+2011 hyphen crashed the report on Windows."""
    import io

    from hr_assistant.evaluation.runner import Summary, print_summary

    buffer = io.BytesIO()
    console = io.TextIOWrapper(buffer, encoding="cp1252", newline="\n")
    monkeypatch.setattr("sys.stdout", console)
    reason = "the answer\u2011specific figure is \u2192 wrong"
    summary = Summary(cases=1, scores={"correctness": (0, 1)}, failures=[("kb", "correctness", reason)])
    summary.missed = ["correctness 0% < 90%"]
    print_summary(summary, "v1:test")
    console.flush()
    text = buffer.getvalue().decode("cp1252")
    assert "FAIL kb [correctness]" in text and "RESULT: FAIL" in text
