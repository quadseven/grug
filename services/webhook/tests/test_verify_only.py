"""Findings that only ask the author to verify, ensure or confirm (grug#1749)."""
from __future__ import annotations

from dataclasses import replace

import pytest

from llm_client import FindingJudgement
from personas.code_reviewer.finding_funnel import publish_funnel
from personas.code_reviewer.markings import build_review_result
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.verify_only import (
    is_summary_only, is_verify_only, should_demote_inline,
)

# Fixed fixtures: the verify-only shape, with and without flavor.
VERIFY_ONLY = (
    "Ensure that the timeout is set for this call.",
    "Please verify that the new branch is covered by a test.",
    "Make sure the config key exists in every environment.",
    "Grug see new path. Consider confirming the cache is warmed first.",
    "You may want to double-check that the retry count is right.",
    "Check whether the caller handles an empty list.",
    "Ensure the helper never returns None.",
)

# Look-alikes: the word "ensure" or "verify" with a concrete failure, a
# cited line or a concrete input. None is demoted.
LOOK_ALIKES = (
    "`load` returns None when the file is missing. Ensure the caller handles it.",
    "Ensure the lock is released: on the error path at line 42 it is skipped.",
    "The loop drops the last row. Verify the bound.",
    "Ensure the parser accepts input `a,,b`; it raises IndexError today.",
    "When `count` is 0 the division crashes. Make sure to guard it.",
    "This uses `<` instead of `<=`, so the final page is never read.",
    "Ensure the timeout is set; otherwise this request hangs.",
    "Make sure the key exists, or else the lookup raises KeyError.",
)


def test_a_grug_note_asking_to_confirm_does_not_make_a_finding_verify_only():
    """The refute-outage advisory note ends "confirm by hand"; it is Grug's
    own annotation, not the reviewer's ask."""
    from personas.code_reviewer.judge import _ADVISORY_NOTE

    message = "value may be None here" + _ADVISORY_NOTE.format(confidence=0.92)
    assert not is_verify_only(message)


def test_a_long_run_of_lead_ins_is_matched_in_linear_time():
    import time

    message = "Grug say" + ":\tgrug ask" * 20_000 + "!"
    started = time.monotonic()
    is_verify_only(message)
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("message", VERIFY_ONLY)
def test_a_verify_only_message_is_detected(message):
    assert is_verify_only(message)


@pytest.mark.parametrize("message", LOOK_ALIKES)
def test_a_look_alike_with_evidence_is_not_detected(message):
    assert not is_verify_only(message)


def _finding(message, severity="medium", line=3):
    return Finding(
        file="app.py", line=line, severity=severity,
        rule_name="missing-validation", message=message, suggestion=None,
    )


@pytest.mark.parametrize("severity", ["low", "medium"])
def test_live_feedback_no_improvement_disables_verify_only_demotion(severity):
    assert is_summary_only(VERIFY_ONLY[0], severity)
    assert not should_demote_inline(VERIFY_ONLY[0], severity)


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_high_and_critical_are_never_demoted(severity):
    assert not is_summary_only(VERIFY_ONLY[0], severity)


def test_the_judge_rubric_no_longer_special_cases_verify_only_asks():
    from llm_client import _JUDGE_SYSTEM_PROMPT

    assert "only asks the author to verify, ensure or confirm" not in _JUDGE_SYSTEM_PROMPT


def test_the_review_posts_inline_comment_for_a_verify_only_finding_after_rollback():
    ask = _finding(VERIFY_ONLY[0], "medium", line=3)
    real = _finding(LOOK_ALIKES[0], "medium", line=4)
    blocking = _finding(VERIFY_ONLY[1], "high", line=5)
    evaluation = CodeReviewEvaluation(findings=(ask, real, blocking), conclusion="failure")

    _, posted = build_review_result(evaluation, head_sha="abc123", event="COMMENT")

    assert [f.line for f in posted] == [3, 4, 5]


@pytest.mark.parametrize("rule_name", ["missing-validation", "correctness"])
def test_the_funnel_applies_the_judge_to_a_verify_request_after_rollback(rule_name):
    ask = replace(_finding(VERIFY_ONLY[0]), rule_name=rule_name)
    evaluation = CodeReviewEvaluation(findings=(ask,), conclusion="success")

    result = publish_funnel(
        evaluation, {}, {},
        grade=lambda current: tuple(
            FindingJudgement(i, False, "The finding only asks for verification.", confidence=1.0)
            for i, _ in enumerate(current.findings)
        ),
        verify=lambda current: current,
        falsify=lambda findings, _graded, _verdicts: findings,
    )

    if rule_name == "missing-validation":
        assert result.graded == ()
        assert result.defensive_dropped == 1
    else:
        assert result.graded == (ask,)
        assert result.evaluation.findings == ()
        assert result.suppressed == (ask,)
    _, posted = build_review_result(result.evaluation, head_sha="abc123", event="COMMENT")
    assert posted == ()
