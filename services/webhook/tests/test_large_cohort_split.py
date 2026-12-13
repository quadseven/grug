"""A large multi-file cohort is split before dispatch, and a partial review re-queues (#1974)."""
from __future__ import annotations

from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Hunk, review_diff
from review_evidence import assemble_evidence
from review_lifecycle import ReviewResult, rerun_pending


@pytest.fixture(autouse=True)
def _cave_only(monkeypatch):
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "80000")
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)


def _big_hunks() -> list[Hunk]:
    return [
        Hunk(path="src/a.py", body="+" + "A_CHANGE " * 3000),
        Hunk(path="src/b.py", body="+" + "B_CHANGE " * 3000),
    ]


def test_a_cohort_over_the_threshold_splits_into_one_file_cohorts() -> None:
    hunks = _big_hunks()
    plan = lc.plan_review(hunks, max_cohort_chars=80_000, max_cohort_paths=5, max_cohorts=10)
    assert len(plan.cohorts) == 1
    assert plan.cohorts[0].diff_chars > lc._LARGE_COHORT_CHAR_THRESHOLD
    split = lc._split_large_cohorts(plan, hunks)
    assert len(split.cohorts) == 2
    assert all(len(c.paths) == 1 for c in split.cohorts)


def test_a_small_cohort_is_left_alone() -> None:
    hunks = [Hunk(path="a.py", body="+a"), Hunk(path="b.py", body="+b")]
    plan = lc.plan_review(hunks, max_cohort_chars=80_000, max_cohort_paths=5, max_cohorts=10)
    assert lc._split_large_cohorts(plan, hunks) is plan


def test_a_large_cohort_review_completes_one_file_per_call() -> None:
    prompts: list[str] = []

    def respond(*_a, **kw):
        prompts.append(str(kw.get("json")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": '{"findings": []}'}}],
                "model": "test-model-id",
            },
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(_big_hunks()), installation_id=2)

    assert out.kind == "reviewed", out.error
    assert out.coverage is not None
    assert out.coverage.reviewed_paths == ("src/a.py", "src/b.py")
    assert len(prompts) == 2
    assert all(("A_CHANGE" in p) != ("B_CHANGE" in p) for p in prompts)


def test_a_partial_review_requeues_while_a_rerun_is_ahead() -> None:
    result = {"result": "skipped", "degraded_reason": "partial_review"}
    assert rerun_pending(1)
    assert ReviewResult.from_dispatch(result, rerun_ahead=True).rerun_scheduled is True


def test_a_partial_review_on_the_last_delivery_is_not_rescheduled() -> None:
    result = {"result": "skipped", "degraded_reason": "partial_review"}
    assert not rerun_pending(99)
    assert ReviewResult.from_dispatch(result, rerun_ahead=False).rerun_scheduled is False
