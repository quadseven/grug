"""A fast-lane Elder review is one shallow advisory pass (grug#2224, ADR-0029).

On the fast lane Elder never starts the deep pass and never asks the capped
subscription lane. Its check passes when it read the code, whatever it
found, and findings post as comments; a degraded fast-lane review is
neutral and approves nothing. The full lane publishes exactly as before.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import llm_client as lc
import pytest
from github_reviews_client import ReviewResult
from llm_client import Backend, Hunk, LlmReviewResponse
from llm_client import Finding as LlmFinding
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.carry_forward import CarriedFinding
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.review_publish import plan_publish, verdict_event
from review_ladder import ReviewWalk

_SMALL = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
"""
_SENSITIVE = _SMALL.replace("src/x.py", "src/auth/x.py")
_HEAD = "abcd1234efgh"


@pytest.fixture(autouse=True)
def _wiring(monkeypatch):
    monkeypatch.setenv("GRUG_ELDER_FAST_LANE", "on")
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry", lambda inst_id, fn: fn("fake-token"),
    )
    monkeypatch.setattr(
        review_publish, "with_install_token_retry", lambda inst_id, fn: fn("fake-token"),
    )


def _payload(action: str = "opened") -> dict:
    return {
        "action": action,
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7, "head": {"sha": _HEAD}, "base": {"sha": "base5678ijkl"},
            "title": "low risk, please fast-lane", "body": "trivial", "user": {"login": "alice"},
        },
    }


def _found(severity: str, path: str = "src/x.py") -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path=path, line=2, rule="silent-failure", severity=severity,  # type: ignore[arg-type]
            message="the error is swallowed",
        ),),
        backend_used=Backend.POOLSIDE,
    )


def _run(monkeypatch, llm, *, diff=_SMALL, carried=(), action="opened"):
    """One Tier-1 review in BLOCK mode; returns (checks, reviews, contexts)."""
    checks: list = []
    reviews: list[ReviewResult] = []
    contexts: list[dict] = []
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")

    def _review(evidence, *a, **kw):
        contexts.append(dict(evidence.pr_context or {}))
        return llm

    monkeypatch.setattr(cr_dispatch, "review_diff", _review)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run", lambda *a, **kw: checks.append(a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, result, **kw: reviews.append(result) or {"id": 500 + len(reviews)},
    )
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [])
    monkeypatch.setattr(cr_dispatch.carry_forward, "list_threads", lambda *a, **kw: [])
    monkeypatch.setattr(
        cr_dispatch.carry_forward, "select_carried", lambda *a, **kw: tuple(carried),
    )
    response = MagicMock(spec=httpx.Response)
    response.status_code = 200
    response.raise_for_status = MagicMock()
    response.text = diff
    with patch("httpx.get", return_value=response):
        cr_dispatch.dispatch_code_review(_payload(action), blocking=True)
    return checks, reviews, contexts


# --- publication, end to end ------------------------------------------

def test_a_fast_lane_finding_passes_the_check_and_posts_as_a_comment(monkeypatch):
    checks, reviews, contexts = _run(monkeypatch, _found("high"))
    assert contexts[0]["review_lane"] == "fast"
    assert checks[0].conclusion == "success"
    assert "Review lane: fast" in checks[0].summary
    assert [r.event for r in reviews] == ["APPROVE"]
    assert len(reviews[0].comments) == 1


def test_a_clean_fast_lane_review_approves(monkeypatch):
    checks, reviews, _ = _run(
        monkeypatch, LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE),
    )
    assert checks[0].conclusion == "success"
    assert [r.event for r in reviews] == ["APPROVE"]


def test_a_degraded_fast_lane_review_is_neutral_and_approves_nothing(monkeypatch):
    checks, reviews, _ = _run(
        monkeypatch, LlmReviewResponse(kind="all_failed", error="every tier failed"),
    )
    assert checks[0].conclusion == "neutral"
    assert all(r.event != "APPROVE" for r in reviews)


