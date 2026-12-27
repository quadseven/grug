"""A billing or quota refusal is the operator's news, never the author's (#818).

The operator reads it in `llm_backend_unusable`, in the alert issue and in the
`elder_could_not_review` log line, which all keep the exact reason. The author
reads the check title, the summary's first line and the board sentence. Those
say that Grug could not review, and nothing about a bill or a spent plan.
"""
from __future__ import annotations

import logging
from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Backend, Hunk, review_diff
from personas.code_reviewer.degraded_gate import (
    alert_operator_could_not_review,
    could_not_review_sentence,
    could_not_review_title,
    degraded_lead_line,
)
from personas.code_reviewer import dispatch, markings
from personas.code_reviewer.outage_advisory import OutageVerdict, advisory_summary
from personas.code_reviewer.persona import CodeReviewEvaluation, evaluate_diff
from review_evidence import assemble_evidence
from review_pipeline import ReviewCoverage

pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_LANE = "http://lane.test/v1/chat/completions"
_CAVE = "http://cave.test/v1/chat/completions"
_BILLING_WORDS = ("402", "subscription", "quota", "credit", "billing", "payment", "limit")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    availability._subscription_daily_calls.clear()
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "subscription")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "50")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS",
        "openrouter,poolside,free-pool,cave-reasoner,opencode-go",
    )
    yield
    availability._subscription_daily_calls.clear()


def _review(lane: httpx.Response, cave: httpx.Response) -> lc.LlmReviewResponse:
    def post(url, **kwargs):
        return lane if url.startswith(_LANE) else cave

    evidence = assemble_evidence(
        [Hunk(path="src/x.py", body="@@ -1 +1 @@\n-old\n+new")],
        pr_context={"repo": "o/r", "pr_number": 1, "repo_private": False},
    )
    with patch.object(httpx, "post", side_effect=post):
        return review_diff(evidence, installation_id=1)


def _unpaid() -> httpx.Response:
    return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})


def _finding() -> httpx.Response:
    content = (
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "lost-error", '
        '"severity": "high", "message": "bug"}]}'
    )
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content, "role": "assistant"}}],
        "model": "cave-model",
    })


def _author_texts(reason: str) -> list[str]:
    return [
        could_not_review_title(reason),
        could_not_review_sentence(reason),
        degraded_lead_line(reason),
    ]


def test_a_402_from_one_tier_leaves_the_author_a_whole_review() -> None:
    resp = _review(lane=_unpaid(), cave=_finding())

    assert resp.kind == "reviewed", resp
    assert resp.backend_used == Backend.CAVE
    assert resp.error == ""
    assert evaluate_diff((), resp).degraded_reason is None


def test_a_402_from_every_tier_names_no_bill_to_the_author() -> None:
    resp = _review(lane=_unpaid(), cave=_unpaid())
    reason = evaluate_diff((), resp).degraded_reason

    assert reason
    for text in _author_texts(reason):
        assert not [w for w in _BILLING_WORDS if w in text.lower()], text


def test_a_spent_plan_is_not_named_to_the_author() -> None:
    title, sentence, lead = _author_texts("subscription_limit_reached")

    assert title == "Grug could not review this pass (model_unavailable) - operator alerted"
    assert "`model_unavailable`" in sentence
    assert lead.startswith("Degraded review (model_unavailable): not a verdict.")


@pytest.mark.parametrize("phase", ["tier1", "deep"])
def test_the_check_title_and_summary_name_no_bill(phase) -> None:
    evaluation = CodeReviewEvaluation(
        findings=(), conclusion="neutral",
        degraded_reason="subscription_limit_reached",
        coverage=ReviewCoverage(
            total_cohorts=1, completed_cohorts=0, failed_cohorts=(1,),
            cohort_labels=("all",), failed_models=("m0 (http_402)", "m1 (http_503)"),
        ),
    )
    title, summary = markings._summary_markdown(evaluation, review_phase=phase)

    for text in (title, summary):
        assert "http_402" not in text
        assert "subscription_limit_reached" not in text
    assert "model_unavailable" in title
    # A cause that is no bill stays readable (grug#1196).
    assert "m1 (http_503)" in summary or phase == "deep"


@pytest.mark.parametrize("flags", [{}, {"deep": True}, {"posted": True}])
def test_the_pending_check_names_no_bill(flags) -> None:
    text = dispatch._rerun_pending_summary(
        "subscription_limit_reached", blocking=True, **flags,
    )

    assert "subscription_limit_reached" not in text
    assert "`model_unavailable`" in text


def test_the_outage_advisory_names_no_bill() -> None:
    verdict = OutageVerdict(True, since=0.0, failed=("m0 (http_402)", "m1 (http_503)"))

    text = advisory_summary(verdict, "body")

    assert "Failed: m0 (model_unavailable); m1 (http_503)." in text


def test_the_operator_still_reads_the_exact_reason(caplog) -> None:
    with caplog.at_level(logging.ERROR):
        alert_operator_could_not_review(
            "subscription_limit_reached", pr="o/r#1", surface="test",
        )

    [record] = [r for r in caplog.records if r.msg == "elder_could_not_review"]
    assert record.reason == "subscription_limit_reached"
