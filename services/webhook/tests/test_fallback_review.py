"""The review a stored fallback job gets inside the consumer (#2260).

The model call, the stored verdict and the publish seam are the borders and
are patched; everything between them is real.
"""
from __future__ import annotations

from unittest.mock import patch

import fallback_review as fr
import private_code
import pytest
from adapters.pg_fallback_job_store import ClaimedJob
from llm_client import Finding, LlmReviewResponse

_PAYLOAD = {
    "payload_version": 2, "install_id": 42, "repo": "acme/widget",
    "pr_number": 7, "head_sha": "deadbeef0000",
    "diff_ref": {"kind": "inline", "hunks": [{"path": "a.py", "body": "@@ -1 +1 @@\n-x\n+y"}]},
}
_FINDING = Finding(path="a.py", line=1, rule="off-by-one", severity="high", message="wrong end")


_FAILED = {"conclusion": "neutral", "findings_count": 0, "degraded_reason": "all_failed"}


def _run(response, *, stored=(_FAILED, _FAILED), published="healed", **payload):
    job = ClaimedJob("42:acme/widget:7:deadbeef0000", 1, 1, {**_PAYLOAD, **payload})
    with (
        patch.object(fr, "review_diff", return_value=response) as review,
        patch.object(fr, "get_check_verdict", side_effect=list(stored)),
        patch("cave_fallback.publish_persona_check", return_value={"result": published}) as publish,
    ):
        try:
            return fr.review_fallback_job(job), review, publish
        except Exception as e:  # noqa: BLE001 - the test reads what was raised
            return e, review, publish


@pytest.mark.parametrize("stored", [_FAILED, None])
def test_a_review_heals_the_errored_verdict_and_is_the_rows_result(stored):
    result, review, publish = _run(
        LlmReviewResponse(kind="reviewed", findings=(_FINDING,), model_name="own-model"),
        stored=(stored, stored),
    )
    assert result["model"] == "own-model"
    assert result["findings"] == [{
        "path": "a.py", "line": 1, "rule": "off-by-one",
        "severity": "high", "message": "wrong end",
    }]
    sent = publish.call_args.kwargs
    assert (sent["installation_id"], sent["owner"], sent["repo"], sent["pr_number"]) == (
        42, "acme", "widget", 7)
    assert sent["head_sha"] == "deadbeef0000"
    assert (sent["conclusion"], sent["findings_count"]) == ("neutral", 1)
    assert "wrong end" in sent["summary"]
    assert [h.path for h in review.call_args.args[0].hunks] == ["a.py"]


def test_the_lane_asks_self_hosted_models_only():
    _, review, _ = _run(LlmReviewResponse(kind="reviewed"))
    assert private_code.private_or_unknown(review.call_args.args[0].pr_context)


@pytest.mark.parametrize("response", [
    LlmReviewResponse(kind="all_failed", error="gateway down"),
    LlmReviewResponse(kind="parse_failed", error="prose"),
    LlmReviewResponse(kind="reviewed", error="partial review: cut short"),
])
def test_no_usable_answer_gives_the_job_back_and_publishes_nothing(response):
    raised, _, publish = _run(response)
    assert isinstance(raised, fr.FallbackReviewFailed)
    publish.assert_not_called()


def test_findings_of_a_partial_review_are_published_as_partial():
    _, _, publish = _run(LlmReviewResponse(
        kind="reviewed", findings=(_FINDING,), error="partial review: cut short"))
    assert "did not read every marking" in publish.call_args.kwargs["summary"]


@pytest.mark.parametrize("verdict", [
    {"conclusion": "success", "findings_count": 0},
    {"conclusion": "neutral", "findings_count": 2},
    {"conclusion": "failure", "findings_count": 1},
    # Stored as "errored" too, but these are reviews, and red ones.
    {"conclusion": "failure", "findings_count": 1, "degraded_reason": "partial_review"},
    {"conclusion": "failure", "findings_count": 1, "degraded_reason": "low_confidence_review"},
    {"conclusion": "neutral", "findings_count": 0, "degraded_reason": "partial_review"},
    # Every model failed, and a check that needs none found something.
    {"conclusion": "failure", "findings_count": 1, "degraded_reason": "all_failed"},
    # A repo that blocks on Elder: red because no model answered.
    {"conclusion": "failure", "findings_count": 0, "degraded_reason": "all_failed"},
], ids=lambda v: f"{v['conclusion']}-{v['findings_count']}-{v.get('degraded_reason', 'full')}")
def test_a_verdict_that_came_meanwhile_is_never_replaced(verdict):
    early, review, publish = _run(LlmReviewResponse(kind="reviewed"), stored=(verdict,))
    assert early == {"skipped": "already_reviewed"}
    review.assert_not_called()
    publish.assert_not_called()

    late, review, publish = _run(
        LlmReviewResponse(kind="reviewed"), stored=(_FAILED, verdict))
    assert late == {"skipped": "already_reviewed"}
    review.assert_called_once()
    publish.assert_not_called()


def test_a_failed_publish_gives_the_job_back():
    raised, _, _ = _run(LlmReviewResponse(kind="reviewed"), published="publish_failed")
    assert isinstance(raised, RuntimeError)


def test_an_unknown_payload_version_is_refused_before_any_review():
    raised, review, _ = _run(LlmReviewResponse(kind="reviewed"), payload_version=3)
    assert isinstance(raised, ValueError)
    review.assert_not_called()