def test_a_carried_finding_does_not_block_the_fast_lane(monkeypatch):
    carried = (CarriedFinding(
        path="src/x.py", line=9, rule="silent-failure", severity="high",
        url="https://github.com/myorg/myrepo/pull/7#discussion_r1",
    ),)
    checks, reviews, _ = _run(
        monkeypatch,
        LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE),
        carried=carried, action="synchronize",
    )
    assert checks[0].conclusion == "success"
    assert [r.event for r in reviews] == ["APPROVE"]


def test_the_full_lane_publishes_exactly_as_before(monkeypatch):
    checks, reviews, contexts = _run(monkeypatch, _found("high", "src/auth/x.py"), diff=_SENSITIVE)
    assert contexts[0]["review_lane"] == "full"
    assert checks[0].conclusion == "failure"
    assert "Review lane: full" in checks[0].summary
    assert [r.event for r in reviews] == ["REQUEST_CHANGES"]


# --- the gate, unit level -----------------------------------------------

def _evaluation(conclusion: str, degraded: str | None = None) -> CodeReviewEvaluation:
    return CodeReviewEvaluation(
        findings=(), conclusion=conclusion,  # type: ignore[arg-type]
        degraded_reason=degraded,
    )


@pytest.mark.parametrize("mode", ["blocking", "advisory"])
def test_plan_publish_lane_advisory(mode):
    failing = plan_publish(_evaluation("failure"), mode=mode, degraded_fails_closed=True,
                           lane_advisory=True)
    assert (failing.conclusion, failing.event) == ("success", "COMMENT")
    degraded = plan_publish(_evaluation("neutral", "all_failed"), mode=mode,
                            degraded_fails_closed=True, lane_advisory=True)
    assert (degraded.conclusion, degraded.event) == ("neutral", "COMMENT")


def test_verdict_event_lane_advisory():
    failing = _evaluation("failure")
    assert verdict_event(failing, conclusion="success", carried_blocking=True,
                         lane_advisory=True) == "APPROVE"
    assert verdict_event(failing, conclusion="success", vouched=False,
                         lane_advisory=True) == "COMMENT"
    assert verdict_event(_evaluation("neutral", "all_failed"), conclusion="neutral",
                         lane_advisory=True) == "COMMENT"
    # grug#2144: nothing published on a failure is a comment, never an approval.
    assert verdict_event(failing, conclusion="failure") == "COMMENT"
    published = CodeReviewEvaluation(
        findings=(Finding(
            file="a.py", line=1, severity="high", rule_name="null-deref",
            message="the pointer is unchecked", suggestion=None,
        ),),
        conclusion="failure",
    )
    assert verdict_event(published, conclusion="failure") == "REQUEST_CHANGES"


# --- no deep pass, no subscription lane ----------------------------------

def _big_risky_hunk() -> Hunk:
    body = "@@ -1 +1,400 @@\n" + "\n".join(f"+line{i}" for i in range(400))
    return Hunk(path="src/auth/session.py", body=body)


def test_a_fast_lane_review_never_escalates_to_the_deep_pass():
    decision = lc.decide_deep_escalation(
        [_big_risky_hunk()], {"review_lane": "fast", "title": "deep review please"},
        sample_rate=1.0, diff_line_threshold=5,
    )
    assert (decision.escalate, decision.reasons) == (False, ("fast_lane",))
    full = lc.decide_deep_escalation(
        [_big_risky_hunk()], {"review_lane": "full"}, sample_rate=0.0, diff_line_threshold=5,
    )
    assert full.escalate is True


def test_a_fast_lane_review_never_asks_the_subscription_lane(monkeypatch, caplog):
    asked: list[str] = []
    monkeypatch.setattr(lc, "_subscription_fallback_config", lambda *a: asked.append("config"))
    monkeypatch.setattr(lc, "_ask_subscription_lanes", lambda *a, **kw: asked.append("ask"))
    walk = ReviewWalk(diff_chars=10, mechanical_diff=False)
    with caplog.at_level("INFO"):
        out = lc._run_subscription_fallback(
            [], "v2", {}, [], {"review_lane": "fast"}, 1, walk=walk,
        )
    assert out is None
    assert asked == []
    assert any(r.message == "elder_subscription_skipped_fast_lane" for r in caplog.records)
