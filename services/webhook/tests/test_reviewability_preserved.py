"""Regression tests: reviewability_blocking/note must survive finding-funnel and evaluation transforms."""
from __future__ import annotations

from personas.code_reviewer.finding_funnel import filter_findings
from personas.code_reviewer.persona import (
    CodeReviewEvaluation,
    Finding,
    with_degradation,
    with_extra_findings,
    with_findings,
)

_NOTE = "PR exceeds reviewability threshold (too many generated/unreviewable changes)."


def _blocked_eval() -> CodeReviewEvaluation:
    return CodeReviewEvaluation(
        findings=(),
        conclusion="failure",
        reviewability_note=_NOTE,
        reviewability_blocking=True,
    )


def test_filter_findings_preserves_reviewability_blocking() -> None:
    filtered = filter_findings(_blocked_eval(), file_contents={}, pr_context={})
    ev = filtered.evaluation

    assert ev.reviewability_blocking is True
    assert ev.reviewability_note == _NOTE
    assert ev.conclusion == "failure"
    assert ev.passed is False


def test_with_findings_preserves_reviewability_blocking() -> None:
    ev = with_findings(_blocked_eval(), ())

    assert ev.reviewability_blocking is True
    assert ev.reviewability_note == _NOTE
    assert ev.conclusion == "failure"


def test_with_extra_findings_preserves_reviewability_blocking() -> None:
    advisory = Finding(
        file="src/app.py",
        line=10,
        severity="low",
        rule_name="minor-style",
        message="minor note",
        suggestion="",
    )
    ev = with_extra_findings(_blocked_eval(), (advisory,))

    assert ev.reviewability_blocking is True
    assert ev.reviewability_note == _NOTE
    assert ev.conclusion == "failure"


def test_with_degradation_preserves_reviewability_blocking() -> None:
    other = CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="partial_review",
    )
    ev = with_degradation(_blocked_eval(), other)

    assert ev.reviewability_blocking is True
    assert ev.reviewability_note == _NOTE
    assert ev.conclusion == "failure"
    assert ev.degraded_reason == "partial_review"
