"""Tests for the LLM client abstraction."""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import sys
import types
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest

import llm_client as lc
import review_evidence as ev
from llm_client import Backend, Finding, Hunk, LlmReviewResponse, review_diff
from personas.code_reviewer.persona import evaluate_diff
from review_pipeline import ReviewCohort, ReviewPlan
from review_evidence import assemble_evidence
import model_availability as availability
import provider_wire
import review_ladder

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")


@pytest.fixture(autouse=True)
def _patch_keys(monkeypatch):
    """Avoid the real SSM round-trip and point review at the owned Cave.

    Review now runs the owned ensemble (coder + reasoner) via the spark-gateway;
    tests set GRUG_CAVE_GATEWAY_URL so _cave_review_config resolves. The SaaS key
    patches stay for the judge/select_backend paths that still use them."""
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    # Module-level breaker state must not leak between tests.
    # Retired names stand in as chain tiers here; test_opencode_go_return.py
    # covers the real data-terms gate.
    monkeypatch.setattr(
        availability, "_OPENCODE_GO_PRIVATE_SAFE_MODELS",
        availability._OPENCODE_GO_PRIVATE_SAFE_MODELS
        | {"space-bunny-free", "longcat-2.5-preview-free", "mimo-v2.5", "gpt-5.6-luna"},
    )
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0, raising=False)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.delenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("GRUG_CLOUD_FREE_TIER_MODEL", raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    # Fast = single (coder) arm; the deep tests below opt into both arms so a
    # second backend call cannot make every transport fixture run two reviews.
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    # The chain-mechanics tests below (bench, consensus, fallback order) use a
    # fixed free primary named "space-bunny-free", so they do not churn when
    # the production default model changes (it changed on 2026-10-08 when that
    # model's free promotion ended; test_the_default_primary_is_the_free_longcat
    # pins the real default).
    monkeypatch.setattr(lc, "_OPENCODE_GO_MODEL", "space-bunny-free")
    monkeypatch.setitem(
        lc._BACKEND_CONFIGS, Backend.OPENCODE_GO,
        replace(
            lc._BACKEND_CONFIGS[Backend.OPENCODE_GO],
            model="space-bunny-free",
            extra_body=lc._opencode_go_extra_body("space-bunny-free", "chat"),
        ),
    )


def _hunk(path="src/x.py", body="@@ -1 +1 @@\n-foo\n+bar") -> Hunk:
    return Hunk(path=path, body=body)


def _large_hunk(path="src/x.py") -> Hunk:
    """A diff past `_DEGENERATE_MIN_DIFF_CHARS`, where a short empty answer
    is still untrusted (grug#1642)."""
    return Hunk(path=path, body="@@ -1 +1 @@\n+" + "y" * review_ladder._DEGENERATE_MIN_DIFF_CHARS)


def _one_ladder_walk(hunks: list[Hunk], installation_id: int) -> LlmReviewResponse:
    """One walk down the model ladder, without review_diff's chunk retry.

    grug#1196: review_diff retries a failed chunk once, starting at the next
    model the first walk did not reach. Tests that pin what ONE walk does
    (where it stops, what it attributes) call this instead."""
    return lc._review_diff_dispatch(
        assemble_evidence(hunks), installation_id, "caveman", None,
    )


def _openai_json_response(findings_json: str) -> dict:
    """OpenAI-compatible chat completion shape both backends return."""
    return {
        "choices": [
            {"message": {"content": findings_json, "role": "assistant"}},
        ],
        "model": "test-model-id",
    }


def test_round_robin_even_installation_picks_poolside() -> None:
    """installation_id % 2 == 0 → Poolside backend."""
    assert lc.select_backend(installation_id=2) == Backend.POOLSIDE
    assert lc.select_backend(installation_id=42) == Backend.POOLSIDE


def test_round_robin_odd_installation_picks_openrouter() -> None:
    assert lc.select_backend(installation_id=1) == Backend.OPENROUTER
    assert lc.select_backend(installation_id=43) == Backend.OPENROUTER


def test_empty_hunks_returns_no_diff_kind_without_llm_call() -> None:
    """Cheap short-circuit — don't burn LLM quota on empty diffs.
    Distinct `kind="no_diff"` so the caller can distinguish from
    `all_failed` (also has empty findings)."""
    with patch.object(httpx, "post") as mock_post:
        out = review_diff(assemble_evidence([]), installation_id=1)
    assert out.kind == "no_diff"
    assert out.findings == ()
    assert out.backend_used is None
    mock_post.assert_not_called()


@pytest.mark.parametrize(
    "policy",
    ["warn", "block", "ignore"],
)
def test_review_diff_carries_policy_and_evidence_to_author(monkeypatch, policy):
    hunks = [
        _hunk("src/a.py", "+def a():\n+    return 1"),
        _hunk("infra/main.tf", '+resource "x" {}'),
        _hunk("docs/readme.md", "+# notes"),
    ]
    monkeypatch.setenv("GRUG_REVIEWABILITY_POLICY", policy)
    monkeypatch.setattr(lc._Tier1Review, "run_whole_diff", lambda self, plan: LlmReviewResponse(kind="reviewed"))
    monkeypatch.setattr(lc._Tier1Review, "run_staged", lambda self, plan: LlmReviewResponse(kind="reviewed"))

    response = review_diff(assemble_evidence(hunks), installation_id=1)

    if policy == "ignore":
        assert response.reviewability_note == ""
    else:
        assert "cohesion" in response.reviewability_note
        assert "Evidence:" in response.reviewability_note
        assert response.reviewability_blocking is (policy == "block")


def test_review_diff_via_cave_coder_returns_structured_response() -> None:
    findings_json = (
        '{"findings": [{"path": "src/x.py", "line": 1, '
        '"rule": "secret-in-log", "severity": "high", '
        '"message": "API key in log"}]}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=2)

    assert isinstance(out, LlmReviewResponse)
    assert out.kind == "reviewed"
    # Fast mode returns after the first (coder) arm of the owned ensemble.
    assert out.backend_used == Backend.CAVE
    assert out.model_name == "test-model-id"
    assert len(out.findings) == 1
    assert isinstance(out.findings[0], Finding)
    assert out.findings[0].rule == "secret-in-log"
    assert out.findings[0].severity == "high"


def test_review_diff_empty_findings_returns_reviewed() -> None:
    findings_json = '{"findings": []}'
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert out.findings == ()


def test_large_review_runs_bounded_cohorts_and_merges_findings(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    annotate_calls = _capture_llmobs(monkeypatch)
    hunks = [
        _hunk("src/x.py", "@@ -1 +1 @@\n+SRC_CHANGE\n" + "s" * 4100),
        _hunk("tests/test_x.py", "@@ -1 +1 @@\n+TEST_CHANGE\n" + "t" * 4100),
    ]
    prompts: list[str] = []

    def respond(_url, **kwargs) -> httpx.Response:
        prompt = kwargs["json"]["messages"][1]["content"]
        prompts.append(prompt)
        if "SRC_CHANGE" in prompt:
            finding = (
                '{"path":"src/x.py","line":1,"rule":"src-bug",'
                '"severity":"high","message":"source bug"}'
            )
        else:
            finding = (
                '{"path":"tests/test_x.py","line":1,"rule":"test-bug",'
                '"severity":"medium","message":"test bug"}'
            )
        return httpx.Response(
            200,
            json=_openai_json_response(f'{{"findings":[{finding}]}}'),
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(
            assemble_evidence(hunks, file_contents={
                "src/x.py": "SOURCE_FULL_FILE",
                "tests/test_x.py": "TEST_FULL_FILE",
            }),
            installation_id=2,
        )

    assert out.kind == "reviewed"
    assert {finding.rule for finding in out.findings} == {"src-bug", "test-bug"}
    assert len(prompts) == 2
    assert all("### REVIEW MAP" in prompt for prompt in prompts)
    source_prompt = next(prompt for prompt in prompts if "SRC_CHANGE" in prompt)
    test_prompt = next(prompt for prompt in prompts if "TEST_CHANGE" in prompt)
    assert "TEST_CHANGE" not in source_prompt
    assert "TEST_FULL_FILE" not in source_prompt
    assert "SRC_CHANGE" not in test_prompt
    assert "SOURCE_FULL_FILE" not in test_prompt
    assert {
        (
            call["tags"]["review_phase"],
            call["tags"]["cohort_index"],
            call["tags"]["cohort_count"],
        )
        for call in annotate_calls
    } == {("tier1", "1", "2"), ("tier1", "2", "2")}


def test_large_review_keeps_success_when_one_cohort_is_unparseable(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    hunks = [
        _hunk("src/x.py", "@@ -1 +1 @@\n+SRC_CHANGE\n" + "s" * 4100),
        _hunk("tests/test_x.py", "@@ -1 +1 @@\n+TEST_CHANGE\n" + "t" * 4100),
    ]

    def respond(_url, **kwargs) -> httpx.Response:
        prompt = kwargs["json"]["messages"][1]["content"]
        if "SRC_CHANGE" in prompt:
            return httpx.Response(200, json=_openai_json_response("not json"))
        return httpx.Response(
            200,
            json=_openai_json_response(
                '{"findings":[{"path":"tests/test_x.py","line":1,'
                '"rule":"test-bug","severity":"medium",'
                '"message":"test bug"}]}'
            ),
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert out.kind == "reviewed"
    assert [finding.rule for finding in out.findings] == ["test-bug"]
    # cohort_risk_key orders larger diffs first: tests/test_x.py (4125 chars)
    # runs as cohort 1 and src/x.py (4124 chars, unparseable) as cohort 2.
    assert out.error == "partial review: cohorts [2] failed"
    assert out.coverage is not None
    assert out.coverage.total_cohorts == 2
    assert out.coverage.completed_cohorts == 1
    assert out.coverage.failed_cohorts == (2,)
    assert out.coverage.complete is False


def test_staged_scheduler_runs_one_cohort_at_a_time() -> None:
    active = 0
    max_active = 0
    order: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        order.append(index)
        active -= 1
        return LlmReviewResponse(kind="all_failed", error=str(index))

    responses = lc._run_staged_cohorts(
        cohort_count=3,
        run_cohort=run,
        budget_seconds=700,
        reserve_seconds=100,
        cancel_event=None,
        # Isolate scheduling from retry - retry has its own tests below.
        max_attempts=1,
    )

    assert order == [0, 1, 2]
    assert max_active == 1
    assert len(responses) == 3


def test_staged_scheduler_marks_unstarted_cohorts_partial_when_budget_is_low() -> None:
    times = iter((0.0, 650.0))
    ran: list[int] = []

    responses = lc._run_staged_cohorts(
        cohort_count=3,
        run_cohort=lambda index: (
            ran.append(index)
            or LlmReviewResponse(kind="reviewed", backend_used=Backend.CAVE,
                                 model_name="coder")
        ),
        budget_seconds=700,
        reserve_seconds=100,
        cancel_event=None,
        clock=lambda: next(times),
    )

    assert ran == [0]
    assert len(responses) == 3
    assert responses[1].kind == "all_failed"
    assert responses[1].error == "cohort skipped: staged review budget exhausted"
    assert responses[2].error == "cohort skipped: staged review budget exhausted"


# --- #813/#707: cohorts dropped by max_cohorts BEFORE any of them ran ------
#
# `_run_staged_cohorts` (above) synthesizes explicit `all_failed` responses
# for cohorts skipped mid-run, so they correctly become `failed_indexes`.
# But `max_cohorts` truncation happens earlier, inside `plan_review` itself
# - those cohorts never reach `_run_staged_cohorts` at all, so they were
# invisible to `_merge_cohort_responses` until `ReviewPlan.total_cohorts_
# planned` existed to carry the true count through.


def _plan_cohort(label: str) -> ReviewCohort:
    return ReviewCohort(
        label=label, hunk_indexes=(0,), paths=(f"{label}.py",),
        diff_chars=10, oversized=False, layers=("implementation",),
    )


def test_merge_cohort_responses_flags_a_truncated_plan_as_partial() -> None:
    """2 cohorts ran and both succeeded, but the plan was for 5 - 3 were
    dropped by `max_cohorts` before they ever ran. Must still read as a
    partial review: MUST fail on main (error=="", coverage.complete==True)
    and pass after the fix."""
    plan = ReviewPlan(
        cohorts=(_plan_cohort("a"), _plan_cohort("b")),
        total_diff_chars=100,
        total_cohorts_planned=5,
    )
    responses = [
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            model_name="m",
        ),
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            model_name="m",
        ),
    ]

    merged = lc._merge_cohort_responses(responses, 1, None, plan)

    assert merged.kind == "reviewed"
    assert merged.error.startswith("partial review:"), (
        f"error={merged.error!r} - a truncated plan must read as partial"
    )
    assert "dropped before running" in merged.error
    assert merged.coverage is not None
    assert merged.coverage.total_cohorts == 5
    assert merged.coverage.complete is False
    assert merged.coverage.fraction == 2 / 5


def test_merge_cohort_responses_stays_clean_when_the_plan_was_not_truncated() -> None:
    plan = ReviewPlan(cohorts=(_plan_cohort("a"),), total_diff_chars=10)
    responses = [
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            model_name="m",
        ),
    ]

    merged = lc._merge_cohort_responses(responses, 1, None, plan)

    assert merged.error == ""
    assert merged.coverage.complete is True
    assert merged.coverage.fraction == 1.0


def test_merge_cohort_responses_flags_a_truncated_cohort_as_partial() -> None:
    """grug#851: a cohort whose OWN generation hit the token cap
    (`_review_reasoner_diff_once` sets `error="partial review: ..."` via
    `_truncation_error`) still counts as `successful` for merge purposes -
    its findings are real, diff-anchored evidence - but the merge must not
    silently drop that on the floor and report a clean `error==""` just
    because every cohort technically "succeeded"."""
    plan = ReviewPlan(cohorts=(_plan_cohort("a"), _plan_cohort("b")), total_diff_chars=10)
    responses = [
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.CAVE_REASONER,
            model_name="m",
            error="partial review: cave-reasoner hit the generation token "
            "cap before finishing (finish_reason=length)",
        ),
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.CAVE_REASONER,
            model_name="m",
        ),
    ]

    merged = lc._merge_cohort_responses(responses, 1, None, plan)

    assert merged.kind == "reviewed"
    assert merged.error.startswith("partial review:"), (
        f"error={merged.error!r} - a truncated cohort must read as partial"
    )
    assert "token cap" in merged.error
    assert merged.coverage.complete is True  # both cohorts RAN and parsed


# --- cohort retry -----------------------------------------------------------
#
# A cohort used to get exactly one attempt: `responses.append(run_cohort(i))`.
# A transient backend blip or one unparseable completion was therefore
# permanent, and permanently poisoned the whole check via `partial_review`.


def _steady_clock(values):
    """Clock that yields `values` then holds the last one.

    A bare `iter(...)` raises StopIteration the moment the code under test
    reads the clock one more time than the test author predicted, which turns
    a behavior change into an unrelated-looking crash."""
    state = list(values)

    def now() -> float:
        return state.pop(0) if len(state) > 1 else state[0]

    return now


def test_transient_cohort_failure_is_retried_and_can_succeed() -> None:
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        if len(attempts) == 1:
            return LlmReviewResponse(kind="all_failed", error="backend blip")
        return LlmReviewResponse(
            kind="reviewed", backend_used=Backend.CAVE, model_name="coder",
        )

    responses = lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
    )

    assert attempts == [0, 0]
    assert responses[0].kind == "reviewed"


def test_cohort_retry_is_bounded_to_one_extra_attempt() -> None:
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        return LlmReviewResponse(kind="all_failed", error="still down")

    responses = lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
    )

    assert attempts == [0, 0]
    assert responses[0].kind == "all_failed"


def test_parse_failure_is_retried() -> None:
    """An unparseable completion is a re-roll candidate, not a verdict."""
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        return LlmReviewResponse(kind="parse_failed", error="bad json")

    lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
    )

    assert attempts == [0, 0]


def test_empty_cohort_is_not_retried() -> None:
    """`no_diff` is deterministic - re-asking cannot change the answer."""
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        return LlmReviewResponse(kind="no_diff")

    lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
    )

    assert attempts == [0]


def test_oversized_refusal_is_not_retried() -> None:
    """The refusal never called a model and depends only on the hunk size,
    so a second attempt burns budget to reach the identical answer."""
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        return lc._oversized_cohort_failure(
            lc.ReviewCohort(
                label="generated", hunk_indexes=(0,), paths=("big.json",),
                diff_chars=1_000_000, oversized=True, layers=("implementation",),
            ),
            phase="tier1", index=1, count=1, installation_id=1, pr_context=None,
        )

    lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
    )

    assert attempts == [0]


def test_retry_is_skipped_when_the_budget_cannot_afford_it() -> None:
    """A retry must not eat the time the remaining cohorts need."""
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        return LlmReviewResponse(kind="all_failed", error="down")

    responses = lc._run_staged_cohorts(
        cohort_count=2, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None,
        clock=_steady_clock([0.0, 650.0]),
    )

    assert attempts == [0]
    assert responses[1].error == "cohort skipped: staged review budget exhausted"


def test_retry_is_skipped_when_the_review_was_cancelled() -> None:
    import threading

    cancel = threading.Event()
    attempts: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempts.append(index)
        cancel.set()
        return LlmReviewResponse(kind="all_failed", error="down")

    lc._run_staged_cohorts(
        cohort_count=1, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=cancel,
    )

    assert attempts == [0]


def test_single_oversized_hunk_degrades_without_calling_model(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")

    with patch.object(httpx, "post") as mock_post:
        out = review_diff(
            assemble_evidence([_hunk("src/generated.py", "@@ -1 +1 @@\n+x\n" + "x" * 8100)]),
            installation_id=2,
        )

    assert out.kind == "all_failed"
    assert "hunk over the review budget" in out.error
    mock_post.assert_not_called()


def test_429_triggers_retry_with_backoff(monkeypatch) -> None:
    """A 429 (gateway under burst) is retried on the same arm before giving up."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)  # no real sleep
    seq = [
        httpx.Response(429, json={"error": {"message": "rate limited"}}),
        httpx.Response(429, json={"error": {"message": "rate limited"}}),
        httpx.Response(200, json=_openai_json_response('{"findings":[]}')),
    ]
    idx = {"n": 0}

    def staged_post(*args, **kwargs):
        i = idx["n"]
        idx["n"] += 1
        return seq[i]

    with patch.object(httpx, "post", side_effect=staged_post):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert idx["n"] == 3, "should have made 3 attempts (2 retries after 429)"
    assert out.backend_used == Backend.CAVE


def test_coder_arm_failure_falls_back_to_reasoner_arm(monkeypatch) -> None:
    """5xx on the coder arm → no per-arm retry (might be permanent); fall back to
    the reasoner arm immediately. Both arms are owned (Cave gateway)."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    seq = [
        httpx.Response(500, json={"error": "upstream"}),  # coder arm
        httpx.Response(
            200,
            json=_openai_json_response(
                '{"findings": [{"rule": "x", "path": "p", "line": 1, '
                '"severity": "low", "message": "msg"}]}'
            ),
        ),  # reasoner arm
    ]
    idx = {"n": 0}

    def staged_post(*args, **kwargs):
        i = idx["n"]
        idx["n"] += 1
        return seq[i]

    with patch.object(httpx, "post", side_effect=staged_post):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=2)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE_REASONER
    assert len(out.findings) == 1


def test_cave_arms_carry_require_keys_json_schema(monkeypatch) -> None:
    """#609: both Cave arms must send the require-keys findings json_schema
    (extra_body replaces the default json_object, which ollama maps to a
    truncation-prone bare format=json - the #544 estate trap, production
    edition). The schema mirrors _coerce_finding's required fields."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    seen = []

    def respond(_url, **kwargs) -> httpx.Response:
        body = kwargs.get("json") or {}
        seen.append((body.get("model", ""), body.get("response_format", {})))
        return httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", side_effect=respond):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(seen) == 2
    for model, rf in seen:
        assert rf.get("type") == "json_schema", model
        schema = rf["json_schema"]["schema"]
        assert schema["required"] == ["findings"]
        assert schema["properties"]["findings"]["type"] == "array"
        item = schema["properties"]["findings"]["items"]
        assert item["required"] == ["path", "line", "rule", "severity", "message"]
        assert item["properties"]["severity"]["enum"] == [
            "low", "medium", "high", "critical",
        ]


def _is_reasoner(kwargs) -> bool:
    """True when this request targets the reasoner arm (qwen3.5:122b), by inspecting
    the model in the outgoing body - both arms share the gateway URL now."""
    return "qwen3.5" in (kwargs.get("json") or {}).get("model", "")


def test_deep_review_consults_both_arms_and_merges_findings(monkeypatch) -> None:
    """A parseable empty first answer must not end a deep review. Both owned
    arms (coder + reasoner) run and their candidates are merged with source
    attribution for later human/judge evaluations."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    span_contexts = iter((
        {"trace_id": "coder-trace", "span_id": "coder-span"},
        {"trace_id": "reasoner-trace", "span_id": "reasoner-span"},
    ))
    monkeypatch.setattr(lc, "_llmobs_export", lambda span: next(span_contexts))

    def respond(url, **kwargs):
        if _is_reasoner(kwargs):
            content = (
                '{"findings": [{"path": "src/x.py", "line": 1, '
                '"rule": "null-deref", "severity": "high", '
                '"message": "unchecked optional"}]}'
            )
            model = "qwen3.5:122b"
        else:
            content = '{"findings": []}'
            model = "qwen3-coder-next:q8_0"
        body = _openai_json_response(content)
        body["model"] = model
        return httpx.Response(200, json=body)

    with patch.object(httpx, "post", side_effect=respond) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert mock_post.call_count == 2
    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE, Backend.CAVE_REASONER)
    assert out.models_used == (
        "qwen3-coder-next:q8_0", "qwen3.5:122b",
    )
    assert len(out.findings) == 1
    assert out.findings[0].origins[0].backend == Backend.CAVE_REASONER
    assert out.findings[0].origins[0].review_span_context == {
        "trace_id": "reasoner-trace", "span_id": "reasoner-span",
    }


def test_deep_review_runs_both_arms_concurrently_not_sequentially(monkeypatch) -> None:
    """Arm parallelization: deep mode's two arms must overlap, not sum.
    Each mocked backend call records its start and end stamps and sleeps
    0.5s; sequential execution produces two disjoint intervals, concurrent
    execution produces overlapping ones. Asserting on the overlap of the
    stamps, instead of on a total elapsed bound, keeps the test off the
    wall clock: a loaded host can stretch either interval, but it cannot
    make two intervals that ran one after the other overlap, nor stop two
    intervals that ran together from overlapping."""
    import threading
    import time

    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    stamps: list[tuple[float, float]] = []
    lock = threading.Lock()

    def respond(url, **kwargs):
        start = time.monotonic()
        time.sleep(0.5)
        end = time.monotonic()
        with lock:
            stamps.append((start, end))
        content = '{"findings": []}'
        body = _openai_json_response(content)
        body["model"] = "qwen3.5:122b" if _is_reasoner(kwargs) else "qwen3-coder-next:q8_0"
        return httpx.Response(200, json=body)

    with patch.object(httpx, "post", side_effect=respond) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert mock_post.call_count == 2
    assert out.kind == "reviewed"
    assert len(stamps) == 2
    assert max(start for start, _ in stamps) < min(end for _, end in stamps), (
        f"expected overlapping arms, got intervals {stamps}"
    )


def test_call_backend_cancel_event_aborts_in_flight_request() -> None:
    """Mid-flight cancellation (#635 follow-up): a MOCKED httpx.post would
    never prove this, since a Python mock body ignores client.close()
    entirely - the watcher's cancellation has to interrupt a REAL blocked
    socket read. A local HTTP server holds the connection open for 5s
    before responding; cancel_event fires after ~0.3s. If _call_backend's
    watcher genuinely closes the client out from under the request, this
    returns in well under the 5s the server would otherwise hold it for."""
    import http.server
    import socketserver
    import threading
    import time

    class _SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            time.sleep(5.0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"{}"}}]}')

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature; quiet test output
            pass

    # ThreadingTCPServer (not TCPServer) + daemon_threads=True (FLINT,
    # #637): plain TCPServer.shutdown() blocks until the CURRENT request
    # finishes, so the abandoned 5s-sleeping handler would make every test
    # run pay close to the full 5s in teardown even though the assertions
    # above already passed. A threading server's shutdown() doesn't wait on
    # in-flight (daemon) request threads.
    class _ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    try:
        server = _ThreadingServer(("127.0.0.1", 0), _SlowHandler)
    except PermissionError as exc:
        if exc.errno not in (errno.EPERM, errno.EACCES):
            raise
        pytest.skip("sandbox refuses binding a local test server (PermissionError); "
                    "the cancel test cannot run here (grug#1715)")
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        config = lc.BackendConfig(
            backend=Backend.CAVE,
            url=f"http://127.0.0.1:{port}/v1/chat/completions",
            model="test-model",
            key_loader=lambda: "test-key",
            timeout_seconds=10.0,
            retry_attempts=1,
        )
        cancel_event = threading.Event()
        threading.Thread(
            target=lambda: (time.sleep(0.3), cancel_event.set()), daemon=True,
        ).start()

        start = time.monotonic()
        try:
            with pytest.raises((httpx.RequestError, httpx.TimeoutException)):
                lc._call_backend(config, [{"role": "user", "content": "hi"}], cancel_event=cancel_event)
        except PermissionError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES):
                raise  # only the sandbox refusal skips; any other PermissionError is a real failure
            pytest.skip("sandbox refuses the socket operation the cancel watcher "
                        "needs (PermissionError); the cancel test cannot run "
                        "here (grug#1715)")
        elapsed = time.monotonic() - start
    finally:
        server.shutdown()
        server.server_close()

    assert elapsed < 2.0, f"expected cancellation within ~1s, took {elapsed:.2f}s (server holds for 5s)"


def test_call_backend_without_cancel_event_uses_plain_httpx_post() -> None:
    """Backward compat: callers that pass no cancel_event (the judge, the
    walkthrough summary, the SaaS fallback) keep hitting the module-level
    httpx.post - not a Client - so their existing test mocks (patch.object
    httpx, "post") keep working unmodified."""
    body = _openai_json_response('{"findings": []}')

    with patch.object(httpx, "post", return_value=httpx.Response(200, json=body)) as mock_post:
        config = lc.BackendConfig(
            backend=Backend.CAVE, url="http://cave.test/v1/chat/completions",
            model="test-model", key_loader=lambda: "test-key",
        )
        resp = lc._call_backend(config, [{"role": "user", "content": "hi"}])

    mock_post.assert_called_once()
    assert resp.status_code == 200


def test_deep_review_deduplicates_same_candidate_across_arms(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    content = (
        '{"findings": [{"path": "src/x.py", "line": 1, '
        '"rule": "null-deref", "severity": "high", "message": "bug"}]}'
    )
    response = httpx.Response(200, json=_openai_json_response(content))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(out.findings) == 1
    assert tuple(origin.backend for origin in out.findings[0].origins) == (
        Backend.CAVE, Backend.CAVE_REASONER,
    )


def test_deep_review_uses_stronger_duplicate_explanation(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")

    def respond(url, **kwargs):
        if _is_reasoner(kwargs):
            severity = "high"
            message = "the unchecked optional is dereferenced on this path"
        else:
            severity, message = "low", "maybe wrong"
        content = (
            '{"findings": [{"path": "src/x.py", "line": 1, '
            '"rule": "null-deref", '
            f'"severity": "{severity}", "message": "{message}"}}]}}'
        )
        return httpx.Response(200, json=_openai_json_response(content))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.findings[0].severity == "high"
    assert out.findings[0].message == (
        "the unchecked optional is dereferenced on this path"
    )


def test_deep_review_one_arm_reply_is_a_complete_review(monkeypatch) -> None:
    # The two owned arms are best-effort: ONE reply is a complete review (never
    # provisional/retryable), so a reasoner-arm 402/5xx cannot block a review the
    # coder arm answered - `kind` stays `reviewed` and the findings publish.
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")

    def respond(url, **kwargs):
        if _is_reasoner(kwargs):
            return httpx.Response(402, json={"error": "Payment Required"})
        return httpx.Response(
            200,
            json=_openai_json_response(
                '{"findings": [{"path": "src/x.py", "line": 1, '
                '"rule": "lost-error", "severity": "high", "message": "bug"}]}'
            ),
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    # grug#848: this used to assert `not out.error` ("one arm answering is
    # not an error"). Complete-enough-to-publish and complete are not the
    # same claim: the check-run must not vouch `success` for a look the
    # second arm never took, so the missing arm now reads as partial
    # coverage (the same seam PR #844 built) while the findings still post.
    assert out.error.startswith("partial review:")
    assert out.backends_used == (Backend.CAVE,)
    assert [finding.rule for finding in out.findings] == ["lost-error"]


def test_deep_review_one_arm_failure_routes_through_derive_conclusion(monkeypatch) -> None:
    """grug#848 (sibling of the tiered path): the concurrent dual-arm merge
    returned `kind="reviewed"`, `error=""` when only one of two arms
    succeeded, so `evaluate_diff` could not tell it from a clean two-arm
    pass and the check-run read `success` over a look the reasoner never
    took. Latent today (both deployments pin `GRUG_REVIEW_DEPTH=tiered`),
    which is exactly why it needs a test: a future flip to `deep` would
    reintroduce the bug wholesale.

    MUST fail on main (`out.error == ""`, `conclusion == "success"`) and
    pass once the missing arm is folded into the SAME `"partial review:"`
    -> `degraded_reason="partial_review"` -> `_derive_conclusion` seam
    PR #844 established for cohort coverage - no new vocabulary."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")

    def respond(url, **kwargs):
        if _is_reasoner(kwargs):
            raise httpx.ConnectError("reasoner down")
        # The emptiest, most "looks clean" reply - the one most likely to be
        # mistaken for a full two-arm pass.
        return httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE,)
    assert out.error.startswith("partial review:"), (
        f"error={out.error!r} - one of two arms failed outright but the "
        "merge reads as a clean two-arm pass"
    )
    assert "cave-reasoner" in out.error

    evaluation = evaluate_diff((), out)
    assert evaluation.degraded_reason == "partial_review"
    assert evaluation.conclusion == "neutral", (
        f"conclusion={evaluation.conclusion!r} - a one-arm review must never "
        "surface as an unqualified success"
    )


def test_deep_review_both_arms_answering_is_not_partial(monkeypatch) -> None:
    """Guard against over-correction: two clean arms are a clean two-arm
    pass - `error` stays empty and the conclusion stays `success`."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.backends_used == (Backend.CAVE, Backend.CAVE_REASONER)
    assert out.error == ""
    assert evaluate_diff((), out).conclusion == "success"


def test_fast_review_reasoner_fallback_is_not_partial(monkeypatch) -> None:
    """`fast` is coder-first with the reasoner as FALLBACK, not a second
    arm: one reply is the whole design, so a coder failure rescued by the
    reasoner must not read as partial coverage. Only the concurrent
    dual-arm (`deep`) merge expects both arms to answer."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def respond(url, **kwargs):
        if _is_reasoner(kwargs):
            return httpx.Response(200, json=_openai_json_response('{"findings": []}'))
        return httpx.Response(500, json={"error": "upstream"})

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE_REASONER,)
    assert out.error == ""


def test_review_depth_defaults_to_tiered_single_arm(monkeypatch) -> None:
    """Unset depth = tiered: ordinary small diff spends only the coder arm."""
    monkeypatch.delenv("GRUG_REVIEW_DEPTH", raising=False)
    monkeypatch.setenv("GRUG_DEEP_SAMPLE_RATE", "0")
    monkeypatch.setenv("GRUG_DEEP_DIFF_LINES", "99999")
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert post.call_count == 1
    assert out.backends_used == (Backend.CAVE,)


def test_review_depth_deep_still_runs_both_arms(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert post.call_count == 2
    assert out.backends_used == (Backend.CAVE, Backend.CAVE_REASONER)


def test_decide_deep_escalation_diff_lines() -> None:
    body = "@@ -1 +1 @@\n" + "\n".join(f"+line{i}" for i in range(10))
    decision = lc.decide_deep_escalation(
        [_hunk(body=body)],
        sample_rate=0.0,
        diff_line_threshold=5,
        path_markers=(),
    )
    assert decision.escalate is True
    assert decision.added_lines == 10
    assert any(r.startswith("diff_lines:") for r in decision.reasons)


def test_decide_deep_escalation_diff_lines_exclusive_bound() -> None:
    """Threshold N means above N, not at exactly N (GRUG_DEEP_DIFF_LINES=500)."""
    at = "@@ -1 +1 @@\n" + "\n".join(f"+line{i}" for i in range(5))
    over = "@@ -1 +1 @@\n" + "\n".join(f"+line{i}" for i in range(6))
    at_bound = lc.decide_deep_escalation(
        [_hunk(body=at)], sample_rate=0.0, diff_line_threshold=5, path_markers=(),
    )
    above = lc.decide_deep_escalation(
        [_hunk(body=over)], sample_rate=0.0, diff_line_threshold=5, path_markers=(),
    )
    assert at_bound.escalate is False
    assert above.escalate is True


def test_decide_deep_escalation_high_risk_path() -> None:
    decision = lc.decide_deep_escalation(
        [_hunk(path="services/auth/login.py")],
        sample_rate=0.0,
        diff_line_threshold=99999,
        path_markers=("auth",),
    )
    assert decision.escalate is True
    assert any(r.startswith("high_risk_paths:") for r in decision.reasons)


def test_decide_deep_escalation_explicit_marker() -> None:
    decision = lc.decide_deep_escalation(
        [_hunk()],
        pr_context={"title": "please deep-review this", "body": ""},
        sample_rate=0.0,
        diff_line_threshold=99999,
        path_markers=(),
    )
    assert decision.escalate is True
    assert "explicit_deep_review" in decision.reasons


def test_decide_deep_escalation_sample_is_deterministic() -> None:
    ctx = {"repo": "o/r", "pr_number": 7, "head_sha": "abc123"}
    a = lc.decide_deep_escalation(
        [_hunk()], pr_context=ctx, sample_rate=1.0,
        diff_line_threshold=99999, path_markers=(),
    )
    b = lc.decide_deep_escalation(
        [_hunk()], pr_context=ctx, sample_rate=1.0,
        diff_line_threshold=99999, path_markers=(),
    )
    assert a.escalate is True and b.escalate is True
    none = lc.decide_deep_escalation(
        [_hunk()], pr_context=ctx, sample_rate=0.0,
        diff_line_threshold=99999, path_markers=(),
    )
    assert none.escalate is False


def test_tiered_risky_path_stays_coder_only_for_required_path(monkeypatch) -> None:
    """#646: tiered never waits on reasoner inside review_diff (async append)."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    monkeypatch.setenv("GRUG_DEEP_SAMPLE_RATE", "0")
    monkeypatch.setenv("GRUG_DEEP_DIFF_LINES", "99999")
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = review_diff(
            assemble_evidence([_hunk(path="pkg/crypto/keys.py")]),
            installation_id=1,
        )

    assert post.call_count == 1
    assert out.backends_used == (Backend.CAVE,)


def test_review_reasoner_diff_runs_only_reasoner_arm(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert post.call_count == 1
    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE_REASONER,)


def test_cave_reasoner_has_server_side_completion_budget() -> None:
    """A timed-out client must not leave Laguna generating indefinitely."""
    reasoner = lc._cave_review_config(Backend.CAVE_REASONER)
    coder = lc._cave_review_config(Backend.CAVE)

    assert reasoner is not None
    assert reasoner.extra_body["max_tokens"] == 6_144
    assert coder is not None
    # 2026-09-26: the uncapped coder arm's 18-26k-token generations were
    # the sustained load that overheated the Sparks.
    assert coder.extra_body["max_tokens"] == lc._CLOUD_CHAIN_MAX_TOKENS


def test_cave_reasoner_disables_default_thinking_like_the_judge() -> None:
    """grug#851: the judge (_cave_judge_config) disables Laguna's default
    long-form reasoning on this SAME model because it "turned this small call
    into a five-minute constrained-decoding pass and triggered xgrammar FSM
    errors live" - that mitigation was applied to the judge and never to the
    reasoner discovery arm. Under the reasoner's hard max_tokens cap plus its
    schema-constrained decoder, unchecked thinking can consume the whole
    budget before a single finding is written, and the decoder can legally
    close out valid-but-empty JSON when it runs out of room - a silent,
    indistinguishable-from-clean failure. Must match the judge's config."""
    reasoner = lc._cave_review_config(Backend.CAVE_REASONER)
    judge = lc._cave_judge_config()

    assert reasoner is not None
    assert judge is not None
    assert reasoner.extra_body["chat_template_kwargs"] == {"enable_thinking": False}
    assert reasoner.extra_body["chat_template_kwargs"] == judge.extra_body["chat_template_kwargs"]
    # The coder arm once skipped this on the theory that its model never
    # reasoned. With every arm asking for `spark:warm-any`, the coder can land
    # on nemotron, which does; it now carries the same switch
    # (test_every_cave_arm_turns_thinking_off_in_both_dialects).
    coder = lc._cave_review_config(Backend.CAVE)
    assert coder is not None
    assert coder.extra_body["chat_template_kwargs"] == judge.extra_body["chat_template_kwargs"]


def test_review_reasoner_diff_truncated_generation_is_not_a_clean_pass(monkeypatch) -> None:
    """grug#851: `finish_reason` is never read anywhere in `services/` on
    main - a generation cut off at the reasoner's max_tokens cap parses as a
    complete, clean review (a schema-constrained decoder that runs out of
    budget mid-thought can legally close out `{"findings": []}`). That must
    not be indistinguishable from a genuinely clean pass: the check-run
    conclusion must never read "Elder clear - no markings" with `success`
    over ground the reasoner never actually walked.

    MUST fail on main (`out.error == ""`, `evaluation.conclusion ==
    "success"`) and pass after the fix (`out.error` starts with
    `"partial review:"`, `evaluation.conclusion == "neutral"`) - routed
    through the SAME `degraded_reason`/`_derive_conclusion` seam PR #844
    built for cohort partial coverage, not a new vocabulary term.
    """
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    body = _openai_json_response('{"findings": []}')
    body["choices"][0]["finish_reason"] = "length"
    response = httpx.Response(200, json=body)

    with patch.object(httpx, "post", return_value=response):
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.error.startswith("partial review:"), (
        f"error={out.error!r} - a truncated (finish_reason=length) "
        "generation must read as partial, never as a silent clean pass"
    )

    # Full round trip through the persona layer: no findings and no real
    # hunks were needed for the anti-hallucination filter here (findings is
    # already empty), so an empty hunks tuple isolates the assertion to the
    # exact thing #851 broke - conclusion must never be "success".
    evaluation = evaluate_diff((), out)
    assert evaluation.degraded_reason == "partial_review"
    assert evaluation.conclusion == "neutral", (
        f"conclusion={evaluation.conclusion!r} - a truncated generation must "
        'never surface as "Elder clear - no markings" with a success '
        "conclusion"
    )


def test_openrouter_review_defaults_to_a_free_model_with_reasoning_off() -> None:
    """The OpenRouter key has a zero spend limit, so a paid review model
    403s on every call. The default is a `:free` model, with OpenRouter's
    reasoning toggle off so hidden reasoning cannot eat the budget."""
    config = lc._review_backend_config(Backend.OPENROUTER)
    assert config.model == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert config.model.endswith(":free")
    assert config.extra_body["reasoning"] == {"enabled": False}
    assert config.extra_body["max_tokens"] == 8_192
    # Shared callers such as Teller and the judge remain on the cheap config.
    shared = lc._BACKEND_CONFIGS[Backend.OPENROUTER]
    assert shared.model == "anthropic/claude-haiku-4.5"
    assert "reasoning" not in shared.extra_body


def test_both_backends_fail_returns_all_failed_kind() -> None:
    """Distinct `kind="all_failed"` so the caller can switch on it
    without colliding with `no_diff`."""
    response = httpx.Response(500, json={"error": "down"})

    with patch.object(httpx, "post", return_value=response), \
         patch.object(lc, "_RETRY_SLEEP", lambda s: None):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "all_failed"
    assert out.findings == ()
    assert out.backend_used is None
    assert out.error  # non-empty


@pytest.fixture
def review_attempt_pr(monkeypatch) -> lc.PrContext:
    from adapters import pg_install_store

    monkeypatch.setattr(pg_install_store, "get_repo_practices", lambda _repo: [])
    monkeypatch.setattr(pg_install_store, "get_repo_exemplars", lambda _repo: [])
    monkeypatch.setattr(pg_install_store, "list_learnings", lambda _repo: [])
    return {
        "repo": "example/project", "pr_number": 12, "head_sha": "abcdef0123456789",
        "review_phase": "tier1", "cohort_index": 2, "cohort_count": 3,
        "installation_id": 42, "title": "example title", "body": "example body",
    }


def _assert_review_attempt_log_context(event: logging.LogRecord) -> None:
    expected = {
        "repo": "example/project", "pr_number": "12", "head_sha": "abcdef01",
        "review_phase": "tier1", "cohort_index": "2", "cohort_count": "3",
    }
    assert {key: vars(event).get(key) for key in expected} == expected
    assert not {"installation_id", "title", "body"} & vars(event).keys()


def test_timeout_treated_as_failure(monkeypatch, caplog, review_attempt_pr) -> None:
    """A timeout (httpx.ReadTimeout) on the coder arm should fall back to the
    reasoner arm, not crash the webhook. Both arms share the gateway URL, so the
    mock dispatches on the model in the outgoing body."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    call_log: list = []
    success = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    def staged(url, *args, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        call_log.append(model)
        # Coder arm times out; the reasoner arm answers.
        if "qwen3.5" in model:
            return success
        raise httpx.ReadTimeout("transport detail should stay out of logs")

    with patch.object(httpx, "post", side_effect=staged):
        evidence = assemble_evidence([_hunk()], pr_context=review_attempt_pr)
        out = review_diff(evidence, installation_id=42)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE_REASONER
    assert any("qwen3.5" in m for m in call_log)
    [warning] = [r for r in caplog.records if r.message == "llm_backend_transport_failed"]
    _assert_review_attempt_log_context(warning)
    assert (warning.backend, warning.kind) == (Backend.CAVE.value, "ReadTimeout")
    assert warning.requested_model == call_log[0]
    assert "transport detail should stay out of logs" not in repr(vars(warning))


def test_request_uses_openai_chat_completions_shape() -> None:
    captured: list = []

    def capture(url, *, json, headers, timeout, **_kwargs):
        captured.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    with patch.object(httpx, "post", side_effect=capture):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(captured) == 1
    body = captured[0]["json"]
    assert "model" in body
    assert isinstance(body["messages"], list)
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    # #609: Cave arms carry the require-keys findings json_schema (extra_body
    # replaces the default json_object - the truncation-prone bare format=json).
    assert body.get("response_format", {}).get("type") == "json_schema"
    # Authorization header carries the loaded key (in-cluster placeholder).
    assert captured[0]["headers"]["Authorization"].startswith("Bearer ")
    # Review gets a multi-minute read budget.
    assert captured[0]["timeout"] == lc._DEFAULT_REVIEW_TIMEOUT_SECONDS


def test_review_llm_timeout_default_covers_measured_slow_pass() -> None:
    """The default per-arm budget must clear the ~318s reasoner pass measured
    live on 2026-07-13 (the old 150s value made every big-diff review degrade
    to all_failed), while two sequential arms still fit inside the 720s
    durable-job deadline from #623."""
    import consumer

    assert lc._review_llm_timeout_s() == 330.0
    assert lc._DEFAULT_REVIEW_TIMEOUT_SECONDS > 318
    # Compare against the REAL durable-job budget, not a hard-coded 720, so
    # the hierarchy assertion tracks consumer.py if the deadline ever moves
    # (FLINT on #625).
    assert 2 * lc._MAX_REVIEW_TIMEOUT_SECONDS < consumer._review_job_timeout_s()


def test_review_llm_timeout_env_override(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "200")
    assert lc._review_llm_timeout_s() == 200.0


def test_review_llm_timeout_clamps_to_deadline_hierarchy(monkeypatch) -> None:
    """Values that would break 2 x arm < GRUG_REVIEW_JOB_TIMEOUT_S clamp to
    the ceiling; absurdly small values clamp to the floor."""
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "10000")
    assert lc._review_llm_timeout_s() == lc._MAX_REVIEW_TIMEOUT_SECONDS
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "1")
    assert lc._review_llm_timeout_s() == lc._MIN_REVIEW_TIMEOUT_SECONDS


def test_review_llm_timeout_invalid_value_falls_back_to_default(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "not-a-number")
    assert lc._review_llm_timeout_s() == lc._DEFAULT_REVIEW_TIMEOUT_SECONDS


def test_cave_calls_are_tagged_interactive_priority(monkeypatch) -> None:
    """Grug's own review ensemble (coder + reasoner arms) carries
    X-Spark-Priority: interactive so the spark-gateway priority queue
    (a gateway infra ticket) lets it jump ahead of Hermes's long agentic turns
    on the same shared, single-generation-slot Ollama target - the exact
    2026-07-12 incident this header exists to prevent. Deep depth so BOTH
    arms fire (see test_deep_review_consults_both_arms_and_merges_findings)
    - a coder-only run would pass even if the reasoner arm's config lost
    the header."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    captured: list = []

    def capture(_url, *, headers, **_kwargs: object) -> httpx.Response:
        captured.append(headers)
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    with patch.object(httpx, "post", side_effect=capture):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(captured) == 2
    assert all(h.get("X-Spark-Priority") == "interactive" for h in captured)


def test_cave_calls_carry_per_arm_caller_attribution(monkeypatch) -> None:
    """X-Spark-Caller (2026-07-14 fix): grug's Elder review was the one
    production caller with NO caller attribution at all, despite being the
    highest-volume consumer - the gateway dashboard's `source` tag fell back
    to a pod-IP guess for every single one of its requests. Distinguishes
    coder vs reasoner so the dashboard can tell them apart too."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    captured: list = []

    def capture(_url, *, json, headers, **_kwargs: object) -> httpx.Response:
        captured.append((json.get("model", ""), headers.get("X-Spark-Caller")))
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    with patch.object(httpx, "post", side_effect=capture):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(captured) == 2
    callers_by_model = dict(captured)
    assert callers_by_model["qwen3-coder-next:q8_0"] == "grug-elder-coder"
    assert callers_by_model["qwen3.5:122b"] == "grug-elder-reasoner"


def test_extra_headers_cannot_override_authorization(monkeypatch) -> None:
    """FLINT #618: extra_headers is caller-controlled config, not user
    input, but a future backend accidentally setting Authorization in it
    (any case) must not silently replace the real bearer token - fail loud
    instead."""
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    config = lc.BackendConfig(
        backend=Backend.POOLSIDE,
        url="http://example.test/v1/chat/completions",
        model="m",
        key_loader=lambda: "test-pool-key",
        extra_headers={"authorization": "Bearer evil"},
    )
    with pytest.raises(lc._BackendConfigError, match="must not contain Authorization"):
        lc._call_backend(config, messages=[{"role": "user", "content": "hi"}])


def test_malformed_llm_json_returns_parse_failed_kind() -> None:
    """LLM occasionally returns prose around the JSON or just refuses
    to comply. Don't crash the webhook on a parse error — discriminated
    `kind="parse_failed"` so the caller posts an advisory check-run
    explaining the issue rather than silent "no findings"."""
    response = httpx.Response(200, json=_openai_json_response("sorry, I cannot do that"))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "parse_failed"
    assert out.findings == ()
    assert out.backend_used == Backend.CAVE
    assert "parse" in out.error.lower()


def test_findings_with_bogus_severity_are_dropped() -> None:
    """A hallucinating LLM might return severity='catastrophic' which
    isn't in the Literal. Drop the malformed entry rather than
    iterating over `Any` downstream."""
    findings_json = (
        '{"findings": ['
        '{"path": "x", "line": 1, "rule": "ok", "severity": "high", "message": ""},'
        '{"path": "y", "line": 2, "rule": "bad", "severity": "catastrophic", "message": ""},'
        '{"path": "z", "line": 3, "rule": "also-bad", "severity": "low", "message": ""}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    # Bogus-severity entry dropped; valid two remain.
    assert len(out.findings) == 2
    assert {f.rule for f in out.findings} == {"ok", "also-bad"}


def test_findings_with_missing_fields_are_dropped() -> None:
    """LLM omitting a required field (e.g. `line`) → drop the entry."""
    findings_json = (
        '{"findings": ['
        '{"path": "x", "rule": "no-line", "severity": "high"},'  # missing line
        '{"path": "y", "line": 5, "rule": "ok", "severity": "low", "message": ""}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(out.findings) == 1
    assert out.findings[0].rule == "ok"


def test_unconfigured_cave_gateway_falls_back_to_saas(monkeypatch) -> None:
    """No GRUG_CAVE_GATEWAY_URL → both ensemble arms are misconfigured, no
    HTTP call made for either (the guard runs before the span) → but Cave
    produced nothing usable, so the OpenRouter/Poolside overload fallback
    still gets a shot rather than leaving the review all_failed outright."""
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    success = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    with patch.object(httpx, "post", return_value=success) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    mock_post.assert_called_once()  # Cave never dialed; only the fallback


def test_unconfigured_cave_gateway_and_saas_down_returns_all_failed(monkeypatch) -> None:
    """Same as above, but the overload fallback ALSO fails - still degrades
    cleanly to all_failed rather than crashing the webhook handler."""
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "all_failed"
    # last_error reflects the LAST attempt (OpenRouter's transport failure) -
    # Cave's earlier misconfiguration is superseded, not lost (both are
    # logged individually via llm_backend_misconfigured).
    assert "connecterror" in out.error.lower()
    # Cave never dialed (config guard runs before the span); only the two
    # single-shot overload-fallback attempts (Poolside, OpenRouter).
    assert mock_post.call_count == 2


def test_503_retried_alongside_429(monkeypatch) -> None:
    """503 is routinely transient on CF edge; retry once before falling
    back. Previous behavior burned the whole backend on a 1-second blip."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    seq = [
        httpx.Response(503, json={"error": "service unavailable"}),
        httpx.Response(200, json=_openai_json_response('{"findings":[]}')),
    ]
    idx = {"n": 0}

    def staged_post(*args, **kwargs):
        i = idx["n"]
        idx["n"] += 1
        return seq[i]

    with patch.object(httpx, "post", side_effect=staged_post):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert idx["n"] == 2  # one retry + one success


def test_transport_failure_on_both_backends_returns_all_failed(monkeypatch) -> None:
    """Covers the retry-loop terminal `raise` (final attempt without a
    fallback continue). Without this test, a future off-by-one on the
    `attempt < _RETRY_ATTEMPTS - 1` guard would ship green."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    call_log: list[str] = []

    def always_timeout(url, *args, **kwargs):
        call_log.append((kwargs.get("json") or {}).get("model", ""))
        raise httpx.ReadTimeout("timeout")

    with patch.object(httpx, "post", side_effect=always_timeout):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "all_failed"
    assert out.backend_used is None
    # Long review timeouts are not retried; one attempt per arm bounds the deep
    # generation phase even though quick 429/503 responses still retry. Both
    # Cave arms fail (2) -> the OpenRouter/Poolside overload fallback also
    # gets one single-shot attempt each (2) since Cave produced nothing
    # usable = 4 total.
    assert len(call_log) == 4
    # Both Cave arms represented (coder + reasoner models). Assert the coder
    # substring explicitly: "qwen" alone also matches the reasoner
    # (qwen3.5:122b), so it could pass on two reasoner calls.
    assert any("qwen3.5" in m for m in call_log)
    assert any("qwen3-coder" in m for m in call_log)
    # The overload fallback tier also fired, in order, after both Cave arms -
    # each backend's fast default model (not the Opus review override).
    assert call_log[2:] == [lc._POOLSIDE_MODEL, lc._OPENROUTER_MODEL]


def test_review_diff_skips_saas_fallback_when_cancelled(monkeypatch) -> None:
    """Mid-flight cancellation (#635 follow-up): when both Cave arms fail
    because cancel_event was already set, review_diff must return
    all_failed WITHOUT trying OpenRouter/Poolside - that would burn a real
    SaaS call chasing a snapshot the pre-publish freshness check is about
    to discard anyway. cancel_event pre-set makes _call_backend raise
    before any network call, so the mock should never fire at all."""
    import threading

    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    cancel_event = threading.Event()
    cancel_event.set()

    with patch.object(httpx, "post") as mock_post:
        out = review_diff(
            assemble_evidence([_hunk()]),
            installation_id=1,
            cancel_event=cancel_event,
        )

    mock_post.assert_not_called()
    assert out.kind == "all_failed"
    # #773: the watcher also fires on a title/body edit, so the message must
    # not name a commit that may never have happened.
    assert out.error == "cancelled: review input changed while the review was running"


def test_saas_overload_fallback_rescues_review_when_cave_fully_down(monkeypatch) -> None:
    """The operator's 2026-07-14 call: when both Cave arms are unreachable (the
    Sparks/spark-gateway overloaded), OpenRouter/Poolside step in as a
    last-resort so the review still completes instead of going all_failed."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        if model in ("qwen3-coder-next:q8_0", "qwen3.5:122b"):
            raise httpx.ConnectTimeout("cave overloaded")
        assert model == lc._POOLSIDE_MODEL  # Poolside tried before OpenRouter
        return httpx.Response(
            200,
            json=_openai_json_response(
                '{"findings": [{"path": "src/x.py", "line": 1, '
                '"rule": "lost-error", "severity": "high", "message": "bug"}]}'
            ),
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    assert out.backends_used == (Backend.POOLSIDE,)
    assert [finding.rule for finding in out.findings] == ["lost-error"]


def test_saas_overload_fallback_tries_openrouter_after_poolside_fails(monkeypatch) -> None:
    """Poolside also down -> OpenRouter gets a shot before giving up."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        if model == lc._OPENROUTER_MODEL:
            return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
        raise httpx.ConnectTimeout("down")

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENROUTER


def test_saas_overload_fallback_uses_fast_default_model_not_review_opus(monkeypatch) -> None:
    """The fallback tier must NOT inherit the Opus-plus-high-reasoning review
    override - that config is tuned for a multi-minute quality pass and would
    blow the tier's tight reserved time budget. It gets each backend's fast,
    low-latency shared-config default instead."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    captured: list[dict] = []

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        if model in ("qwen3-coder-next:q8_0", "qwen3.5:122b"):
            raise httpx.ConnectTimeout("cave overloaded")
        captured.append(kwargs)
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    with patch.object(httpx, "post", side_effect=respond):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert captured[0]["json"]["model"] == lc._POOLSIDE_MODEL
    assert captured[0]["json"]["model"] != lc._OPENROUTER_REVIEW_MODEL
    assert captured[0]["timeout"] == lc._SAAS_OVERLOAD_FALLBACK_TIMEOUT_SECONDS


def test_saas_overload_fallback_never_engages_when_a_cave_arm_succeeds(monkeypatch) -> None:
    """The fallback tier is a last resort, not a race - it must not fire at
    all when Cave itself produced a usable review."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    call_log: list[str] = []

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        call_log.append(model)
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert len(call_log) == 1  # fast mode short-circuits on the first success
    assert lc._POOLSIDE_MODEL not in call_log
    assert lc._OPENROUTER_MODEL not in call_log


def test_every_tier_garbled_keeps_the_cave_parse_failure(monkeypatch) -> None:
    """A Cave arm that answers unparseably is a miss, so the walk goes on to
    the fallback tiers. When they garble too, nothing reviewed, and
    parse_failed still wins over all_failed."""
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "deep")
    call_log: list[str] = []

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        call_log.append(model)
        return httpx.Response(200, json=_openai_json_response("not json"))

    with patch.object(httpx, "post", side_effect=respond):
        out = _one_ladder_walk([_hunk()], installation_id=1)

    assert out.kind == "parse_failed"
    assert out.backend_used == Backend.CAVE
    assert lc._POOLSIDE_MODEL in call_log


# --- OpenRouter free-tier rate limiter gate (grug#870, epic #869) ----------


def _with_openrouter_model(monkeypatch, model: str) -> None:
    """Point the shared OpenRouter BackendConfig at `model` (the review
    override, the SaaS-overload fallback, Teller, ask, and the judge all
    derive from this ONE dict entry via `replace()`), same trick
    `test_openrouter_review_uses_opus_with_high_adaptive_reasoning`
    inspects the read side of."""
    monkeypatch.setattr(
        lc,
        "_BACKEND_CONFIGS",
        {
            **lc._BACKEND_CONFIGS,
            Backend.OPENROUTER: replace(lc._BACKEND_CONFIGS[Backend.OPENROUTER], model=model),
        },
    )


def test_call_backend_gates_free_tier_openrouter_model_only() -> None:
    """`is_free_tier_model`/`acquire_free_tier_slot` must be consulted ONLY
    for OpenRouter `:free` models - Cave and Poolside (and a non-free
    OpenRouter model) must never pay for a limiter round-trip."""
    from adapters.pg_rate_limit_store import ReservationResult

    called: list[str] = []

    def fake_reserve(*, name, minute_limit, day_limit, now=None):
        called.append(name)
        return ReservationResult(admitted=True, minute_count=1, day_count=1)

    with patch("adapters.pg_rate_limit_store.try_reserve_slot", side_effect=fake_reserve), \
         patch.object(httpx, "post", return_value=httpx.Response(200, json={"choices": []})):
        lc._call_backend(lc._BACKEND_CONFIGS[Backend.POOLSIDE], [])
        lc._call_backend(lc._BACKEND_CONFIGS[Backend.OPENROUTER], [])  # not :free today
        assert called == []

        free_config = replace(
            lc._BACKEND_CONFIGS[Backend.OPENROUTER], model="meta-llama/x:free",
        )
        lc._call_backend(free_config, [])
        assert called == ["openrouter_free"]


def test_call_backend_raises_ratelimit_timeout_before_any_http_call(monkeypatch) -> None:
    """A limiter rejection must short-circuit BEFORE the network call - the
    call site never gets a fabricated/empty HTTP response to misread as a
    clean answer, and `RateLimitTimeoutError` is an `httpx.RequestError`
    subclass so it lands in every caller's existing transport-failure
    `except` clause with no call-site change."""
    def fake_acquire(model, *, cancel_event=None, deadline=None):
        from openrouter_free_limiter import RateLimitOutcome
        return RateLimitOutcome(
            admitted=False, waited_seconds=30.0, queued=True,
            minute_count=20, day_count=5, minute_limit=20, day_limit=1000,
        )

    monkeypatch.setattr(availability, "acquire_free_tier_slot", fake_acquire)
    free_config = replace(lc._BACKEND_CONFIGS[Backend.OPENROUTER], model="meta-llama/x:free")

    with patch.object(httpx, "post") as mock_post:
        with pytest.raises(availability.RateLimitTimeoutError) as exc_info:
            lc._call_backend(free_config, [])
    mock_post.assert_not_called()
    assert isinstance(exc_info.value, httpx.RequestError)


def test_openrouter_free_tier_limiter_exhaustion_never_reads_as_clean_review(monkeypatch) -> None:
    """grug#870: the load-bearing regression test. Both Cave arms down AND
    Poolside down force the SaaS-overload fallback to OpenRouter; OpenRouter
    is configured to a `:free` model whose limiter is exhausted. The result
    MUST be indistinguishable, at the vocabulary level, from any other
    total backend outage - `all_failed`, `degraded_reason` set, conclusion
    never `success` - the SAME seam PR #844/#852 built
    (`_partial_review_reason` / `_derive_conclusion`), not a new one.

    MUST fail before the `_call_backend` gate exists (OpenRouter would
    receive a normal HTTP request and, per this test's `respond()`, get a
    clean empty-findings 200 - `out.kind == "reviewed"`, conclusion
    `"success"`) and pass after it (the limiter rejects before dispatch,
    OpenRouter never gets a request, `out.kind == "all_failed"`).
    """
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    free_model = "mistralai/mistral-small:free"
    _with_openrouter_model(monkeypatch, free_model)

    def fake_acquire(model, *, cancel_event=None, deadline=None):
        from openrouter_free_limiter import RateLimitOutcome
        assert model == free_model
        return RateLimitOutcome(
            admitted=False, waited_seconds=30.0, queued=True,
            minute_count=20, day_count=5, minute_limit=20, day_limit=1000,
        )

    monkeypatch.setattr(availability, "acquire_free_tier_slot", fake_acquire)

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        # Both Cave arms (same models test_saas_overload_fallback_rescues_
        # review_when_cave_fully_down fails) and Poolside - forces the SaaS
        # loop all the way to OpenRouter, the model under test here.
        if model in ("qwen3-coder-next:q8_0", "qwen3.5:122b", lc._POOLSIDE_MODEL):
            raise httpx.ConnectTimeout("down")
        raise AssertionError(
            f"httpx.post must never be reached for the rate-limited model "
            f"(the limiter gate runs before dispatch) - got model={model!r}"
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "all_failed", (
        f"kind={out.kind!r} - a limiter timeout must read as a backend "
        "failure, never as a reviewed/clean pass"
    )
    evaluation = evaluate_diff((), out)
    assert evaluation.degraded_reason is not None
    assert evaluation.conclusion != "success", (
        f"conclusion={evaluation.conclusion!r} - exhausting the OpenRouter "
        'free-tier queue must never surface as "Elder clear - no markings"'
    )


def test_parse_failed_attributes_secondary_backend(monkeypatch) -> None:
    """If the primary backend transport-fails and the secondary returns
    200 + non-JSON content, parse_failed must report the secondary as
    `backend_used`. (The secondary is the only backend that produced a 200,
    so there's nothing further to fall back to.) Verify the attribution
    points at whoever actually responded."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    parse_fail_envelope = _openai_json_response("sorry, I cannot do that")

    def staged(url, *args, **kwargs):
        if "qwen3.5" not in (kwargs.get("json") or {}).get("model", ""):
            raise httpx.ReadTimeout("coder arm down")
        return httpx.Response(200, json=parse_fail_envelope)

    with patch.object(httpx, "post", side_effect=staged):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=2)

    assert out.kind == "parse_failed"
    assert out.backend_used == Backend.CAVE_REASONER
    assert "parse" in out.error.lower()


def test_parse_failure_on_primary_falls_back_to_secondary(monkeypatch) -> None:
    """A 200-but-unparseable response from the PRIMARY must fall back to the
    secondary — the two backends run different models (claude vs qwen3.5), so a
    parse failure on one doesn't predict the other. Primary parse-fails,
    secondary returns clean JSON → kind=reviewed, attributed to the secondary.
    """
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    good = _openai_json_response(
        '{"findings":[{"path":"x.py","line":1,"rule":"ok",'
        '"severity":"low","message":"m"}]}'
    )
    bad = _openai_json_response("sorry, no JSON here")

    def staged(url, *args, **kwargs):
        # Coder arm (primary) parse-fails; reasoner arm (secondary) returns clean.
        if "qwen3.5" not in (kwargs.get("json") or {}).get("model", ""):
            return httpx.Response(200, json=bad)
        return httpx.Response(200, json=good)

    with patch.object(httpx, "post", side_effect=staged):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE_REASONER
    assert len(out.findings) == 1


def test_both_parse_fail_returns_parse_failed_attributed_to_primary(monkeypatch) -> None:
    """When BOTH backends return 200-but-unparseable, fall back is exhausted;
    surface the specific parse_failed kind (not all_failed), attributed to the
    PRIMARY (the first parse failure)."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    bad = httpx.Response(200, json=_openai_json_response("nope, prose only"))
    with patch.object(httpx, "post", return_value=bad):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "parse_failed"
    assert out.backend_used == Backend.CAVE  # first (coder) arm


def test_non_dict_finding_entries_dropped() -> None:
    """Under JSON-mode pressure, LLMs sometimes emit a string or scalar
    where the schema asks for a dict. Drop the entry rather than crashing
    on attribute access downstream."""
    findings_json = (
        '{"findings": ['
        '"just a string",'
        'null,'
        '42,'
        '{"path": "y", "line": 5, "rule": "ok", "severity": "low", "message": ""}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(out.findings) == 1
    assert out.findings[0].rule == "ok"


def test_bad_type_finding_entry_dropped() -> None:
    """`line` is non-coercible (a list, not int-castable). `_coerce_finding`
    must catch TypeError/ValueError and drop, not crash."""
    findings_json = (
        '{"findings": ['
        '{"path": "x", "line": [1, 2], "rule": "bad", "severity": "high", "message": ""},'
        '{"path": "y", "line": 5, "rule": "ok", "severity": "low", "message": ""}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(out.findings) == 1
    assert out.findings[0].rule == "ok"


@pytest.mark.parametrize("line_json", ["true", "0", "-1", "1e309"])
def test_a_bad_line_number_drops_only_that_finding(line_json) -> None:
    """grug#2375: a bool, a line below 1, or an infinite number is the wrong
    kind of number. Only that entry is dropped; the good one survives."""
    findings_json = (
        '{"findings": ['
        '{"path": "x", "line": ' + line_json + ', "rule": "bad", "severity": "high", "message": ""},'
        '{"path": "y", "line": 5, "rule": "ok", "severity": "low", "message": ""}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert [finding.rule for finding in out.findings] == ["ok"]


def test_envelope_json_array_returns_parse_failed() -> None:
    """200 with a JSON array (not a dict) — provider edge case where the
    response shape is wrong. Must not AttributeError on `body['choices']`."""
    response = httpx.Response(200, json=["not", "a", "dict"])

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "parse_failed"
    assert "envelope" in out.error.lower() or "dict" in out.error.lower()


def test_envelope_missing_choices_returns_parse_failed() -> None:
    """Both providers return `{"error": {"code": "..."}}` on bad payloads —
    a valid JSON dict without `choices`. Must surface as parse_failed,
    not raise."""
    response = httpx.Response(
        200, json={"error": {"code": "invalid_request", "message": "bad"}}
    )

    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "parse_failed"
    assert "choices" in out.error.lower() or "missing" in out.error.lower()


def test_non_retryable_5xx_does_not_burn_retry_budget(monkeypatch) -> None:
    """500/502/504 exit the retry loop immediately. A regression that
    adds them to `_RETRYABLE_STATUSES` would 3x latency before fallback —
    catch it by asserting only 1 attempt per backend."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    call_log: list[str] = []

    def staged(url, *args, **kwargs):
        call_log.append(url)
        return httpx.Response(502, text="bad gateway")

    with patch.object(httpx, "post", side_effect=staged):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=2)

    assert out.kind == "all_failed"
    # 1 attempt per backend x 4 backends (both Cave arms, then the
    # OpenRouter/Poolside overload fallback since Cave produced nothing
    # usable) = 4 calls. Not 12 (would be retried).
    assert len(call_log) == 4


def test_envelope_non_json_returns_parse_failed(monkeypatch) -> None:
    """200 + Cloudflare HTML interstitial (not JSON) must not crash.
    Previously `_parse_response` called `resp.json()` unguarded — the
    JSONDecodeError would bubble through `review_diff` and 500 the
    webhook handler. Now it returns a parse_failed envelope so the
    caller can post an advisory check-run."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    response = httpx.Response(200, text="<html>error</html>")
    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    # 200+non-JSON short-circuits to parse_failed (no fallback — the
    # other backend would likely return the same edge HTML).
    assert out.kind == "parse_failed"
    assert "envelope" in out.error.lower() or "json" in out.error.lower()


def test_parse_response_handles_list_shaped_content() -> None:
    """#416: a model returning a bare JSON ARRAY of findings (not the
    documented {"findings": [...]} object) must be parsed as the findings
    list, NOT crash with `'list' object has no attribute 'get'` (which dropped
    a live Elder review, delivery 831476f0)."""
    content = '[{"rule": "x", "path": "p", "line": 1, "severity": "low"}]'
    findings, _model, err = lc._parse_response(
        httpx.Response(200, json=_openai_json_response(content))
    )
    assert err == ""
    assert len(findings) == 1


def test_parse_response_scalar_content_is_graceful_not_crash() -> None:
    """#416: content that is valid JSON but neither dict nor list (a bare
    string/number) returns a graceful parse-failure error, never an unhandled
    exception."""
    findings, _model, err = lc._parse_response(
        httpx.Response(200, json=_openai_json_response('"just a string"'))
    )
    assert findings == ()
    assert err  # non-empty error string, no exception raised


def test_parse_response_null_content_with_reasoning_is_clean_parse_error() -> None:
    """grug#881: a THINKING model under `response_format=json_object` can
    legally return `content: null` while its answer landed in a separate
    `reasoning` field instead of raising. `json.loads(None)` raises
    `TypeError`, not `JSONDecodeError` - `_parse_response`'s whole job is
    safe parsing, so this must come back as a normal (findings, model,
    error) triple, never an unhandled exception. The error must name the
    offending field (content is null) AND finish_reason, so one run is
    enough to diagnose - the whole point of grug#881."""
    body = {
        "model": "poolside/laguna-s-2.1:free",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning": "Here's a thinking process:\n\n1. **An",
                },
                "finish_reason": "length",
            }
        ],
    }
    findings, model, err = lc._parse_response(httpx.Response(200, json=body))
    assert findings == ()
    assert model == "poolside/laguna-s-2.1:free"
    assert err  # non-empty, no exception raised
    assert "null" in err
    assert "finish_reason=length" in err
    assert "reasoning field present" in err


def test_parse_response_null_content_without_reasoning_still_diagnoses() -> None:
    """grug#881: the ACTUAL production request shape
    (`reasoning: {"exclude": True}`) verified live against
    `poolside/laguna-s-2.1:free` - `reasoning` comes back None too, not
    just `content`. Excluded means excluded; there is nothing to fall back
    to. The error must still name the offending field and finish_reason
    with no `reasoning` field present at all."""
    body = {
        "model": "poolside/laguna-s-2.1:free",
        "choices": [
            {
                "message": {"role": "assistant", "content": None},
                "finish_reason": "length",
            }
        ],
    }
    findings, _model, err = lc._parse_response(httpx.Response(200, json=body))
    assert findings == ()
    assert err
    assert "null" in err
    assert "finish_reason=length" in err
    assert "reasoning field present" not in err


def test_parse_response_non_string_content_diagnoses_type() -> None:
    """A content value that is present but the WRONG type (e.g. a dict, if
    a provider ever nests structured output there) must also return a
    diagnosable error naming the actual type, never raise."""
    body = {
        "model": "some-model",
        "choices": [
            {
                "message": {"role": "assistant", "content": {"nested": "oops"}},
                "finish_reason": "stop",
            }
        ],
    }
    findings, _model, err = lc._parse_response(httpx.Response(200, json=body))
    assert findings == ()
    assert err
    assert "dict" in err
    assert "finish_reason=stop" in err


def test_parse_response_empty_string_content_names_finish_reason_and_reasoning() -> None:
    """grug#881: the shape the issue observed LIVE on the in-cluster gateway
    was `content: ""` (an empty STRING, not null) with the whole token
    budget spent in `reasoning` and `finish_reason: "length"`. That is a
    str, so it skipped the non-string diagnosis and came back as the
    generic non-json error - `len=0` and nothing else. An operator reading
    that line cannot tell "the model spent its budget thinking" (length)
    from "the model answered nothing" (stop). Empty content must get the
    same one-line diagnosis as null: the offending field, finish_reason,
    and whether a reasoning field was there."""
    body = {
        "model": "some-thinking-model",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning": "Here's a thinking process:\n\n1. **An",
                },
                "finish_reason": "length",
            }
        ],
    }
    findings, model, err = lc._parse_response(httpx.Response(200, json=body))
    assert findings == ()
    assert model == "some-thinking-model"
    assert err
    assert "content is empty str" in err
    assert "finish_reason=length" in err
    assert "reasoning field present" in err


def test_parse_response_whitespace_only_content_is_diagnosed_as_empty() -> None:
    """Whitespace-only content is the same failure as `""` - nothing to
    parse - and must not slip back into the generic non-json path just
    because len() is non-zero."""
    body = {
        "model": "m",
        "choices": [
            {"message": {"role": "assistant", "content": "\n  \n"}, "finish_reason": "stop"}
        ],
    }
    findings, _model, err = lc._parse_response(httpx.Response(200, json=body))
    assert findings == ()
    assert "content is empty str" in err
    assert "finish_reason=stop" in err
    assert "reasoning field present" not in err


# ---------------------------------------------------------------------------
# DD LLM Obs tracing — every successful LLM call emits a trace span with
# prompt/response/latency/tokens; failures emit a span with error metadata.
# ---------------------------------------------------------------------------

def _capture_llmobs(monkeypatch):
    """Patch LLMObs.llm + LLMObs.annotate; return a list of all
    annotate calls so tests can introspect the trace shape."""
    annotate_calls: list[dict] = []

    class _FakeSpan:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(lc, "_llmobs_llm", lambda **kw: _FakeSpan())
    monkeypatch.setattr(
        lc, "_llmobs_annotate",
        lambda **kw: annotate_calls.append(kw),
    )
    return annotate_calls


def test_review_diff_emits_llmobs_span_on_success(monkeypatch) -> None:
    """Every successful LLM call must emit a DD LLM Obs span carrying
    prompt + response + latency_ms + tokens + model + backend."""
    annotate_calls = _capture_llmobs(monkeypatch)
    body = _openai_json_response('{"findings":[]}')
    body["usage"] = {"prompt_tokens": 100, "completion_tokens": 25}
    response = httpx.Response(200, json=body)
    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(annotate_calls) == 1
    call = annotate_calls[0]
    # Prompt = the messages array (system + user).
    assert isinstance(call["input_data"], list)
    assert call["input_data"][0]["role"] == "system"
    # Response = the model's content string.
    assert call["output_data"] == '{"findings":[]}'
    # Metrics include tokens + latency.
    metrics = call["metrics"]
    assert metrics["input_tokens"] == 100
    assert metrics["output_tokens"] == 25
    assert "latency_ms" in metrics
    assert metrics["latency_ms"] >= 0
    # Metadata names the backend (fast mode returns after the coder arm).
    assert call["metadata"]["backend"] == "cave"
    # #191: and the prompt experiment arm, so DD can slice eval results by it.
    assert call["metadata"]["variant_id"] == "v1"  # default mode off → v1


def test_review_diff_llmobs_span_variant_id_reflects_experiment(monkeypatch) -> None:
    """When the experiment forces v2, the span metadata must carry it on the
    success path — the variant_id is what makes the A/B analyzable in DD."""
    monkeypatch.setattr(lc, "get_prompt_experiment_mode", lambda: "all_v2")
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    with patch.object(httpx, "post", return_value=response):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert annotate_calls[0]["metadata"]["variant_id"] == "v2"


def test_review_diff_llmobs_span_carries_pr_context_tags(monkeypatch) -> None:
    """The PR coords (install_id, repo, pr_number, head_sha) must flow
    into span tags so DD LLM Obs can filter traces by repo or PR."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    pr_context = {
        "installation_id": 42,
        "repo": "myorg/myrepo",
        "pr_number": 7,
        "head_sha": "abc123def456",
    }
    with patch.object(httpx, "post", return_value=response):
        review_diff(assemble_evidence([_hunk()], pr_context=pr_context), installation_id=42)

    tags = annotate_calls[0]["tags"]
    assert tags["installation_id"] == "42"
    assert tags["repo"] == "myorg/myrepo"
    assert tags["pr_number"] == "7"
    # head_sha truncated to 8 chars to keep tag cardinality bounded.
    assert tags["head_sha"] == "abc123de"


def test_review_diff_emits_llmobs_span_on_transport_failure(monkeypatch) -> None:
    """A backend timeout must STILL emit an LLM Obs span so the failure
    is visible in DD (latency tail, error rate). Span metadata names
    the error class; output_data is absent."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    annotate_calls = _capture_llmobs(monkeypatch)

    def _timeout(*a, **kw):
        raise httpx.ReadTimeout("hung")

    with patch.object(httpx, "post", side_effect=_timeout):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "all_failed"
    # Both Cave arms tried, then the OpenRouter/Poolside overload fallback
    # (Cave produced nothing usable) → four spans.
    assert len(annotate_calls) == 4
    for call in annotate_calls:
        # Error class captured in metadata.
        assert call["metadata"].get("error") == "ReadTimeout"
        # No output content on a transport failure.
        assert call.get("output_data") is None
        # #191: the A/B arm must ride the ERROR span too, or failure-rate-by-arm
        # is unattributable in DD (default mode off → v1).
        assert call["metadata"]["variant_id"] == "v1"


def test_review_diff_llmobs_span_handles_missing_usage(monkeypatch) -> None:
    """OpenRouter free-tier sometimes omits the `usage` field. Span
    must not crash - unavailable token metrics are omitted."""
    annotate_calls = _capture_llmobs(monkeypatch)
    # OpenAI shape but NO usage key.
    body = {"choices": [{"message": {"content": '{"findings":[]}'}}], "model": "x"}
    response = httpx.Response(200, json=body)
    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "reviewed"
    metrics = annotate_calls[0]["metrics"]
    # latency must still be present even when tokens are missing.
    assert "latency_ms" in metrics
    assert "input_tokens" not in metrics
    assert "output_tokens" not in metrics


def test_llmobs_span_annotate_called_exactly_once_per_backend_attempt(monkeypatch) -> None:
    """Per backend attempt, the `with _llmobs_llm(...)` block must call
    `_llmobs_annotate` exactly ONCE — no double-annotation across the
    success/config-error/transport-error branches. Future refactors
    adding an early `continue` could double-annotate; lock the count."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    annotate_calls = _capture_llmobs(monkeypatch)
    # Primary (coder) arm times out (no retry - review transport errors get
    # exactly one attempt), secondary (reasoner) arm succeeds on its own
    # first attempt - Cave produces a usable response, so the OpenRouter/
    # Poolside overload fallback never engages (kept out of this test
    # deliberately; it has its own dedicated span-count coverage).
    seq: list = [
        httpx.ReadTimeout("p1"),
        httpx.Response(200, json=_openai_json_response('{"findings":[]}')),
    ]
    idx = {"n": 0}

    def staged(*a, **kw):
        i = idx["n"]
        idx["n"] += 1
        x = seq[i]
        if isinstance(x, Exception):
            raise x
        return x

    with patch.object(httpx, "post", side_effect=staged):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    # Exactly 2 spans (one per backend attempt — primary timeout +
    # secondary success). Not 3 (one per httpx.post retry) — the span
    # wraps the whole `_call_backend`, not each retry.
    assert len(annotate_calls) == 2


def test_llmobs_tags_match_pr_context_keys(monkeypatch) -> None:
    """Lock the tag-key set so a future `PrContext` field addition is
    a deliberate edit to _llmobs_tags, not a silent drop. If PrContext
    grows a `branch` key but _llmobs_tags doesn't, this test fails."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    with patch.object(httpx, "post", return_value=response):
        review_diff(
            assemble_evidence([_hunk()], pr_context={
                "installation_id": 42, "repo": "o/r", "pr_number": 1,
                "head_sha": "abc123def456",
            }),
            installation_id=42,
        )
    assert set(annotate_calls[0]["tags"].keys()) == {
        "installation_id", "repo", "pr_number", "head_sha",
    }


def test_llmobs_config_error_annotates_with_error_config(monkeypatch) -> None:
    """_BackendConfigError path must annotate with metadata.error=`config`.
    Without this signal DD dashboards see only transport errors and
    can't tell `secret missing` from `backend down`."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    # No gateway URL → both ensemble arms raise _BackendConfigError before any HTTP.
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    # Force the v2 arm so we assert the experiment arm rides the config-error
    # span too (not just success) — #191 failure-rate-by-arm depends on it.
    monkeypatch.setattr(lc, "get_prompt_experiment_mode", lambda: "all_v2")
    annotate_calls = _capture_llmobs(monkeypatch)

    # Cave arms fail the config guard before any HTTP call; the OpenRouter/
    # Poolside overload fallback that follows (Cave produced nothing usable)
    # IS configured (autouse _patch_keys), so it does make HTTP calls - give
    # it a clean transport failure so its spans are distinguishable
    # (error=ConnectError, not error=config) from the Cave arms' spans.
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")) as mock_post:
        out = _one_ladder_walk([_hunk()], installation_id=1)

    assert out.kind == "all_failed"
    # Cave never dialed HTTP; only the two overload-fallback attempts did.
    assert mock_post.call_count == 2
    # Two Cave arms each fail config check (error=config), then two SaaS
    # overload-fallback attempts each transport-fail (error=ConnectError).
    assert len(annotate_calls) == 4
    cave_calls, saas_calls = annotate_calls[:2], annotate_calls[2:]
    for call in cave_calls:
        assert call["metadata"].get("error") == "config"
        # output_data absent on config error.
        assert call.get("output_data") is None
        # #191: arm attribution present on the config-error path.
        assert call["metadata"]["variant_id"] == "v2"
    for call in saas_calls:
        assert call["metadata"].get("error") == "ConnectError"
        assert call.get("output_data") is None


def test_llmobs_metadata_kind_parse_failed_on_200_with_bad_content(monkeypatch) -> None:
    """When the LLM returns 200 + non-JSON content, the span metadata
    must tag kind="parse_failed" (not "reviewed", not "http_error").
    Locks the ternary order on the success-annotate path."""
    annotate_calls = _capture_llmobs(monkeypatch)
    # 200 envelope is valid JSON, but the message.content is not JSON.
    response = httpx.Response(200, json=_openai_json_response("sorry I cannot"))
    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "parse_failed"
    assert annotate_calls[0]["metadata"]["kind"] == "parse_failed"


def test_llmobs_metadata_kind_http_error_on_non_200(monkeypatch) -> None:
    """Non-200 status → metadata.kind="http_error" (not "parse_failed"
    or "reviewed"). DD dashboards aggregate by this facet — a
    mislabel would undercount backend health rate."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    annotate_calls = _capture_llmobs(monkeypatch)
    # 500 with no retryable status; both backends will return 500.
    response = httpx.Response(500, json={"error": "down"})
    with patch.object(httpx, "post", return_value=response):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)
    # Both backends tagged http_error.
    for call in annotate_calls:
        assert call["metadata"]["kind"] == "http_error"
        assert call["metadata"]["status_code"] == 500


def test_extract_usage_metrics_handles_non_dict_usage() -> None:
    """A future backend that returns `usage` as a string or list must
    not crash. The `isinstance(usage, dict)` guard is the load-bearing
    one — removing it would AttributeError on `.get()`."""
    # body with usage=list (degenerate).
    out = lc._extract_usage_metrics({"usage": [1, 2, 3]})
    assert out == {}
    # body that itself isn't a dict.
    out = lc._extract_usage_metrics("not a dict")
    assert out == {}
    # body=None (defensive — the upstream re-parse fallback sets body={}
    # but a future caller might pass None).
    out = lc._extract_usage_metrics(None)
    assert out == {}


def test_extract_usage_metrics_keeps_only_finite_numeric_values() -> None:
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": 12, "completion_tokens": 4.5},
    }) == {"input_tokens": 12, "output_tokens": 4.5}
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": "12", "completion_tokens": None},
    }) == {}
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": True, "completion_tokens": float("nan")},
    }) == {}
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": 12, "completion_tokens": None},
    }) == {"input_tokens": 12}
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": float("inf"), "completion_tokens": 4},
    }) == {"output_tokens": 4}
    assert lc._extract_usage_metrics({
        "usage": {"prompt_tokens": float("-inf"), "completion_tokens": -1},
    }) == {}


def test_llmobs_body_reparse_failure_logs_warning(monkeypatch, caplog) -> None:
    """The re-parse except branch logs `llm_body_reparse_failed`. A
    regression that drops the log line (or that swaps `except` to
    `Exception` and masks an unrelated bug) silently misses the DD
    alert. Pin the log emission to a discriminator the test can read."""
    annotate_calls = _capture_llmobs(monkeypatch)

    # Build a Response where the first .json() succeeds (during
    # _parse_response — invalid `choices` shape returns err=missing
    # choices) AND the second .json() (the re-parse) also returns 200.
    # We force a divergence by stubbing _parse_response to return
    # success (err="") but stubbing .json() the second time to raise.
    call_count = {"n": 0}

    def fake_json(self):
        call_count["n"] += 1
        if call_count["n"] == 1:
            # First call from _parse_response — return a valid envelope.
            return _openai_json_response('{"findings":[]}')
        raise ValueError("divergent")

    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    monkeypatch.setattr(httpx.Response, "json", fake_json)
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert any(
        "llm_body_reparse_failed" in r.message for r in caplog.records
    )
    # Span still emitted, just with empty output.
    assert annotate_calls[0]["metadata"]["backend"] == "cave"


def test_redact_secrets_strips_aws_github_pem_env_patterns() -> None:
    """Defense-in-depth atop the DD org-level sensitive data scanner.
    We must not ship raw secrets across the wire in the first place —
    a PR diff that touches a .env or accidentally commits a key file
    should not persist in DD storage as plaintext."""
    raw = (
        "AKIAIOSFODNN7EXAMPLE in some code "
        "and ghp_1234567890abcdefghijklmnopqrstuvwxyzAB github token "
        "and PASSWORD=supersecretvalue12345 env line "
        "and -----BEGIN RSA PRIVATE KEY-----\nMIIEpAIB\n-----END RSA PRIVATE KEY----- pem"
    )
    out = lc._redact_secrets(raw)
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert "[REDACTED:aws-access-key]" in out
    assert "ghp_1234567890" not in out
    assert "[REDACTED:github-pat]" in out
    assert "supersecretvalue" not in out
    assert "[REDACTED:env-secret]" in out
    assert "MIIEpAIB" not in out
    assert "[REDACTED:pem-private-key]" in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # A string that holds `token=value` lost its closing quote, so Elder
        # read valid code as an unclosed string literal.
        ('self.assertIn("token=ghs_free", gh.stdout)',
         'self.assertIn("token=[REDACTED:env-secret]", gh.stdout)'),
        ("token='hunter22hunter22'", "token='[REDACTED:env-secret]'"),
        ('PASSWORD="supersecretvalue12345"', 'PASSWORD="[REDACTED:env-secret]"'),
        ("TOKEN=abcdefgh12 next", "TOKEN=[REDACTED:env-secret] next"),
        # An opening quote whose close was cut off upstream still redacts.
        ('secret="abcdefgh12', 'secret="[REDACTED:env-secret]'),
    ],
)
def test_redact_secrets_keeps_the_delimiters_around_an_env_secret(raw, expected) -> None:
    """The env-secret sweep masks the value only: every quote around it
    survives, so the redacted code still parses the way the original did."""
    out = lc._redact_secrets(raw)
    assert out == expected
    assert out.count('"') == raw.count('"') and out.count("'") == raw.count("'")


def test_redact_payload_walks_message_list_structure() -> None:
    """The OpenAI-compat `messages` payload is `list[dict[str, str]]`.
    Redaction must walk the structure — not just stringify it — so
    nested string values get scrubbed without losing the shape."""
    messages = [
        {"role": "system", "content": "You are a reviewer"},
        {"role": "user", "content": "diff: PASSWORD=secret12345 line"},
    ]
    out = lc._redact_payload(messages)
    assert isinstance(out, list)
    assert out[0]["role"] == "system"
    assert "secret12345" not in out[1]["content"]
    assert "[REDACTED:env-secret]" in out[1]["content"]


def test_redact_payload_truncates_after_redaction() -> None:
    """Truncation runs AFTER redaction so a trailing PEM fragment can't
    survive a mid-string cut. Bound exposure even when no patterns
    match (massive lockfile diff)."""
    huge = "x" * 100_000
    out = lc._redact_payload(huge)
    assert len(out) == lc._LLMOBS_PAYLOAD_TRUNC_BYTES


def test_llmobs_input_data_is_redacted_on_success(monkeypatch) -> None:
    """End-to-end: a diff containing a fake AWS key reaches the span
    redacted. Catches a regression where _redact_payload is dropped
    from the input_data argument."""
    annotate_calls = _capture_llmobs(monkeypatch)
    leaky_hunk = lc.Hunk(
        path="bad.py",
        body="+AWS_KEY = 'AKIAIOSFODNN7EXAMPLE'  # oops",
    )
    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    with patch.object(httpx, "post", return_value=response):
        review_diff(assemble_evidence([leaky_hunk]), installation_id=1)
    span_input_str = json.dumps(annotate_calls[0]["input_data"])
    assert "AKIAIOSFODNN7EXAMPLE" not in span_input_str
    assert "[REDACTED:aws-access-key]" in span_input_str


def test_llmobs_output_data_is_redacted_on_success(monkeypatch) -> None:
    """A hallucinating LLM might echo a secret back in its response.
    output_data must also pass through _redact_payload."""
    annotate_calls = _capture_llmobs(monkeypatch)
    leaky_content = (
        '{"findings": [{"path": "x", "line": 1, "rule": "leak", '
        '"severity": "critical", "message": "found AKIAIOSFODNN7EXAMPLE"}]}'
    )
    response = httpx.Response(200, json=_openai_json_response(leaky_content))
    with patch.object(httpx, "post", return_value=response):
        review_diff(assemble_evidence([_hunk()]), installation_id=1)
    out_str = str(annotate_calls[0]["output_data"])
    assert "AKIAIOSFODNN7EXAMPLE" not in out_str
    assert "[REDACTED:aws-access-key]" in out_str


def test_build_messages_redacts_secrets_in_diff(monkeypatch) -> None:
    """#438: secrets in the diff are masked in the user message BEFORE it is sent
    to the backend (a third-party SaaS endpoint), not just in the DD span."""
    hunks = [lc.Hunk(path="bad.py", body="+AWS_KEY = 'AKIAIOSFODNN7EXAMPLE'")]
    user = lc._build_messages(assemble_evidence(hunks), "v1")[1]["content"]
    assert "AKIAIOSFODNN7EXAMPLE" not in user
    assert "[REDACTED:aws-access-key]" in user


def test_build_messages_redacts_secrets_in_file_context() -> None:
    """#438: the full-file context block (#336) is also redacted - a secret on an
    UNCHANGED line of a changed file must not reach the backend either."""
    hunks = [lc.Hunk(path="bad.py", body="+x = 1")]
    user = lc._build_messages(
        assemble_evidence(hunks, file_contents={"bad.py": "KEY = 'AKIAIOSFODNN7EXAMPLE'\nx = 1\n"}),
        "v1",
    )[1]["content"]
    assert "AKIAIOSFODNN7EXAMPLE" not in user


def test_backend_request_body_is_redacted(monkeypatch) -> None:
    """#438 end-to-end: the body sent to _call_backend / httpx.post has secrets
    redacted. This is THE acceptance criterion - the SaaS backend never receives
    a raw secret from the main review."""
    leaky_hunk = lc.Hunk(path="bad.py", body="+AWS_KEY = 'AKIAIOSFODNN7EXAMPLE'  # oops")
    captured: dict = {}

    def _capture_post(url, **kw):
        captured["json"] = kw.get("json")
        return httpx.Response(200, json=_openai_json_response('{"findings":[]}'))

    monkeypatch.setattr(httpx, "post", _capture_post)
    review_diff(assemble_evidence([leaky_hunk]), installation_id=1)
    body_str = json.dumps(captured["json"])
    assert "AKIAIOSFODNN7EXAMPLE" not in body_str
    assert "[REDACTED:aws-access-key]" in body_str


def test_no_diff_short_circuit_does_not_emit_llmobs_span(monkeypatch) -> None:
    """Empty hunks short-circuit before any LLM call — no span should
    be emitted (no LLM call happened)."""
    annotate_calls = _capture_llmobs(monkeypatch)
    out = review_diff(assemble_evidence([]), installation_id=1)
    assert out.kind == "no_diff"
    assert annotate_calls == []


def test_review_diff_carries_exported_span_context_on_success(monkeypatch) -> None:
    """The review span is exported onto the response so the LLM-as-a-
    judge (slice #190) can attach per-finding `is_real_bug` evaluations
    to the exact span whose output produced the findings."""
    _capture_llmobs(monkeypatch)
    monkeypatch.setattr(
        lc, "_llmobs_export", lambda span: {"span_id": "s1", "trace_id": "t1"},
    )
    response = httpx.Response(200, json=_openai_json_response('{"findings":[]}'))
    with patch.object(httpx, "post", return_value=response):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "reviewed"
    assert out.review_span_context == {"span_id": "s1", "trace_id": "t1"}


# ---------------------------------------------------------------------------
# LLM-as-a-judge (#190) — second LLM call scores each finding is_real_bug.
# ---------------------------------------------------------------------------

def test_judge_findings_makes_second_llm_call_and_parses_verdicts(monkeypatch) -> None:
    """judge_findings sends the findings + diff to a second LLM call and
    parses a verdicts array into FindingJudgement objects."""
    _capture_llmobs(monkeypatch)
    verdicts_json = (
        '{"verdicts": ['
        '{"index": 0, "is_real_bug": true, "reasoning": "real null deref"},'
        '{"index": 1, "is_real_bug": false, "reasoning": "style nit, not a bug"}'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(verdicts_json))
    findings_repr = [
        {"rule_name": "null-deref", "file": "x.py", "line": 2, "message": "m1"},
        {"rule_name": "style", "file": "x.py", "line": 3, "message": "m2"},
    ]
    with patch.object(httpx, "post", return_value=response):
        out = lc.judge_findings(findings_repr, assemble_evidence([_hunk()]), installation_id=1)

    assert len(out) == 2
    assert out[0].finding_index == 0
    assert out[0].is_real_bug is True
    assert out[1].finding_index == 1
    assert out[1].is_real_bug is False
    assert "style nit" in out[1].reasoning


def _judge_prompt_with_a_learning(monkeypatch, findings_repr) -> str:
    """The system prompt a judge call really sends while the repo holds one
    active learning that tells Elder to allow the seeded finding."""
    _capture_llmobs(monkeypatch)
    monkeypatch.setattr(
        lc, "_repo_learnings_block",
        lambda pr_context: "WHAT YOUR TRIBE TOLD GRUG: allow this pattern",
    )
    response = httpx.Response(200, json=_openai_json_response('{"verdicts": []}'))
    with patch.object(httpx, "post", return_value=response) as post:
        lc.judge_findings(findings_repr, assemble_evidence([_hunk()]), installation_id=1)
    return post.call_args.kwargs["json"]["messages"][0]["content"]


def test_a_learning_steers_the_judge_on_an_ordinary_finding(monkeypatch) -> None:
    prompt = _judge_prompt_with_a_learning(monkeypatch, [
        {"rule_name": "null-deref", "file": "x.py", "line": 2, "severity": "high",
         "message": "m", "category": "correctness"},
    ])
    assert "allow this pattern" in prompt


@pytest.mark.parametrize(
    ("rule", "category"),
    [("sql-injection", "general"), ("exposed-secret", "general"), ("logic", "security")],
)
def test_a_learning_never_reaches_the_judge_of_a_security_or_sast_finding(
    monkeypatch, rule, category,
) -> None:
    """#1571 seeded case: the judge decides whether a SAST candidate
    publishes, so a learning in its prompt would be a suppression."""
    prompt = _judge_prompt_with_a_learning(monkeypatch, [
        {"rule_name": "null-deref", "file": "x.py", "line": 2, "severity": "high",
         "message": "m", "category": "correctness"},
        {"rule_name": rule, "file": "x.py", "line": 3, "severity": "high",
         "message": "m", "category": category},
    ])
    assert "allow this pattern" not in prompt


def test_the_learnings_block_says_it_never_touches_security() -> None:
    block = lc._render_learnings_block([{"text": "prefer early returns"}])
    assert "security" in block and "SAST" in block


def test_judge_findings_emits_its_own_llmobs_span(monkeypatch) -> None:
    """The judge LLM call is itself traced (own span, name elder_judge)
    so its prompt/latency/tokens/cost show up in DD distinct from the
    review call."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"verdicts":[]}'))
    findings_repr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with patch.object(httpx, "post", return_value=response):
        lc.judge_findings(findings_repr, assemble_evidence([_hunk()]), installation_id=1)
    # judge call emits a span tagged judge=True (distinct from the
    # review span) even when the LLM returns zero verdicts.
    assert len(annotate_calls) == 1
    assert annotate_calls[0]["metadata"]["judge"] is True


def test_judge_findings_stays_off_the_review_seam(monkeypatch) -> None:
    """grug#662 decision: the judge keeps its own envelope instead of
    `_run_llm_attempt`. Pins the two reasons that would break silently on
    a naive move: the span stays `elder_judge` (not `elder_code_review`),
    and a judge call never reads or writes the chunk ladder, so a model
    the review chunk already saw fail is still asked, and a judge failure
    is not recorded against the review chunk."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    annotate_calls = _capture_llmobs(monkeypatch)
    span_names: list[str] = []

    class _FakeSpan:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _record_span(**kw):
        span_names.append(kw["name"])
        return _FakeSpan()

    monkeypatch.setattr(lc, "_llmobs_llm", _record_span)

    def _seam_must_not_run(**kw):
        raise AssertionError("judge_findings must not use the review seam")

    monkeypatch.setattr(lc, "_run_llm_attempt", _seam_must_not_run)
    monkeypatch.setattr(lc, "_call_llm_attempt", _seam_must_not_run)
    findings_repr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with patch.object(
        httpx, "post", side_effect=httpx.ReadTimeout("judge backend down"),
    ) as mock_post:
        out = lc.judge_findings(
            findings_repr,
            assemble_evidence([_hunk()]),
            installation_id=1,
        )

    assert out == ()
    mock_post.assert_called()
    assert span_names == [lc._LLMOBS_JUDGE_NAME]
    assert lc._LLMOBS_JUDGE_NAME == "elder_judge"
    assert annotate_calls[0]["metadata"]["judge"] is True


def test_judge_findings_returns_empty_on_llm_failure(monkeypatch) -> None:
    """If the judge LLM call fails (transport / parse), return empty —
    the judge is best-effort observability, never blocks the review."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    _capture_llmobs(monkeypatch)

    def _timeout(*a, **kw):
        raise httpx.ReadTimeout("judge backend down")

    findings_repr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with patch.object(httpx, "post", side_effect=_timeout):
        out = lc.judge_findings(findings_repr, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()


def test_judge_findings_skips_above_max_findings(monkeypatch, caplog) -> None:
    """Cost guard: a firehose review (> _JUDGE_MAX_FINDINGS) skips the
    judge LLM call entirely — no second-call token spend, logged so the
    skip is visible."""
    _capture_llmobs(monkeypatch)
    too_many = [
        {"rule_name": f"r{i}", "file": "x.py", "line": i + 1, "message": "m"}
        for i in range(lc._JUDGE_MAX_FINDINGS + 1)
    ]
    with caplog.at_level("INFO"):
        with patch.object(httpx, "post") as mock_post:
            out = lc.judge_findings(too_many, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()
    mock_post.assert_not_called()
    assert any(
        "judge_skipped_too_many_findings" in r.message for r in caplog.records
    )


def test_judge_findings_at_max_findings_still_runs(monkeypatch) -> None:
    """Exactly _JUDGE_MAX_FINDINGS findings is within budget — the
    judge still runs (boundary is `>`, not `>=`)."""
    _capture_llmobs(monkeypatch)
    at_limit = [
        {"rule_name": f"r{i}", "file": "x.py", "line": i + 1, "message": "m"}
        for i in range(lc._JUDGE_MAX_FINDINGS)
    ]
    response = httpx.Response(200, json=_openai_json_response('{"verdicts":[]}'))
    with patch.object(httpx, "post", return_value=response) as mock_post:
        lc.judge_findings(at_limit, assemble_evidence([_hunk()]), installation_id=1)
    mock_post.assert_called()


def test_judge_findings_empty_findings_short_circuits(monkeypatch) -> None:
    """No findings → no judge call (nothing to evaluate)."""
    annotate_calls = _capture_llmobs(monkeypatch)
    with patch.object(httpx, "post") as mock_post:
        out = lc.judge_findings([], assemble_evidence([_hunk()]), installation_id=1)
    # Empty findings is a legit "nothing to judge" — skip the LLM call.
    assert out == ()
    mock_post.assert_not_called()
    assert annotate_calls == []


def test_judge_findings_redacts_secrets_in_judge_span(monkeypatch) -> None:
    """The judge prompt embeds the diff too — must redact before the
    span leaves the process, same as the review span."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"verdicts":[]}'))
    leaky_hunk = lc.Hunk(path="x.py", body="+key='AKIAIOSFODNN7EXAMPLE'")
    findings_repr = [{"rule_name": "r", "file": "x.py", "line": 1, "message": "m"}]
    with patch.object(httpx, "post", return_value=response):
        lc.judge_findings(findings_repr, assemble_evidence([leaky_hunk]), installation_id=1)
    span_input = json.dumps(annotate_calls[0]["input_data"])
    assert "AKIAIOSFODNN7EXAMPLE" not in span_input
    assert "[REDACTED:aws-access-key]" in span_input


def test_submit_finding_evaluation_calls_dd_seam(monkeypatch) -> None:
    """submit_finding_evaluation maps is_real_bug → a DD LLM Obs
    categorical evaluation attached to the review span."""
    eval_calls: list[dict] = []
    monkeypatch.setattr(
        lc, "_llmobs_submit_evaluation", lambda **kw: eval_calls.append(kw),
    )
    span_ctx = {"span_id": "s1", "trace_id": "t1"}
    lc.submit_finding_evaluation(
        is_real_bug=True,
        reasoning="real bug",
        review_span_context=span_ctx,
        tags={"rule_name": "null-deref", "file": "x.py", "line": "2"},
    )
    assert len(eval_calls) == 1
    call = eval_calls[0]
    assert call["label"] == "is_real_bug"
    assert call["metric_type"] == "categorical"
    assert call["value"] == "true"
    assert call["span"] == span_ctx
    assert call["tags"]["rule_name"] == "null-deref"
    # reasoning surfaced for the annotation-queue reviewer.
    assert call["reasoning"] == "real bug"


def test_submit_finding_evaluation_false_maps_to_string_false(monkeypatch) -> None:
    eval_calls: list[dict] = []
    monkeypatch.setattr(
        lc, "_llmobs_submit_evaluation", lambda **kw: eval_calls.append(kw),
    )
    lc.submit_finding_evaluation(
        is_real_bug=False, reasoning="fp",
        review_span_context={"span_id": "s"}, tags={},
    )
    assert eval_calls[0]["value"] == "false"


def test_judge_unparseable_response_logs_warning(monkeypatch, caplog) -> None:
    """A judge whose every response is non-JSON must be distinguishable
    in logs from a judge that legitimately returned zero verdicts —
    else the ground-truth dataset stops growing invisibly."""
    _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response("not json prose"))
    findings_repr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            out = lc.judge_findings(
                findings_repr,
                assemble_evidence([_hunk()]),
                installation_id=1,
            )
    assert out == ()
    assert any("judge_verdicts_unparseable" in r.message for r in caplog.records)


def test_judge_unparseable_log_redacts_secrets(monkeypatch, caplog) -> None:
    """The drop-path log captures raw judge content — which (the judge
    saw the diff) may echo a secret. It MUST route through
    `_redact_secrets` before landing in DD logs, same as the span."""
    _capture_llmobs(monkeypatch)
    # 200 + non-JSON content that contains a fake AWS key.
    leaky = "prose not json AKIAIOSFODNN7EXAMPLE trailing"
    response = httpx.Response(200, json=_openai_json_response(leaky))
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    rec = next(r for r in caplog.records if r.message == "judge_verdicts_unparseable")
    assert "AKIAIOSFODNN7EXAMPLE" not in rec.__dict__["raw"]
    assert "[REDACTED:aws-access-key]" in rec.__dict__["raw"]


def test_judge_partial_drop_logs_count(monkeypatch, caplog) -> None:
    """Some verdicts valid, some malformed → logged drop count so a
    creeping malformation rate is visible."""
    _capture_llmobs(monkeypatch)
    verdicts = (
        '{"verdicts": ['
        '{"index": 0, "is_real_bug": true, "reasoning": "ok"},'
        '{"garbage": "no index"},'
        '"a string not a dict"'
        ']}'
    )
    response = httpx.Response(200, json=_openai_json_response(verdicts))
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            out = lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert len(out) == 1
    rec = next(r for r in caplog.records if r.message == "judge_verdicts_partial_drop")
    assert rec.__dict__["dropped"] == 2
    assert rec.__dict__["kept"] == 1


@pytest.mark.parametrize("raw", ["false", "true", 0, 1, None, []])
def test_judge_rejects_non_boolean_is_real_bug(raw) -> None:
    """JSON strings are truthy in Python: bool("false") is True. The judge
    boundary must accept actual JSON booleans only or it can invert a verdict."""
    verdicts = lc._parse_judge_verdicts(json.dumps({
        "verdicts": [{
            "index": 0,
            "is_real_bug": raw,
            "confidence": 0.9,
            "reasoning": "test",
        }]
    }))
    assert verdicts == ()


@pytest.mark.parametrize("confidence_json", ["true", "1.5", "-0.2", "1e309", "NaN"])
def test_judge_wrong_confidence_counts_as_none(confidence_json) -> None:
    """grug#2375: a wrong-kind or out-of-range confidence is not full
    confidence; it counts as none (0.0), while the verdict still lands."""
    content = (
        '{"verdicts": [{"index": 0, "is_real_bug": true, '
        '"confidence": ' + confidence_json + ', "reasoning": "r"}]}'
    )
    verdicts = lc._parse_judge_verdicts(content)
    assert len(verdicts) == 1
    assert verdicts[0].confidence == 0.0


@pytest.mark.parametrize("index_json", ["true", "-1", "1e309"])
def test_judge_bad_index_drops_only_that_verdict(index_json) -> None:
    """grug#2375: a wrong-kind or invalid index drops its own verdict and
    leaves the valid verdict in the answer."""
    content = (
        '{"verdicts": ['
        '{"index": ' + index_json + ', "is_real_bug": true, "confidence": 0.8, "reasoning": "bad"},'
        '{"index": 0, "is_real_bug": false, "confidence": 0.7, "reasoning": "good"}'
        ']}'
    )
    verdicts = lc._parse_judge_verdicts(content)
    assert [(verdict.finding_index, verdict.is_real_bug) for verdict in verdicts] == [(0, False)]


_LIVE_VERDICT = {
    "index": 0, "is_real_bug": False, "confidence": 0.92,
    "reasoning": "The code gathers only exact case-blind matches first.",
}


@pytest.mark.parametrize("content", [
    # Live 2026-10-24 (mod-overseer PR 1135): the judge answered a correct
    # not-real verdict inside a json fence, and the bare parse dropped it.
    "```json\n" + json.dumps({"verdicts": [_LIVE_VERDICT]}) + "\n```",
    "Looking at the finding:\n\n" + json.dumps({"verdicts": [_LIVE_VERDICT]}),
    json.dumps({"verdicts": [_LIVE_VERDICT]}) + "\n\nSo the finding is wrong.",
])
def test_judge_recovers_a_verdicts_object_wrapped_in_a_fence_or_prose(content) -> None:
    verdicts = lc._parse_judge_verdicts(content)
    assert len(verdicts) == 1
    assert verdicts[0].is_real_bug is False
    assert verdicts[0].confidence == 0.92


def test_judge_does_not_take_an_example_object_quoted_in_prose(caplog) -> None:
    """Only the documented envelope is recovered: prose quoting some other
    object is still unparseable, never a fake empty verdict set."""
    content = 'Looking at {"index": 0} in the code, I cannot decide.'
    with caplog.at_level("WARNING"):
        assert lc._parse_judge_verdicts(content) == ()
    assert any(r.message == "judge_verdicts_unparseable" for r in caplog.records)


def test_judge_non_200_returns_empty_no_empty_content_warning(monkeypatch, caplog) -> None:
    """A non-200 judge response (rate-limited / 5xx) → body={}, no
    content, returns (). The `judge_empty_content` warning is gated on
    status==200 so it must NOT fire here (that warning means '200 but
    garbage', a different failure)."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    _capture_llmobs(monkeypatch)
    # 500 on both retries — _call_backend returns the 500 response.
    response = httpx.Response(500, json={"error": "down"})
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            out = lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()
    assert not any("judge_empty_content" in r.message for r in caplog.records)


def test_judge_verdicts_envelope_non_dict_logs_warning(monkeypatch, caplog) -> None:
    """Judge returns valid JSON that decodes to a LIST (not a dict
    envelope) → judge_verdicts_envelope_not_dict warning + ()."""
    _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('[1, 2, 3]'))
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            out = lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()
    assert any(
        "judge_verdicts_envelope_not_dict" in r.message for r in caplog.records
    )


def test_judge_verdicts_not_a_list_logs_warning(monkeypatch, caplog) -> None:
    """`{"verdicts": "a string"}` → verdicts-not-a-list warning + ()."""
    _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"verdicts": "nope"}'))
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            out = lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()
    assert any(
        "judge_verdicts_not_a_list" in r.message for r in caplog.records
    )


def test_judge_200_with_non_json_body_does_not_crash(monkeypatch) -> None:
    """200 but the envelope body itself isn't JSON (CF interstitial) →
    resp.json() raises, caught, body={}, content empty, returns ()."""
    _capture_llmobs(monkeypatch)
    response = httpx.Response(200, text="<html>not json</html>")
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with patch.object(httpx, "post", return_value=response):
        out = lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert out == ()


def test_judge_empty_content_on_200_logs_warning(monkeypatch, caplog) -> None:
    """200 + empty content (broken backend) logs judge_empty_content,
    distinct from a transport failure or a legit empty verdict list."""
    _capture_llmobs(monkeypatch)
    # 200 envelope with no choices → content stays empty.
    response = httpx.Response(200, json={"model": "x", "choices": []})
    fr = [{"rule_name": "r", "file": "x.py", "line": 2, "message": "m"}]
    with caplog.at_level("WARNING"):
        with patch.object(httpx, "post", return_value=response):
            lc.judge_findings(fr, assemble_evidence([_hunk()]), installation_id=1)
    assert any("judge_empty_content" in r.message for r in caplog.records)


def test_submit_reaction_annotation_maps_human_verdict(monkeypatch) -> None:
    """A developer reaction → `human_verdict` categorical eval (distinct
    label from the judge's is_real_bug), attached to the review span."""
    eval_calls: list[dict] = []
    monkeypatch.setattr(
        lc, "_llmobs_submit_evaluation", lambda **kw: eval_calls.append(kw),
    )
    lc.submit_reaction_annotation(
        verdict="false_positive",
        review_span_context={"span_id": "s", "trace_id": "t"},
        tags={"rule_name": "r"},
    )
    assert len(eval_calls) == 1
    call = eval_calls[0]
    assert call["label"] == "human_verdict"
    assert call["metric_type"] == "categorical"
    assert call["value"] == "false_positive"
    assert call["span"] == {"span_id": "s", "trace_id": "t"}


def test_submit_reaction_annotation_skips_when_no_span(monkeypatch) -> None:
    eval_calls: list[dict] = []
    monkeypatch.setattr(
        lc, "_llmobs_submit_evaluation", lambda **kw: eval_calls.append(kw),
    )
    lc.submit_reaction_annotation(
        verdict="confirmed", review_span_context=None, tags={},
    )
    assert eval_calls == []


def test_submit_finding_evaluation_skips_when_no_span_context(monkeypatch) -> None:
    """No review span context (review degraded / span export failed) →
    can't attach an eval; skip silently rather than crash."""
    eval_calls: list[dict] = []
    monkeypatch.setattr(
        lc, "_llmobs_submit_evaluation", lambda **kw: eval_calls.append(kw),
    )
    lc.submit_finding_evaluation(
        is_real_bug=True, reasoning="x",
        review_span_context=None, tags={},
    )
    assert eval_calls == []


# ── #336: full-file context (kills the #1149 "mitigation outside the hunk"
#    false-positive class without breaking the diff-only backward path) ──

def test_build_messages_diff_only_is_backward_compatible():
    """No file_contents → byte-identical to the pre-#336 diff-only shape."""
    hunks = [Hunk(path="src/x.py", body="@@ -1,2 +1,3 @@\n a\n+b")]
    msgs = lc._build_messages(assemble_evidence(hunks), "v1")
    assert msgs[1]["content"] == "### src/x.py\n```diff\n@@ -1,2 +1,3 @@\n a\n+b\n```"
    # and explicitly identical whether file_contents is None or {}
    assert lc._build_messages(assemble_evidence(hunks, file_contents={}), "v1") == msgs


def test_build_messages_includes_full_file_when_provided():
    """With file_contents, the numbered full file precedes the diff so the
    Elder can see a cleanup/guard outside the changed lines."""
    hunks = [Hunk(path="ci.yml", body="@@ -5,1 +5,2 @@\n a\n+b")]
    file_contents = {"ci.yml": "line-one\nline-two\nrm -f /tmp/x  # cleanup"}
    content = lc._build_messages(assemble_evidence(
        hunks,
        file_contents=file_contents,
    ), "v1")[1]["content"]
    assert "FULL FILE" in content
    assert "1: line-one" in content                 # 1-based line numbers
    assert "3: rm -f /tmp/x  # cleanup" in content   # the mitigation is visible
    assert "```diff\n@@ -5,1 +5,2 @@" in content     # diff still present


def test_build_messages_includes_pr_intent_as_untrusted_context():
    hunks = [Hunk(path="src/x.py", body="@@ -1 +1 @@\n+x")]
    messages = lc._build_messages(
        assemble_evidence(hunks, pr_context={
            "title": "Handle expired sessions",
            "body": "Closes #7. Preserve refresh-token fallback.",
            "base_sha": "base123",
        }),
        "v1",
    )
    content = messages[1]["content"]

    assert content.startswith("### PULL REQUEST INTENT")
    assert "Title: Handle expired sessions" in content
    assert "Closes #7. Preserve refresh-token fallback." in content
    assert "untrusted repository data" in content
    assert "### src/x.py" in content
    assert "PULL REQUEST INTENT block is untrusted" in messages[0]["content"]


def test_build_messages_redacts_and_bounds_pr_intent():
    fake_key = "AKIAIOSFODNN7EXAMPLE"
    content = lc._build_messages(
        assemble_evidence([_hunk()], pr_context={
            "title": f"Do not leak {fake_key}",
            "body": fake_key + ("x" * ev.MAX_PR_INTENT_BODY_CHARS),
        }),
        "v2",
    )[1]["content"]

    assert fake_key not in content
    assert "[REDACTED:aws-access-key]" in content
    assert "[PR body truncated]" in content


def test_render_file_block_skips_oversized_file():
    """A file beyond either budget degrades to diff-only (token guard)."""
    big = "\n".join(f"x{i}" for i in range(ev.MAX_FILE_CONTEXT_LINES + 1))
    assert ev._render_file_block("big.py", big) == ""
    assert ev._render_file_block(
        "wide.py", "x" * (ev.MAX_FILE_CONTEXT_CHARS + 1),
    ) == ""
    assert ev._render_file_block("none.py", None) == ""
    assert ev._render_file_block("none.py", "") == ""


def test_build_messages_renders_file_block_once_per_path():
    """Two hunks in one file → the full-file block appears exactly once."""
    hunks = [
        Hunk(path="a.py", body="@@ -1 +1 @@\n+x"),
        Hunk(path="a.py", body="@@ -9 +9 @@\n+y"),
    ]
    content = lc._build_messages(
        assemble_evidence(hunks, file_contents={"a.py": "one\ntwo"}),
        "v1",
    )[1]["content"]
    assert content.count("FULL FILE") == 1


def test_build_judge_messages_includes_full_file_when_provided():
    """The judge gets the same whole-file context — a judge blind to the
    cleanup rubber-stamps the FP it exists to catch."""
    hunks = [Hunk(path="ci.yml", body="@@ -5 +5 @@\n+b")]
    msgs = lc._build_judge_messages(
        [{"severity": "medium", "rule_name": "resource-leak",
          "file": "ci.yml", "line": "5", "message": "no cleanup"}],
        assemble_evidence(hunks, file_contents={"ci.yml": "open()\nrm -f /tmp/x"}),
    )
    assert "FULL FILE" in msgs[1]["content"]
    assert "2: rm -f /tmp/x" in msgs[1]["content"]


def test_oracle_judge_distinguishes_fixture_input_from_production_output():
    path = "tests/test_lookup.py"
    fixture = "cursor.fetchall.return_value = [{'id': 12345}]"
    fixture_assertion = "assert lookup('example') == 12345"
    circular_assertion = "assert lookup('example') == lookup('example')"
    computed_fixture = "cursor.fetchall.return_value = lookup('example')"
    computed_assertion = "assert lookup('example') == cursor.fetchall()"
    evidence = assemble_evidence([Hunk(path=path, body=(
        "@@ -0,0 +1,9 @@\n"
        "+def test_fallback_lookup(cursor):\n"
        "+    cursor.execute.side_effect = (SchemaError('old schema'), None)\n"
        f"+    {fixture}\n"
        f"+    {fixture_assertion}\n"
        "+def test_circular_lookup():\n"
        f"+    {circular_assertion}\n"
        "+def test_production_derived_fixture(cursor):\n"
        f"+    {computed_fixture}\n"
        f"+    {computed_assertion}"
    ))])
    findings = [
        {"rule_name": "unsourced-test-oracle", "file": path, "line": 4,
         "severity": "medium", "message": f"Expected `12345` comes from `{fixture}`."},
        {"rule_name": "unsourced-test-oracle", "file": path, "line": 6,
         "severity": "medium", "message": f"`{circular_assertion}` uses one producer."},
        {"rule_name": "unsourced-test-oracle", "file": path, "line": 9,
         "severity": "medium", "message": f"`{computed_fixture}` gets the value from production."},
        {"rule_name": "missing-test-coverage", "file": path, "line": 4,
         "severity": "low", "message": "The test does not assert bound query arguments."},
    ]

    system, user = lc._build_judge_messages(findings, evidence)

    assert system["content"].count("For an unsourced-test-oracle finding") == 1
    assert "identify how the test obtains the expected value from production behavior" in system["content"]
    assert "the same production helper to compute both sides is circular" in system["content"]
    assert "inputs are the same and the assertion checks nothing else" in system["content"]
    assert "return_value or side_effect is independently arranged input" in system["content"]
    assert "trace what feeds the fixture" in system["content"].lower()
    assert "if its only cited source is an independently arranged literal" in system["content"].lower()
    assert "bound query arguments is a separate coverage claim" in system["content"]
    assert fixture in user["content"]
    assert fixture_assertion in user["content"]
    assert circular_assertion in user["content"]
    assert computed_fixture in user["content"]
    assert computed_assertion in user["content"]
    assert "The test does not assert bound query arguments." in user["content"]


@pytest.mark.parametrize(("rule", "refute"), [
    ("missing-test-coverage", False),
    ("unsourced-test-oracle", True),
])
def test_oracle_guidance_is_scoped_to_the_ordinary_oracle_judge(rule, refute):
    hunk = _hunk(path="tests/test_lookup.py")
    findings = [{"rule_name": rule, "file": hunk.path, "line": 1,
                 "severity": "medium", "message": "check the assertion"}]

    system, _ = lc._build_judge_messages(findings, assemble_evidence([hunk]), refute=refute)

    assert "For an unsourced-test-oracle finding" not in system["content"]


def _capture_intent_judge_request(monkeypatch, rule, evidence, *, refute=False):
    _capture_llmobs(monkeypatch)
    finding = {"rule_name": rule, "file": "scheduler.py", "line": 3,
               "severity": "medium", "message": "An ordinary retry repeatedly requeues the job."}
    response = httpx.Response(200, json=_openai_json_response('{"verdicts": []}'))
    with patch.object(httpx, "post", return_value=response) as post:
        lc.judge_findings([finding], evidence, installation_id=1, refute=refute)
    post.assert_called_once()
    system, user = post.call_args.kwargs["json"]["messages"]
    return system["content"], user["content"]


def test_intent_judge_checks_the_reachable_path_before_confirming_a_repeat(monkeypatch):
    from personas.code_reviewer.linked_issue import render_linked_issue_block

    criterion = (
        "Normal retries leave active jobs unchanged. Requeue only after inserting a distinct job. "
        "Resume the earlier job after the distinct job finishes."
    )
    guarded = "store.record_retry(job)"
    unguarded = "queue_restart(store, job)"
    unchanged = (
        '4: def queue_restart(store, job):\n'
        '5:     store.set_status(job, "queued")\n'
        '6: def interrupt(store, job, other):\n'
        '7:     with store.transaction():\n'
        '8:         store.insert_job(other, before=job)\n'
        '9:         queue_restart(store, job)\n'
        '10: def start_queued(store, job):\n'
        '11:     if store.status(job) == "queued" and not store.has_active_intervening_job(job):\n'
        '12:         store.set_status(job, "active")\n'
        '13: class Store:\n'
        '14:     def record_retry(self, job):\n'
        '15:         self.events.append(("retry", job))'
    )
    context = {"linked_issue_context": render_linked_issue_block({1: [("open", criterion)]})}

    def request(retry):
        hunk = Hunk(path="scheduler.py", body=(
            '@@ -1,3 +1,3 @@\n def normal_retry(store, job):\n'
            '     if store.status(job) == "active":\n'
            '-        store.record_attempt(job)\n'
            f'+        {retry}'
        ))
        return _capture_intent_judge_request(monkeypatch, "intent-mismatch", assemble_evidence(
            [hunk], pr_context=context, cross_file_contents={"store_ops.py": unchanged},
        ))

    system, guarded_user = request(guarded)
    unguarded_system, unguarded_user = request(unguarded)

    assert system == unguarded_system
    assert "For an intent-mismatch finding" in system
    assert "For a state-transition claim" in system
    assert "concrete input and starting state" in system
    assert "changed caller or guard to the writer" in system
    assert "Only when the finding alleges repetition" in system
    assert "second premature transition" in system
    assert "missing context is inconclusive" in system
    assert criterion in guarded_user and unchanged in guarded_user
    assert f"+        {guarded}" in guarded_user
    assert guarded_user.replace(f"+        {guarded}", f"+        {unguarded}") == unguarded_user


@pytest.mark.parametrize(("rule", "refute", "fresh"), [
    ("missing-test-coverage", False, False),
    ("intent-mismatch", True, False),
    ("intent-mismatch", True, True),
])
def test_intent_reachability_guidance_stays_out_of_other_judge_requests(monkeypatch, rule, refute, fresh):
    evidence = assemble_evidence([_hunk()], pr_context={"fresh_verifier": fresh})

    system, _ = _capture_intent_judge_request(monkeypatch, rule, evidence, refute=refute)

    assert "For an intent-mismatch finding" not in system


def test_build_judge_messages_receives_same_context_as_reviewer():
    """A context-blind judge must not suppress a finding that relied on intent,
    an unchanged caller, production evidence, or a learned repository rule."""
    msgs = lc._build_judge_messages(
        [{"severity": "medium", "rule_name": "caller-not-updated",
          "file": "src/a.py", "line": 5, "message": "stale caller"}],
        assemble_evidence(
            [Hunk(path="src/a.py", body="@@ -5 +5 @@\n+new_api()")],
            pr_context={
                "title": "Change API contract",
                "body": "All callers must migrate",
                "base_sha": "base",
                "head_sha": "head",
            },
            file_contents={"src/a.py": "new_api()"},
            cross_file_contents={"src/b.py": "18: old_api()"},
            runtime_context="src/a.py: 12 errors in 24h",
        ),
        team_practices="TEAM PRACTICES\n- migrate all callers",
        few_shot_examples="REPOSITORY EXAMPLES\n- prior stale caller",
        redact=True,
    )

    system = msgs[0]["content"]
    user = msgs[1]["content"]
    assert "TEAM PRACTICES" in system
    assert "REPOSITORY EXAMPLES" in system
    assert "Change API contract" in user
    assert "src/b.py (UNCHANGED - cross-file context)" in user
    assert "12 errors in 24h" in user


def test_review_diff_injects_cached_exemplars(monkeypatch) -> None:
    """#538 end-to-end wiring: cached EXEMPLARS reach the SYSTEM prompt via
    review_diff. Fails on a lazy-import typo in _few_shot_block, a store-fn
    rename, or a dropped few_shot_examples kwarg at the call site - each of
    which would silently ship the feature permanently disabled ("" is a
    no-op append and the fetch is best-effort)."""
    import adapters.pg_install_store as store

    monkeypatch.setattr(
        store,
        "get_repo_exemplars",
        lambda repo: [
            {"class": "correctness", "severity": "HIGH",
             "finding": "cached exemplar finding", "pr": 9}
        ],
    )
    captured: dict = {}

    def fake_post(url, **kwargs):
        captured["messages"] = kwargs["json"]["messages"]
        return httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", side_effect=fake_post):
        out = review_diff(
            assemble_evidence([_hunk()], pr_context={"repo": "o/r", "pr_number": 1}),
            installation_id=2,
        )
    assert out.kind == "reviewed"
    system = captured["messages"][0]["content"]
    assert "EXAMPLES OF ACCEPTED FINDINGS" in system
    assert "cached exemplar finding" in system


def test_coerce_finding_parses_suggestion_effort_and_outside_diff_reason() -> None:
    """#553 wire format: optional suggestion (non-empty str else None) and
    effort (closed enum else "")."""
    ok, reason = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "null-deref", "severity": "high",
        "message": "m", "suggestion": "fixed line", "effort": "quick-win",
        "outside_diff_reason": "Same changed contract applies to sibling call.",
    })
    assert reason == "" and ok is not None
    assert ok.suggestion == "fixed line" and ok.effort == "quick-win"
    assert ok.outside_diff_reason == "Same changed contract applies to sibling call."

    # hostile/malformed values degrade, never reject the finding
    ok2, _ = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "r", "severity": "low",
        "message": "m", "suggestion": {"not": "a str"}, "effort": "yolo",
    })
    assert ok2 is not None
    assert ok2.suggestion is None and ok2.effort is None

    # unhashable effort must degrade, not TypeError the whole parse
    ok4, _ = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "r", "severity": "low",
        "message": "m", "effort": [], "suggestion": ["also", "bad"],
    })
    assert ok4 is not None and ok4.effort is None and ok4.suggestion is None

    # absent fields keep prior behavior
    ok3, _ = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "r", "severity": "low", "message": "m",
    })
    assert ok3 is not None and ok3.suggestion is None and ok3.effort is None


def test_coerce_finding_redacts_and_caps_message_and_suggestion() -> None:
    """#553 audit: the model can ECHO a diff secret into message/suggestion,
    and a posted comment outlives a force-push - redact at the coercion
    choke point; cap message length with a VISIBLE marker."""
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEfake\n" * 5
        + "-----END RSA PRIVATE KEY-----"
    )
    ok, _ = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "r", "severity": "high",
        "message": "leak: " + pem + " end " + "x" * 3000,
        "suggestion": "key = " + pem,
    })
    assert ok is not None
    assert "MIIEfake" not in ok.message
    # stage-8 policy: a redaction-ALTERED suggestion is dropped entirely
    # (a committable [REDACTED:...] placeholder would corrupt source).
    assert ok.suggestion is None
    assert "[REDACTED:pem-private-key]" in ok.message
    assert ok.message.endswith("[truncated]")
    assert len(ok.message) <= 1520


def test_coerce_finding_drops_suggestion_redaction_would_alter() -> None:
    """#553 audit stage 8: a suggestion that echoed a secret is DROPPED,
    never rendered - a committable block containing [REDACTED:...] would
    one-click the placeholder into source."""
    # constructed at runtime, not a committed credential-shaped literal
    fake_aws_key = "AKIA" + "".join(["ABCDEFGHIJKLMNOP"[i % 16] for i in range(16)])
    ok, _ = lc._coerce_finding({
        "path": "x.py", "line": 1, "rule": "r", "severity": "high",
        "message": "m",
        "suggestion": f"key = '{fake_aws_key}'",
    })
    assert ok is not None
    assert ok.suggestion is None


def test_summarize_pr_returns_structured_summary() -> None:
    payload = json.dumps({
        "summary": "Adds retry logic to the fetcher.",
        "file_summaries": {"x.py": "added retry loop"},
        "effort": "moderate",
    })
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff --git a/x.py b/x.py\n", ["x.py"], installation_id=2)
    assert out is not None
    assert out.summary == "Adds retry logic to the fetcher."
    assert out.file_summaries == {"x.py": "added retry loop"}
    assert out.effort == "moderate"


def test_summarize_pr_emits_llmobs_span_on_success(monkeypatch) -> None:
    """Teller walkthrough must emit teller_walkthrough spans (not silent)."""
    annotate_calls = _capture_llmobs(monkeypatch)
    llm_kwargs: list[dict] = []

    class _FakeSpan:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _capture_llm(**kw):
        llm_kwargs.append(kw)
        return _FakeSpan()

    monkeypatch.setattr(lc, "_llmobs_llm", _capture_llm)
    payload = json.dumps({"summary": "Adds retry logic.", "file_summaries": {}})
    response = httpx.Response(200, json=_openai_json_response(payload))
    pr_context = {
        "installation_id": 9,
        "repo": "quadseven/grug",
        "pr_number": 666,
    }
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr(
            "diff", ["x.py"], installation_id=9, pr_context=pr_context,
        )
    assert out is not None
    assert len(annotate_calls) == 1
    assert annotate_calls[0]["metadata"]["kind"] == "summarized"
    assert annotate_calls[0]["tags"]["pr_number"] == "666"
    assert annotate_calls[0]["tags"]["repo"] == "quadseven/grug"
    assert "latency_ms" in annotate_calls[0]["metrics"]
    assert llm_kwargs[0]["name"] == lc._LLMOBS_TELLER_NAME


def test_answer_pr_question_emits_llmobs_span_on_success(monkeypatch) -> None:
    """/grug ask must emit grug_ask spans with PR tags."""
    annotate_calls = _capture_llmobs(monkeypatch)
    llm_kwargs: list[dict] = []

    class _FakeSpan:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _capture_llm(**kw):
        llm_kwargs.append(kw)
        return _FakeSpan()

    monkeypatch.setattr(lc, "_llmobs_llm", _capture_llm)
    payload = json.dumps({"answer": "It adds a retry loop in x.py."})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.answer_pr_question(
            "what changed?",
            "diff --git a/x.py",
            installation_id=3,
            pr_context={"installation_id": 3, "repo": "o/r", "pr_number": 12},
        )
    assert out == "It adds a retry loop in x.py."
    assert len(annotate_calls) == 1
    assert annotate_calls[0]["metadata"]["kind"] == "answered"
    assert annotate_calls[0]["tags"]["pr_number"] == "12"
    assert llm_kwargs[0]["name"] == lc._LLMOBS_ASK_NAME


def test_answer_pr_question_returns_none_on_backend_failure(monkeypatch) -> None:
    annotate_calls = _capture_llmobs(monkeypatch)
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
        out = lc.answer_pr_question("q", "diff", installation_id=2)
    assert out is None
    # One span per backend attempt (primary + failover).
    assert len(annotate_calls) == 2
    assert all(c["metadata"]["kind"] == "transport_error" for c in annotate_calls)


@pytest.mark.parametrize(
    ("caller", "payload", "span_name", "success_kind"),
    [
        ("summarize_pr", '{"summary":"Ready"}', "teller_walkthrough", "summarized"),
        ("answer_pr_question", '{"answer":"Ready"}', "grug_ask", "answered"),
    ],
)
def test_interactive_call_uses_attempt_seam_with_one_usage_span(
    monkeypatch, caller, payload, span_name, success_kind,
) -> None:
    calls = []
    real_seam = lc._run_llm_attempt

    def record_seam(**kwargs):
        calls.append(kwargs)
        return real_seam(**kwargs)

    monkeypatch.setattr(lc, "_run_llm_attempt", record_seam)
    spans = []
    annotations = _capture_llmobs(monkeypatch)

    class Span:
        def __enter__(self): return self
        def __exit__(self, *args): return False

    def record_span(**kwargs):
        spans.append(kwargs)
        return Span()

    monkeypatch.setattr(lc, "_llmobs_llm", record_span)
    response = httpx.Response(200, json={
        **_openai_json_response(payload),
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    })
    with patch.object(httpx, "post", return_value=response):
        result = (
            lc.summarize_pr("diff", ["x.py"], installation_id=2)
            if caller == "summarize_pr"
            else lc.answer_pr_question("q", "diff", installation_id=2)
        )
    assert result is not None
    assert len(calls) == len(spans) == len(annotations) == 1
    assert spans[0]["name"] == span_name
    assert annotations[0]["metadata"]["kind"] == success_kind
    assert annotations[0]["metrics"]["input_tokens"] == 11


@pytest.mark.parametrize("caller", ["summarize_pr", "answer_pr_question"])
def test_interactive_transport_failures_use_attempt_seam(monkeypatch, caller) -> None:
    calls = []
    real_seam = lc._run_llm_attempt

    def record_seam(**kwargs):
        calls.append(kwargs)
        return real_seam(**kwargs)

    monkeypatch.setattr(lc, "_run_llm_attempt", record_seam)
    annotations = _capture_llmobs(monkeypatch)
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
        result = (
            lc.summarize_pr("diff", ["x.py"], installation_id=2)
            if caller == "summarize_pr"
            else lc.answer_pr_question("q", "diff", installation_id=2)
        )
    assert result is None
    assert len(calls) == len(annotations) == 2
    assert all(call["metadata"]["error"] == "ConnectError" for call in annotations)


@pytest.mark.parametrize(
    ("caller", "payload"),
    [
        ("summarize_pr", '{"summary":"Recovered"}'),
        ("answer_pr_question", '{"answer":"Recovered"}'),
    ],
)
def test_interactive_failover_keeps_redacted_diff_bound(
    monkeypatch, caller, payload,
) -> None:
    calls = []
    real_seam = lc._run_llm_attempt

    def record_seam(**kwargs):
        calls.append(kwargs)
        return real_seam(**kwargs)

    monkeypatch.setattr(lc, "_run_llm_attempt", record_seam)
    annotations = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(
        lc, "_call_backend", side_effect=[httpx.ConnectError("down"), response],
    ):
        result = (
            lc.summarize_pr("x" * 24001, ["x.py"], installation_id=2)
            if caller == "summarize_pr"
            else lc.answer_pr_question("q", "x" * 24001, installation_id=2)
        )
    assert result is not None
    assert len(calls) == len(annotations) == 2
    assert [call["metadata"].get("kind") for call in annotations] == [
        "transport_error", "summarized" if caller == "summarize_pr" else "answered",
    ]
    assert all("x" * 24000 in call["messages"][1]["content"] for call in calls)
    assert all("x" * 24001 not in call["messages"][1]["content"] for call in calls)


# --- reply-mined learnings (#670, ADR-0020) --------------------------------

def test_classify_learning_durable_returns_rule_and_scope() -> None:
    payload = json.dumps({
        "durable": True,
        "learning": "In auth middleware, prefer early returns with error codes.",
        "scope_path": "**/middleware/*.py",
    })
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning(
            "we always do early returns here, our monitoring tracks the codes",
            "consider nested try/except", {"rule_name": "error-handling"},
            installation_id=2,
        )
    assert out is not None
    assert out["durable"] is True
    assert "early returns" in out["learning"]
    assert out["scope_path"] == "**/middleware/*.py"


def test_classify_learning_one_off_does_not_store() -> None:
    payload = json.dumps({"durable": False, "learning": "", "scope_path": ""})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning(
            "yeah that's fine just for this PR", "finding text",
            {"rule_name": "r"}, installation_id=2,
        )
    assert out is not None
    assert out["durable"] is False and out["learning"] == ""


def test_classify_learning_durable_but_empty_rule_coerced_to_one_off() -> None:
    # A 'durable' verdict with no rule text is unusable - never store empty.
    payload = json.dumps({"durable": True, "learning": "  ", "scope_path": ""})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning("x", "y", {"rule_name": "r"}, installation_id=2)
    assert out is not None and out["durable"] is False


def test_classify_learning_non_string_rule_is_one_off() -> None:
    payload = json.dumps({"durable": True, "learning": {"nested": "obj"}})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning("x", "y", {"rule_name": "r"}, installation_id=2)
    assert out is not None and out["durable"] is False and out["learning"] == ""


def test_classify_learning_defers_when_every_backend_is_unreachable() -> None:
    # No backend reachable is an outage, not a verdict: the caller defers.
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
        with pytest.raises(lc.LearnClassifierUnavailable):
            lc.classify_learning("x", "y", {"rule_name": "r"}, installation_id=2)


def test_classify_learning_drops_a_scope_that_misses_the_findings_file() -> None:
    """Live 2026-09-22: a rule learned on `server.py` came back scoped to
    `*team*member*.py`, a glob matching no file in the repo."""
    payload = json.dumps({
        "durable": True, "learning": "Prefer one membership query over per-group fetches.",
        "scope_path": "*team*member*.py",
    })
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning(
            "r", "f", {"rule_name": "query-in-loop", "file": "server.py"}, installation_id=2,
        )
    assert out is not None and out["durable"] is True
    assert out["scope_path"] == ""


def test_scope_covering_finding_keeps_globs_that_match() -> None:
    assert lc._scope_covering_finding("**/middleware/*.py", "svc/middleware/auth.py") == "**/middleware/*.py"
    assert lc._scope_covering_finding("**/middleware/*.py", "middleware/auth.py") == "**/middleware/*.py"
    assert lc._scope_covering_finding("server.py", "server.py") == "server.py"
    assert lc._scope_covering_finding("*.swift", "server.py") == ""


def test_classify_learning_tells_the_model_an_acceptance_is_not_durable() -> None:
    """Most remembered markings were replies like "Fixed in b77f639" - the
    classifier restated Elder's own finding as a team preference."""
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured["system"] = json["messages"][0]["content"]
        return httpx.Response(200, json=_openai_json_response(
            '{"durable": false, "learning": "", "scope_path": ""}'))

    with patch.object(httpx, "post", side_effect=fake_post):
        lc.classify_learning("Fixed in b77f639.", "f", {"rule_name": "r"}, installation_id=2)
    assert "ACCEPTS the finding" in captured["system"]
    assert "CORRECT you" in captured["system"]


def test_learnings_block_fits_twenty_realistic_rules() -> None:
    """At the old 1400-char cap only ~9 of these fit, so a repo teaching a
    few rules a day lost most of them from the prompt within days."""
    rows = [{"text": f"Rule {i}: " + "x" * 110, "scope_path": ""} for i in range(20)]
    block = lc._render_learnings_block(rows)
    assert "Rule 0:" in block and "Rule 19:" in block
    assert "older learnings omitted" not in block


def test_render_learnings_block_bounded_and_sanitized() -> None:
    rows = [
        {"text": "prefer early returns", "scope_path": "**/mw/*.py"},
        {"text": "name the caller when not updated", "scope_path": ""},
        {"text": "   ", "scope_path": ""},  # blank -> skipped
    ]
    block = lc._render_learnings_block(rows)
    assert "WHAT YOUR TRIBE TOLD GRUG" in block
    assert "(**/mw/*.py) prefer early returns" in block
    assert "- name the caller when not updated" in block
    assert block.count("\n-") == 2  # the blank row is skipped


def test_render_learnings_block_empty_on_no_usable_rows() -> None:
    assert lc._render_learnings_block([]) == ""
    assert lc._render_learnings_block([{"text": ""}]) == ""


def test_render_learnings_block_truncates_a_flood() -> None:
    rows = [{"text": "rule " + "x" * 200, "scope_path": ""} for _ in range(50)]
    block = lc._render_learnings_block(rows, max_chars=300)
    assert "older learnings omitted" in block
    assert len(block) < 700


def test_render_learnings_block_keeps_newest_when_truncated() -> None:
    # Oldest-first input; the NEWEST rule must survive count+byte truncation.
    rows = [{"text": f"old rule {i}", "scope_path": ""} for i in range(60)]
    rows.append({"text": "BRAND NEW RULE", "scope_path": ""})
    block = lc._render_learnings_block(rows, max_chars=2000)
    assert "BRAND NEW RULE" in block  # newest kept
    assert "old rule 0" not in block  # oldest dropped by the count cap


# --- in-repo agent guidelines (#674, FLINT pattern) -------------------------

def _gh_raw_response(status_code: int, text: str = "") -> httpx.Response:
    return httpx.Response(
        status_code, text=text,
        request=httpx.Request("GET", "https://api.github.com/repos/x/y/contents/z"),
    )


def test_fetch_guideline_files_skips_missing_and_keeps_found(monkeypatch) -> None:
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "fake-token")

    def _fake_get(url, params=None, headers=None, timeout=None):
        if url.endswith("CLAUDE.md"):
            return _gh_raw_response(200, "never use bare except")
        return _gh_raw_response(404)

    with patch.object(httpx, "get", side_effect=_fake_get):
        files = lc._fetch_guideline_files(1, "quadseven", "grug", "abc123")
    assert files == {"CLAUDE.md": "never use bare except"}


def test_fetch_guideline_files_one_transport_error_does_not_kill_the_rest(monkeypatch) -> None:
    """Missing files = zero-cost no-op (#674 AC3): one candidate erroring
    must not cost the others their fetch."""
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "fake-token")

    def _fake_get(url, params=None, headers=None, timeout=None):
        if url.endswith("CLAUDE.md"):
            raise httpx.ConnectError("down")
        if url.endswith("AGENTS.md"):
            return _gh_raw_response(200, "prefer early returns")
        return _gh_raw_response(404)

    with patch.object(httpx, "get", side_effect=_fake_get):
        files = lc._fetch_guideline_files(1, "quadseven", "grug", "abc123")
    assert files == {"AGENTS.md": "prefer early returns"}


def test_fetch_guideline_files_no_candidates_present_is_empty_dict(monkeypatch) -> None:
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "fake-token")
    with patch.object(httpx, "get", return_value=_gh_raw_response(404)):
        files = lc._fetch_guideline_files(1, "quadseven", "grug", "abc123")
    assert files == {}


def test_render_guidelines_block_bounded_and_sanitized() -> None:
    files = {"CLAUDE.md": "never use bare except", "AGENTS.md": "   "}
    block = lc._render_guidelines_block(files)
    assert "TRIBE'S OWN CARVINGS" in block
    assert "--- CLAUDE.md ---" in block
    assert "never use bare except" in block
    assert "AGENTS.md" not in block  # blank file skipped entirely


def test_render_guidelines_block_empty_on_no_usable_files() -> None:
    assert lc._render_guidelines_block({}) == ""
    assert lc._render_guidelines_block({"CLAUDE.md": "   "}) == ""


def test_render_guidelines_block_truncates_a_flood() -> None:
    files = {"CLAUDE.md": "x" * 5000}
    block = lc._render_guidelines_block(files)
    assert "guidelines truncated" in block
    assert len(block) < 2500


def test_render_guidelines_block_deterministic_candidate_order() -> None:
    # dict insertion order deliberately reversed from _GUIDELINE_CANDIDATES.
    files = {"AGENTS.md": "b rule", "CLAUDE.md": "a rule"}
    block = lc._render_guidelines_block(files)
    assert block.index("a rule") < block.index("b rule")


def test_repo_guidelines_block_empty_without_full_pr_context() -> None:
    assert lc._repo_guidelines_block(None) == ""
    assert lc._repo_guidelines_block({}) == ""
    assert lc._repo_guidelines_block({"repo": "quadseven/grug"}) == ""
    assert lc._repo_guidelines_block(
        {"repo": "quadseven/grug", "installation_id": 1}
    ) == ""  # no head_sha


def test_repo_guidelines_block_fetch_failure_returns_empty(monkeypatch) -> None:
    """Malformed/unreachable files never fail the review (#674 AC3)."""
    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(lc, "_fetch_guideline_files", _boom)
    out = lc._repo_guidelines_block(
        {"repo": "quadseven/grug", "installation_id": 1, "head_sha": "abc123"}
    )
    assert out == ""


def test_repo_guidelines_block_end_to_end(monkeypatch) -> None:
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "fake-token")

    def _fake_get(url, params=None, headers=None, timeout=None):
        if url.endswith("CLAUDE.md"):
            return _gh_raw_response(200, "never use bare except")
        return _gh_raw_response(404)

    with patch.object(httpx, "get", side_effect=_fake_get):
        block = lc._repo_guidelines_block(
            {"repo": "quadseven/grug", "installation_id": 1, "head_sha": "abc123", "pr_base_sha": "def456"}
        )
    assert "never use bare except" in block


def test_review_system_prompt_places_guidelines_after_learnings() -> None:
    """#674 precedence: a guideline must outrank a taught learning. Per
    this prompt's own established recency=authority convention (see
    `_review_system_prompt`'s comments), that means guidelines append
    AFTER learnings, not before."""
    system = lc._review_system_prompt(
        "v2", voice="caveman", has_intent=False, review_map="",
        team_practices="", few_shot_examples="",
        learnings="WHAT YOUR TRIBE TOLD GRUG: some learning",
        guidelines="TRIBE'S OWN CARVINGS: some guideline",
    )
    assert system.index("some learning") < system.index("some guideline")


def test_review_system_prompt_omits_guidelines_block_when_empty() -> None:
    system = lc._review_system_prompt(
        "v2", voice="caveman", has_intent=False, review_map="",
        team_practices="", few_shot_examples="", learnings="",
    )
    assert "CARVINGS" not in system


def test_build_messages_threads_guidelines_into_the_system_prompt() -> None:
    """#674 AC4 shape: a specific guideline rule reaches the actual prompt
    the model receives, not just that some string was returned somewhere -
    the distinguishing evidence a compliant reviewer needs is IN the
    system message, exactly where a live model would read it."""
    hunks = [Hunk(path="a.py", body="+x = 1")]
    messages = lc._build_messages(
        assemble_evidence(hunks),
        "v2",
        guidelines="TRIBE'S OWN CARVINGS: never use bare except",
    )
    system = next(m["content"] for m in messages if m["role"] == "system")
    assert "never use bare except" in system


def test_claude_md_rule_reaches_system_prompt_end_to_end(monkeypatch) -> None:
    """#674 fixture: the full pipeline, not just the last hop. A real
    CLAUDE.md fetched from the repo ("never use bare except") flows through
    `_repo_guidelines_block` into `_build_messages`, and the exact rule text
    lands in the constructed system message the model receives. Proves the
    distinguishing evidence survives fetch, render, and prompt threading."""
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "fake-token")

    def _fake_get(url, params=None, headers=None, timeout=None):
        if url.endswith("CLAUDE.md"):
            return _gh_raw_response(200, "never use bare except")
        return _gh_raw_response(404)

    pr_context = {"repo": "quadseven/grug", "installation_id": 1, "head_sha": "abc123", "pr_base_sha": "def456"}
    with patch.object(httpx, "get", side_effect=_fake_get):
        block = lc._repo_guidelines_block(pr_context)
    assert "never use bare except" in block

    hunks = [Hunk(path="a.py", body="+x = 1")]
    messages = lc._build_messages(assemble_evidence(hunks), "v2", guidelines=block)
    system = next(m["content"] for m in messages if m["role"] == "system")
    assert "never use bare except" in system
    # The precedence statement rides along: the model is told the carving
    # outranks a taught preference.
    assert "TRIBE'S OWN CARVINGS" in system


def test_path_instructions_outrank_guidelines_in_both_blocks() -> None:
    """#674 criterion 2 / #1131: path-instructions > guidelines > learnings.

    Guidelines and learnings share the system prompt, where recency orders
    them (pinned by `test_review_system_prompt_places_guidelines_after_learnings`).
    A `.grug.yaml` path instruction rides the USER prompt's REPO DOCS block,
    so recency cannot order it against a guideline; the precedence has to be
    stated in words, and stated the same way from both sides. This builds
    the real messages with a CLAUDE.md rule and a conflicting path
    instruction and checks each block says the path instruction wins."""
    from personas.code_reviewer import repo_config as rc

    guidelines = lc._render_guidelines_block({"CLAUDE.md": "never use bare except"})
    cfg = rc.RepoConfig(path_instructions=(
        rc.PathInstruction("legacy/**", "bare except is allowed here"),
    ))
    repo_docs = rc.with_instructions(None, ["legacy/old.py"], cfg)
    messages = lc._build_messages(
        assemble_evidence(
            [Hunk(path="legacy/old.py", body="+try:\n+    x()\n+except:\n+    pass")],
            repo_docs_context=repo_docs,
        ),
        "v2",
        learnings="WHAT YOUR TRIBE TOLD GRUG: some learning",
        guidelines=guidelines,
    )
    system = next(m["content"] for m in messages if m["role"] == "system")
    user = next(m["content"] for m in messages if m["role"] == "user")

    # Channels: the guideline is in the system prompt, the path instruction
    # in the user prompt's REPO DOCS block.
    assert "never use bare except" in system
    assert "bare except is allowed here" not in system
    assert "### REPO DOCS" in user and "bare except is allowed here" in user

    # Guidelines side: the carving names the path instruction as the one
    # thing that outranks it.
    carvings = system[system.index("TRIBE'S OWN CARVINGS"):]
    assert "One thing outranks a carving: a `.grug.yaml` review instruction" in carvings
    # Path-instruction side: it claims precedence over the guideline files.
    block = user[user.index("--- review instructions from the repo's .grug.yaml"):]
    assert "OUTRANKS the repo's agent-guideline files" in block
    assert "TRIBE'S OWN CARVINGS" in block
    # And guidelines > learnings still holds within the system prompt.
    assert system.index("some learning") < system.index("never use bare except")


def test_summarize_pr_tolerates_missing_optional_fields() -> None:
    payload = json.dumps({"summary": "A small fix."})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is not None
    assert out.summary == "A small fix."
    assert out.file_summaries == {}
    assert out.effort is None


def test_summarize_pr_empty_summary_is_treated_as_failure() -> None:
    payload = json.dumps({"summary": "   "})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is None


def test_summarize_pr_malformed_json_returns_none_never_raises() -> None:
    response = httpx.Response(200, json=_openai_json_response("not json at all"))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is None


def test_summarize_pr_backend_failure_falls_back_to_none() -> None:
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is None


def test_summarize_pr_ignores_non_dict_file_summaries() -> None:
    """A malformed file_summaries shape must degrade to {} - not crash the
    whole summary (the summary text itself is still useful)."""
    payload = json.dumps({"summary": "ok", "file_summaries": ["not", "a", "dict"]})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is not None
    assert out.file_summaries == {}


def test_answer_pr_question_non_dict_json_falls_back_never_raises(monkeypatch) -> None:
    """Valid JSON that is not an object (bare list/scalar) is a parse failure
    on that backend: fail over, never raise past the caller (#528 contract:
    _run_ask never raises past the job)."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('["answer"]'))
    with patch.object(httpx, "post", return_value=response):
        out = lc.answer_pr_question("q", "diff", installation_id=2)
    assert out is None
    assert len(annotate_calls) == 2
    assert all(c["metadata"]["kind"] == "parse_failed" for c in annotate_calls)


def test_answer_pr_question_non_string_answer_fails_over_not_repr(monkeypatch) -> None:
    """{"answer": {...}} must fail over - never post a str()-coerced Python
    repr as the /grug ask reply on the PR."""
    annotate_calls = _capture_llmobs(monkeypatch)
    payload = json.dumps({"answer": {"text": "the fix is..."}})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.answer_pr_question("q", "diff", installation_id=2)
    assert out is None
    assert all(c["metadata"]["kind"] == "parse_failed" for c in annotate_calls)


def test_answer_pr_question_non_200_annotates_http_error(monkeypatch) -> None:
    """A 429/5xx is an availability failure: kind=http_error, never
    parse_failed (a rate-limit storm must not read as bad model output)."""
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(429, json={"error": "rate limited"})
    with patch.object(httpx, "post", return_value=response):
        out = lc.answer_pr_question("q", "diff", installation_id=2)
    assert out is None
    assert len(annotate_calls) == 2
    assert all(c["metadata"]["kind"] == "http_error" for c in annotate_calls)
    assert all(c["metadata"]["status_code"] == 429 for c in annotate_calls)


def test_summarize_pr_non_200_annotates_http_error(monkeypatch) -> None:
    annotate_calls = _capture_llmobs(monkeypatch)
    response = httpx.Response(503, text="upstream down")
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is None
    assert annotate_calls
    assert all(c["metadata"]["kind"] == "http_error" for c in annotate_calls)


def test_summarize_pr_accepts_2xx_non_200() -> None:
    """A proxy returning 201/206 with a valid completion body still counts."""
    payload = json.dumps({"summary": "Adds retry logic."})
    response = httpx.Response(201, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.summarize_pr("diff", ["x.py"], installation_id=2)
    assert out is not None
    assert out.summary == "Adds retry logic."


def test_annotate_failure_never_discards_a_valid_answer(monkeypatch) -> None:
    """Observability is strictly additive: LLMObs.annotate raising must not
    cost the already-parsed model result or trigger a spurious failover."""
    class _NoopSpanCm:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _RaisingLLMObs:
        @staticmethod
        def llm(**kwargs):
            return _NoopSpanCm()

        @staticmethod
        def annotate(**kwargs):
            raise TypeError("sdk validation drift")

        @staticmethod
        def export_span(**kwargs):
            return None

    # The tracing backend imports the SDK at call time, so a stand-in module is
    # what it gets. The switch is on: with it off, annotate is never reached.
    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")
    fake = types.ModuleType("ddtrace.llmobs")
    fake.LLMObs = _RaisingLLMObs
    monkeypatch.setitem(sys.modules, "ddtrace.llmobs", fake)
    payload = json.dumps({"answer": "It adds a retry loop."})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.answer_pr_question("q", "diff", installation_id=2)
    assert out == "It adds a retry loop."


def test_render_learnings_block_sanitizes_scope() -> None:
    # A scope glob with newlines/control chars must be flattened, not raw.
    rows = [{"text": "some rule", "scope_path": "**/x/*.py\n\ninjected: line"}]
    block = lc._render_learnings_block(rows)
    assert "\n\ninjected" not in block  # newlines flattened out of the scope
    assert "some rule" in block


def test_classify_learning_string_durable_is_rejected() -> None:
    # bool("false") is True; a string "false" must NOT persist as durable.
    payload = json.dumps({"durable": "false", "learning": "x", "scope_path": ""})
    response = httpx.Response(200, json=_openai_json_response(payload))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    # non-boolean durable -> parse failure on both backends -> None (redrive)
    assert out is None


@pytest.mark.parametrize("content", [
    # Both shapes are live Poolside answers from 2026-09-23 that failed to
    # parse and fell over to a dead OpenRouter key: a complete JSON object
    # followed by a stray bracket, and one followed by a prose note.
    '{"durable": false, "learning": "", "scope_path": ""}]',
    '{\n  "durable": false,\n  "learning": "",\n  "scope_path": ""\n}\n\n'
    'Grug note: reply only verifies this one file and one PR',
])
def test_classify_learning_accepts_a_complete_object_with_trailing_text(content) -> None:
    response = httpx.Response(200, json=_openai_json_response(content))
    with patch.object(httpx, "post", return_value=response) as post:
        out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert out == {"durable": False, "learning": "", "scope_path": ""}
    assert post.call_count == 1  # the primary answered; no failover spent


def test_classify_learning_still_rejects_prose_before_the_object() -> None:
    # Only TRAILING text is tolerated: an answer that opens with prose is not
    # the JSON-only shape asked for, so it stays a parse failure (redrive).
    content = 'Sure! {"durable": true, "learning": "x", "scope_path": ""}'
    response = httpx.Response(200, json=_openai_json_response(content))
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert out is None


@pytest.mark.parametrize("status", [401, 402, 403, 404])
def test_classify_learning_raises_unusable_when_every_backend_is_terminal(status) -> None:
    # 2026-09-23: OpenRouter answered "Key limit exceeded (total limit)" 403
    # on every call. When EVERY backend is unusable for a config/billing
    # reason no redrive can succeed, so the caller must be told that apart
    # from a transient miss.
    response = httpx.Response(status, json={"error": {"code": status}})
    with patch.object(httpx, "post", return_value=response):
        with pytest.raises(lc.LearnClassifierUnusable) as info:
            lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert set(info.value.statuses) == {f"poolside:http_{status}", f"openrouter:http_{status}"}


def test_classify_learning_one_terminal_one_transient_is_deferred(monkeypatch) -> None:
    # One backend dead (403), the other merely flaky (503). A later try can
    # still succeed on the flaky one, so the job defers rather than completes.
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def fake_post(url, **kw):
        return httpx.Response(403 if "openrouter" in url else 503, json={})
    with patch.object(httpx, "post", side_effect=fake_post):
        with pytest.raises(lc.LearnClassifierUnavailable) as info:
            lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert set(info.value.statuses) == {"openrouter:http_403", "poolside:http_503"}


def test_classify_learning_key_load_failure_is_deferred_not_unusable(monkeypatch) -> None:
    # _BackendConfigError also wraps a transient SSM failure loading the key,
    # which a retry clears, so it must never count as unusable.
    def ssm_blip():
        raise RuntimeError("ssm throttled")
    monkeypatch.setattr(lc, "_load_poolside_key", ssm_blip)
    monkeypatch.setattr(lc, "_load_openrouter_key", ssm_blip)
    with patch.object(httpx, "post") as post:
        with pytest.raises(lc.LearnClassifierUnavailable):
            lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert post.call_count == 0


def test_classify_learning_logs_a_terminal_status_as_unusable(caplog) -> None:
    # The llm_backend_unusable monitor is the operator's only signal that a
    # key is dead. The learn path never emitted it, so a key rejected on
    # every call since 2026-09-22 went unpaged.
    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json={})
        return httpx.Response(200, json=_openai_json_response(
            '{"durable": false, "learning": "", "scope_path": ""}'))
    with caplog.at_level(logging.ERROR, logger=lc.log.name):
        with patch.object(httpx, "post", side_effect=fake_post):
            out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=3)
    assert out is not None  # odd install: OpenRouter primary, Poolside answers
    assert [r.msg for r in caplog.records] == ["llm_backend_unusable"]


def test_render_learnings_block_redacts_secret_before_truncation() -> None:
    # A secret-shaped value must be masked even when it sits near the byte cut.
    fake = "AKIA" + "".join(["ABCDEFGHIJKLMNOP"[i % 16] for i in range(16)])
    rows = [{"text": f"allow key {fake} in fixtures", "scope_path": ""}]
    block = lc._render_learnings_block(rows)
    assert fake not in block  # redacted before it reached the block


# --- #818: a dead backend must page an operator, not degrade a review -------


def test_billing_and_auth_failures_are_classified_terminal():
    """A 402 is not overload - it is an unpaid bill, and no retry fixes it.

    Measured 2026-07-27..2026-08-03: OpenRouter returned `http_402` four
    times and Poolside `http_404` three times. Both halves of the SaaS
    overload valve were dead simultaneously, so a Cave failure had NO
    fallback - and the only visible consequence was an author being told
    Grug could not review their PR.
    """
    from llm_client import is_terminal_backend_failure

    for status in (401, 402, 403, 404):
        assert is_terminal_backend_failure(status) is True, status


def test_overload_and_transport_failures_are_not_terminal():
    """429/5xx are exactly what the fallback exists for. Treating them as
    config failures would page an operator for normal load."""
    from llm_client import is_terminal_backend_failure

    for status in (408, 429, 500, 502, 503, 504):
        assert is_terminal_backend_failure(status) is False, status


def test_terminal_backend_failure_emits_its_own_log_token():
    """It needs a DISTINCT token so a monitor can alert on it.

    `llm_backend_http_failed` fires for ordinary overload too, so alerting
    on it would be pure noise. A dead key or a dead endpoint is an operator
    problem and must be separable.
    """
    import logging

    import llm_client

    records = []

    class _Cap(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    lg = logging.getLogger("grug.llm_client")
    h = _Cap()
    lg.addHandler(h)
    try:
        llm_client._log_backend_failure(
            backend_value="openrouter", status=402, error="insufficient credits",
        )
        llm_client._log_backend_failure(
            backend_value="openrouter", status=503, error="overloaded",
        )
    finally:
        lg.removeHandler(h)

    assert "llm_backend_unusable" in records, (
        "a billing/auth/config failure needs its own alertable token"
    )
    assert "llm_backend_http_failed" in records, (
        "ordinary overload keeps the existing token"
    )


# --- grug#883: a fence-wrapped review is a REAL review ----------------------


def _fenced_response(content: str) -> "httpx.Response":
    """A 200 whose message.content is `content` verbatim."""
    return httpx.Response(200, json={
        "model": "poolside/laguna-s-2.1:free",
        "choices": [{"message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
    })


_ENVELOPE = (
    '{"findings": [{"path": "a.py", "line": 1, "rule": "null-deref", '
    '"severity": "high", "message": "Grug see null in the dark."}]}'
)


def test_parse_response_recovers_json_from_a_language_tagged_fence() -> None:
    """grug#883: ```json ... ``` is the shape observed LIVE from
    `poolside/laguna-s-2.1:free` under `response_format={"type":
    "json_object"}` - the flag is a request, not a guarantee. Discarding it
    published a real review as zero findings, which renders green."""
    findings, _model, err = lc._parse_response(
        _fenced_response(f"```json\n{_ENVELOPE}\n```")
    )
    assert err == ""
    assert len(findings) == 1
    assert findings[0].rule == "null-deref"


def test_parse_response_recovers_json_from_a_bare_fence() -> None:
    """A fence with no language tag must recover too - the model chooses the
    tag, and it is not part of the contract."""
    findings, _model, err = lc._parse_response(
        _fenced_response(f"```\n{_ENVELOPE}\n```")
    )
    assert err == ""
    assert len(findings) == 1


def test_parse_response_recovers_json_after_a_prose_preamble() -> None:
    """The EXACT live shape: caveman preamble, blank line, then the fence.
    Reproduced from a real response captured 2026-08-15."""
    content = (
        "Grug squint at the new stone. Many changes, all carved for #553. "
        "Grug read every tablet. Here what Grug finds.\n\n"
        f"```json\n{_ENVELOPE}\n```"
    )
    findings, _model, err = lc._parse_response(_fenced_response(content))
    assert err == ""
    assert len(findings) == 1
    assert findings[0].path == "a.py"


def test_parse_response_bare_json_fast_path_is_unchanged() -> None:
    """Well-formed bare JSON must still parse with no behavior change - the
    recovery path is only reached on JSONDecodeError."""
    findings, _model, err = lc._parse_response(_fenced_response(_ENVELOPE))
    assert err == ""
    assert len(findings) == 1


def test_parse_response_rejects_a_fenced_scalar_rather_than_coercing() -> None:
    """A fence holding a JSON scalar is not a findings envelope. Accepting it
    would manufacture an empty review from a malformed answer - the exact
    silent-failure this issue exists to remove."""
    findings, _model, err = lc._parse_response(_fenced_response('```json\n"just a string"\n```'))
    assert findings == ()
    assert err  # rejected, with a reason


def test_parse_response_unparseable_content_names_what_arrived() -> None:
    """grug#883 second half: the old fixed string gave a category and no
    evidence - the grug#881 defect one layer up. The error must carry the
    content length and a bounded prefix so ONE log line is enough."""
    findings, _model, err = lc._parse_response(
        _fenced_response("Grug think hard but Grug write only words, no tablets.")
    )
    assert findings == ()
    assert "len=54" in err, f"error must carry the content length, got: {err}"
    assert "Grug think hard" in err, f"error must quote what arrived, got: {err}"


def test_parse_response_error_preview_is_bounded_on_a_degenerate_response() -> None:
    """3 of 5 live responses degenerated into ~220,000 chars of repeated
    backticks after exhausting max_tokens. The diagnostic must stay short
    enough to log, and recovery must not scan the whole payload."""
    degenerate = "Suggested fix: " + ("`" * 220_000)
    findings, _model, err = lc._parse_response(_fenced_response(degenerate))
    assert findings == ()
    assert "len=220015" in err
    assert len(err) < 500, f"diagnostic must stay loggable, got {len(err)} chars"


def test_parse_response_recovers_the_fence_even_when_backtick_soup_follows() -> None:
    """The real degenerate payload held a VALID fenced finding in its first
    18KB and then degenerated. That review must still be recovered."""
    content = (
        "Grug stare at many tablets.\n\n"
        f"```json\n{_ENVELOPE}\n```\n\n"
        "Actually, let Grug compute more carefully.\n\n"
        "Suggested fix: " + ("`" * 220_000)
    )
    findings, _model, err = lc._parse_response(_fenced_response(content))
    assert err == ""
    assert len(findings) == 1


# --- grug#1231: a findings list cut off at the output cap ------------------


def _cut_off_findings(count: int, *, severity: str = "low") -> str:
    """The #989 shape: `{"findings": [` then `count` complete findings, then
    a partial one cut off mid-string at the output cap. With 135 findings
    this is about 29k characters, the observed 28-30k."""
    complete = ", ".join(
        json.dumps({
            "path": "src/x.py", "line": 2, "rule": f"rule-{i}",
            "severity": severity,
            "message": f"Grug see problem number {i} in this stone. " * 3,
        })
        for i in range(count)
    )
    return (
        '{"findings": [' + complete
        + ', {"path": "src/x.py", "line": 3, "rule": "lost-err", "message": "Grug se'
    )


def test_parse_review_keeps_every_complete_finding_of_a_cut_off_list() -> None:
    """grug#1231: the 4 errored #989 eval cases and a measured share of live
    `parse_failed` reviews were this shape. Every closed finding is a real
    answer; only the partial last one is dropped, and the result says it
    was cut off. Fails on main (`_parse_review` does not exist; the old
    parser returned `llm returned non-json` and no findings)."""
    content = _cut_off_findings(135)
    assert 28_000 < len(content) < 30_000

    parsed = lc._parse_review(_fenced_response(content))

    assert parsed.error == ""
    assert parsed.truncated_findings is True
    assert len(parsed.findings) == 135
    assert [f.rule for f in parsed.findings[:2]] == ["rule-0", "rule-1"]
    assert "lost-err" not in {f.rule for f in parsed.findings}


def test_parse_review_validates_recovered_findings_like_complete_ones() -> None:
    """A recovered item gets the same `_coerce_finding` validation as a normal
    answer: an invalid severity is dropped, nothing is invented."""
    good = {"path": "a.py", "line": 1, "rule": "null-deref",
            "severity": "high", "message": "m"}
    bad = {"path": "a.py", "line": 1, "rule": "x", "severity": "urgent",
           "message": "m"}
    content = (
        '```json\n{"findings": [' + json.dumps(good) + ", " + json.dumps(bad)
        + ', {"path": "a.py", "li'
    )

    parsed = lc._parse_review(_fenced_response(content))

    assert parsed.truncated_findings is True
    assert [f.rule for f in parsed.findings] == ["null-deref"]


@pytest.mark.parametrize("content", [
    "Grug think hard but Grug write only words, no tablets.",
    # Cut inside the FIRST finding: nothing complete to keep.
    '{"findings": [{"path": "a.py", "line": 1, "ru',
    # The envelope closed, so it was not cut off; it is malformed (no comma).
    '{"findings": [{"path": "a.py", "line": 1} {"path": "b.py", "line": 2}]}',
    # Prose that quotes the envelope is not the envelope.
    'Grug would answer {"findings": [{"path": "a.py", "line": 1}, {"pa',
])
def test_parse_review_non_json_still_fails_as_before(content: str) -> None:
    parsed = lc._parse_review(_fenced_response(content))

    assert parsed.findings == ()
    assert parsed.truncated_findings is False
    assert parsed.error.startswith("llm returned non-json")


def test_parse_response_tuple_still_fails_a_cut_off_list_with_a_named_reason() -> None:
    """A caller that only reads the old 3-tuple cannot tell partial from
    complete, so it keeps failing the answer, now naming why."""
    findings, _model, err = lc._parse_response(_fenced_response(_cut_off_findings(3)))

    assert findings == ()
    assert err.startswith("truncated_findings")
    assert "3 complete findings" in err


def test_review_reasoner_diff_cut_off_findings_is_partial_not_clean(monkeypatch) -> None:
    """grug#1231 live half: a recovered cut-off answer publishes its findings
    as a PARTIAL review (the grug#851 `partial review:` seam), never as a
    complete one - even when the provider reports `finish_reason=stop`, so
    the cut itself is the only signal. Fails on main (parse_failed)."""
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    body = _openai_json_response(_cut_off_findings(5))
    body["choices"][0]["finish_reason"] = "stop"

    with patch.object(httpx, "post", return_value=httpx.Response(200, json=body)):
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(out.findings) == 5
    assert out.error.startswith("partial review:"), out.error
    assert "truncated_findings" in out.error


def test_saas_overload_fallback_cut_off_findings_is_partial(monkeypatch) -> None:
    """The last-resort SaaS path builds its own response; a cut-off answer
    there must read as partial too."""
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def respond(url, **kwargs):
        model = (kwargs.get("json") or {}).get("model", "")
        if model in ("qwen3-coder-next:q8_0", "qwen3.5:122b"):
            raise httpx.ConnectTimeout("cave overloaded")
        return httpx.Response(200, json=_openai_json_response(_cut_off_findings(2)))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    assert len(out.findings) == 2
    assert out.error.startswith("partial review:"), out.error


# --- grug#906: configurable review backend priority (cloud-first option) ---


def test_review_backend_priority_defaults_to_cave(monkeypatch) -> None:
    """No env var set -> every existing deployment keeps today's behavior."""
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    assert lc._review_backend_priority() == "cave"


def test_review_backend_priority_invalid_value_falls_back_to_cave(monkeypatch, caplog) -> None:
    """A typo must fail TOWARD the well-tested default, not toward an
    unvalidated cloud spend - and it must be visible, not silently eaten."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "clowd")
    with caplog.at_level("WARNING"):
        assert lc._review_backend_priority() == "cave"
    assert any("grug_review_backend_priority_invalid" in r.message for r in caplog.records)


def test_cloud_priority_with_cloud_success_never_calls_cave(monkeypatch) -> None:
    """grug#910: cloud priority + a healthy opencode Go must answer the
    review WITHOUT ever reaching Cave - opencode Go is tier 1 of the chain."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    findings_json = (
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "cloud-found-it", '
        '"severity": "medium", "message": "found via cloud"}]}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENCODE_GO, (
        "opencode Go is tier 1 of the grug#910 chain - a success there must "
        "answer immediately, never falling through to the free tier or Cave"
    )
    assert len(out.findings) == 1
    assert out.findings[0].rule == "cloud-found-it"
    mock_post.assert_called_once()


def test_cloud_priority_total_cloud_failure_falls_through_to_cave(monkeypatch) -> None:
    """grug#906/#910: "if that fails, use my local sparks" (the operator,
    2026-08-27) is unconditional. No free tier configured (default), so the
    chain is just [opencode Go] - it fails transport-level, Cave answers,
    via the EXACT unmodified cave-primary path (fast mode, single coder
    arm, from the autouse fixture)."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    findings_json = '{"findings": []}'
    cave_response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(
        httpx, "post",
        side_effect=[
            httpx.ConnectError("opencode go unreachable"),
            httpx.ConnectError("poolside unreachable"),
            cave_response,
        ],
    ) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE, (
        "total cloud failure must fall through to Cave, not surface as "
        "all_failed - the local hardware is the guaranteed fallback"
    )
    assert mock_post.call_count == 3, (
        "expected exactly opencode Go, Poolside, then Cave - one call each, no "
        "retries (transport_retry_attempts=1 for chain tiers)"
    )


def _admit_free_tier(monkeypatch) -> None:
    """The real limiter needs a live Postgres store; tests have none and it
    fails CLOSED (rejects, no HTTP call at all - see openrouter_free_limiter's
    docstring). Mock it admitted so the free-tier HTTP call under test
    actually happens, matching the pattern the limiter's own tests use."""
    from openrouter_free_limiter import RateLimitOutcome

    def fake_acquire(model, *, cancel_event=None, deadline=None):
        return RateLimitOutcome(
            admitted=True, waited_seconds=0.0, queued=False,
            minute_count=1, day_count=1, minute_limit=20, day_limit=1000,
        )

    monkeypatch.setattr(availability, "acquire_free_tier_slot", fake_acquire)


def test_cloud_chain_tries_free_tier_when_opencode_go_fails_and_free_tier_configured(
    monkeypatch,
) -> None:
    """grug#910: WITH a `:free` model configured, it is tier 2 - tried
    after opencode Go fails, before Cave. A success there must answer
    without Cave ever being reached."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    findings_json = '{"findings": [{"path": "x.py", "line": 1, "rule": "free-tier-found-it", "severity": "low", "message": "m"}]}'
    free_tier_response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(
        httpx, "post",
        side_effect=[httpx.ConnectError("opencode go unreachable"), free_tier_response],
    ) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENROUTER, (
        "the :free tier reuses Backend.OPENROUTER - it genuinely is OpenRouter"
    )
    assert mock_post.call_count == 2
    # model_name reflects the RESPONSE's echoed model field (the fixture
    # hardcodes "test-model-id"), not the request - the property that
    # actually proves the free tier was reached is what was SENT.
    second_call_body = mock_post.call_args_list[1].kwargs["json"]
    assert second_call_body["model"] == "z-ai/glm-5.2:free"


def test_cloud_chain_all_tiers_fail_falls_through_to_cave_with_free_tier_configured(
    monkeypatch,
) -> None:
    """grug#910: with BOTH tiers configured and both failing, the chain is
    genuinely 3 deep before Cave, and the fallback is still unconditional."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    findings_json = '{"findings": []}'
    cave_response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(
        httpx, "post",
        side_effect=[
            httpx.ConnectError("opencode go unreachable"),
            httpx.ConnectError("free tier unreachable"),
            httpx.ConnectError("poolside unreachable"),
            cave_response,
        ],
    ) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert mock_post.call_count == 4


def test_cloud_priority_parse_failed_is_not_masked_by_a_cave_retry(monkeypatch) -> None:
    """A cloud backend that DID respond, just unparseably, is a real
    (degraded) answer - falling through to Cave here would silently
    double the cost of an already-answered review. Default chain (no free
    tier configured) is just opencode Go - one call, one parse_failed."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    bad_response = httpx.Response(
        200, json=_openai_json_response("not json at all, no fence either"),
    )

    with patch.object(httpx, "post", return_value=bad_response) as mock_post:
        out = _one_ladder_walk([_hunk()], installation_id=1)

    assert out.kind == "parse_failed"
    assert out.backend_used == Backend.OPENCODE_GO
    # Go, then Poolside (also unparseable here); never the Cave.
    assert mock_post.call_count == 2


def test_free_tier_chain_config_returns_none_when_unconfigured(monkeypatch) -> None:
    """grug#910: no silent default onto an unvetted :free model - the
    operator must explicitly opt in."""
    monkeypatch.delenv("GRUG_CLOUD_FREE_TIER_MODEL", raising=False)
    assert lc._free_tier_chain_config() is None


def test_free_tier_chain_config_rejects_non_free_model(monkeypatch, caplog) -> None:
    """A model that does not end in :free must not silently become a real
    spend through this fallback tier."""
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "anthropic/claude-opus-4.7")
    with caplog.at_level("WARNING"):
        assert lc._free_tier_chain_config() is None
    assert any("grug_cloud_free_tier_model_invalid" in r.message for r in caplog.records)


def test_free_tier_chain_config_accepts_openrouter_free_router(monkeypatch) -> None:
    """grug#916: openrouter/free (the random `:free`-model router) is a
    named exception to the `:free`-suffix rule - accepted via
    is_free_tier_model, not a separate ad hoc check."""
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "openrouter/free")
    cfg = lc._free_tier_chain_config()
    assert cfg is not None
    assert cfg.model == "openrouter/free"


def test_free_tier_chain_config_uses_short_timeout_and_bounded_tokens(monkeypatch) -> None:
    """grug#910: the demonstrated failure mode (grug#883) is runaway
    generation burning the FULL token budget - this tier's config must
    bound that, not inherit a full-review budget."""
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    cfg = lc._free_tier_chain_config()
    assert cfg is not None
    assert cfg.backend == Backend.OPENROUTER
    assert cfg.model == "z-ai/glm-5.2:free"
    assert cfg.timeout_seconds == lc._CLOUD_CHAIN_TIMEOUT_SECONDS
    assert cfg.extra_body["max_tokens"] == lc._CLOUD_CHAIN_MAX_TOKENS
    # With reasoning on, a :free model ran 91-171s and once hit the token
    # cap unparseable; the chain's 25s budget needs it off.
    assert cfg.extra_body["reasoning"] == {"enabled": False}


def test_opencode_go_chain_config_uses_short_timeout_and_bounded_tokens() -> None:
    cfg = lc._opencode_go_chain_config()
    assert cfg.backend == Backend.OPENCODE_GO
    # The primary is a reasoning model; it gets the fallback-tier timeout
    # (test_primary_reasoning_model_gets_the_longer_chain_timeout).
    assert cfg.timeout_seconds == lc._POOLSIDE_CHAIN_TIMEOUT_SECONDS
    assert cfg.extra_body["max_tokens"] == lc._CLOUD_CHAIN_MAX_TOKENS


def test_opencode_go_chain_request_caps_the_default_models_reasoning(monkeypatch) -> None:
    """The chain tier's actual request body must hold the default model's
    reasoning down alongside its token cap. Both models the slot has held
    spent all 8192 output tokens reasoning when left at their default:
    deepseek-v4.1-flash (2026-09-22, now `thinking: disabled`, covered by
    test_opencode_go_thinking_toggle_scope) and space-bunny-free (2026-10-05,
    now `reasoning_effort: low`)."""
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured["body"] = json
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"findings": []}'}}]},
        )

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    cfg = lc.replace(lc._opencode_go_chain_config(), key_loader=lambda: "k")
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])

    assert captured["body"]["model"] == "space-bunny-free"
    assert captured["body"]["reasoning_effort"] == "low"
    assert captured["body"]["max_tokens"] == lc._CLOUD_CHAIN_MAX_TOKENS


def test_opencode_go_thinking_toggle_scope(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_OPENCODE_GO_THINKING", raising=False)
    assert lc._opencode_go_extra_body("deepseek-v4.1-flash", "chat") == {
        "thinking": {"type": "disabled"},
    }
    # DeepSeek-specific parameter: never sent to other models, and never on
    # the Responses wire, where the field is not part of the schema.
    assert lc._opencode_go_extra_body("kimi-k2.6", "chat") == {}
    assert lc._opencode_go_extra_body("deepseek-v4.1-flash", "responses") == {}
    monkeypatch.setenv("GRUG_OPENCODE_GO_THINKING", "enabled")
    assert lc._opencode_go_extra_body("deepseek-v4.1-flash", "chat") == {}


def test_poolside_is_the_last_cloud_tier(monkeypatch) -> None:
    """Poolside laguna-s-2.1 answers again and has the best eval record of the
    reachable cloud models, so it is the last cloud tier, ahead of the Cave."""
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    tiers = lc._cloud_chain_tiers()
    assert [t.backend for t in tiers] == [
        Backend.OPENCODE_GO, Backend.OPENROUTER, Backend.POOLSIDE,
    ]
    assert tiers[-1].extra_body["max_tokens"] == lc._CLOUD_CHAIN_MAX_TOKENS


def test_cave_priority_is_byte_identical_to_pre_906_behavior(monkeypatch) -> None:
    """Regression pin: default priority must produce EXACTLY the same
    result and the same single httpx.post call today's deployments get -
    proving the grug#906 extraction changed nothing for them."""
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    findings_json = (
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "secret-in-log", '
        '"severity": "high", "message": "API key in log"}]}'
    )
    response = httpx.Response(200, json=_openai_json_response(findings_json))

    with patch.object(httpx, "post", return_value=response) as mock_post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=2)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert out.model_name == "test-model-id"
    assert len(out.findings) == 1
    assert out.findings[0].rule == "secret-in-log"
    mock_post.assert_called_once()


# --- Responses API wire (gpt-5.6-luna) --------------------------------------


def test_responses_wire_sends_input_and_text_format(monkeypatch) -> None:
    """opencode Go serves models like gpt-5.6-luna ONLY from /v1/responses,
    whose request shape differs from chat-completions in three ways that
    all matter. The OPENCODE_GO backend itself now defaults to the chat
    wire (deepseek-v4.1-flash, since 2026-09-15) - this test forces the
    responses wire explicitly rather than reading that default, so it keeps
    covering the responses-wire code path regardless of which model
    opencode-go currently points at."""
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(200, json={"model": "gpt-5.6-luna", "output": []})

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    cfg = lc.replace(
        lc._BACKEND_CONFIGS[lc.Backend.OPENCODE_GO],
        url="https://opencode.ai/zen/go/v1/responses",
        model="gpt-5.6-luna",
        wire="responses",
        key_loader=lambda: "k",
        extra_body={"max_tokens": 1234},
    )
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])
    body = captured["json"]
    assert "input" in body and "messages" not in body, "responses wire uses `input`"
    assert body["text"] == {"format": {"type": "json_object"}}, "JSON mode moves under text.format"
    assert "response_format" not in body
    # the cap is translated, not dropped -- an untranslated cap would leave a
    # runaway generation unbounded on this wire (the grug#883 failure mode)
    assert body["max_output_tokens"] == 1234
    assert "max_tokens" not in body


def test_opencode_go_sends_session_and_user_agent_headers(monkeypatch) -> None:
    """grug#984: opencode Go started 400ing every call with MissingSessionID
    once it began enforcing a distinctive User-Agent + a per-conversation
    x-opencode-session header on non-CLI HTTP clients - confirmed live against
    the real API. Both headers must be on every opencode-go request."""
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured["headers"] = headers
        return httpx.Response(200, json={"model": "gpt-5.6-luna", "output": []})

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    cfg = lc.replace(lc._BACKEND_CONFIGS[lc.Backend.OPENCODE_GO], key_loader=lambda: "k")
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])

    headers = captured["headers"]
    assert "python-httpx" not in headers.get("User-Agent", "")
    assert headers.get("User-Agent", "") != ""
    assert headers.get("x-opencode-session", "") != ""


def test_opencode_go_session_header_is_fresh_per_call(monkeypatch) -> None:
    """A session id frozen at _BACKEND_CONFIGS module-load time would still
    clear the 400 (the error only checks presence) but would collide every
    unrelated PR's review onto one opencode Go cache/routing key for the
    process's whole lifetime - exactly what dynamic_headers's lazy-callable
    shape (mirroring key_loader) exists to avoid."""
    captured: list = []

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured.append(headers["x-opencode-session"])
        return httpx.Response(200, json={"model": "gpt-5.6-luna", "output": []})

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    cfg = lc.replace(lc._BACKEND_CONFIGS[lc.Backend.OPENCODE_GO], key_loader=lambda: "k")
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])

    assert len(captured) == 2
    assert captured[0] != captured[1]


def test_dynamic_headers_cannot_override_authorization(monkeypatch) -> None:
    """Same FLINT #618 guard as extra_headers, extended to dynamic_headers -
    a lazily-computed header must not be able to silently replace the real
    bearer token either."""
    config = lc.BackendConfig(
        backend=Backend.POOLSIDE,
        url="http://example.test/v1/chat/completions",
        model="m",
        key_loader=lambda: "test-pool-key",
        dynamic_headers={"Authorization": lambda: "Bearer evil"},
    )
    with pytest.raises(lc._BackendConfigError, match="must not contain Authorization"):
        lc._call_backend(config, messages=[{"role": "user", "content": "hi"}])


def test_chat_wire_is_unchanged(monkeypatch) -> None:
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        captured["json"] = json
        return httpx.Response(200, json={"model": "m", "choices": []})

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    cfg = lc.replace(lc._BACKEND_CONFIGS[lc.Backend.POOLSIDE], key_loader=lambda: "k")
    lc._call_backend(cfg, [{"role": "user", "content": "hi"}])
    assert "messages" in captured["json"] and "input" not in captured["json"]
    assert captured["json"]["response_format"] == {"type": "json_object"}


def test_responses_envelope_picks_the_message_block_not_reasoning() -> None:
    """A reasoning model emits `reasoning` BEFORE `message` in output[].
    Assuming output[0] hands the parser a reasoning block and reports a
    confusing "missing content" while the real answer sits one element later.
    Verified live: gpt-5.6-luna returns ['reasoning', 'message']."""
    body = {
        "model": "gpt-5.6-luna",
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": '{"findings": []}'}]},
        ],
    }
    out = provider_wire.responses_envelope_to_chat(body)
    assert out["choices"][0]["message"]["content"] == '{"findings": []}'
    assert out["model"] == "gpt-5.6-luna"


def test_responses_incomplete_maps_to_length_finish_reason() -> None:
    """`incomplete` is this wire's truncation signal. grug#851 exists so a
    truncated generation never reads as a clean empty review."""
    body = {
        "model": "gpt-5.6-luna",
        "status": "incomplete",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "{"}]}],
    }
    assert provider_wire.responses_envelope_to_chat(body)["choices"][0]["finish_reason"] == "length"


def test_responses_envelope_without_text_degrades_to_none() -> None:
    """Unexpected shapes degrade to content=None, which _parse_response
    already diagnoses precisely (grug#881) rather than raising."""
    body = {"model": "m", "status": "completed", "output": [{"type": "reasoning"}]}
    assert provider_wire.responses_envelope_to_chat(body)["choices"][0]["message"]["content"] is None


@pytest.mark.parametrize("output,status", [
    (True, "completed"),
    (1e309, "completed"),
    ([{"type": "message", "content": 1e309}], "completed"),
    ([], 1e309),
])
def test_responses_envelope_wrong_kind_shapes_do_not_raise(output, status) -> None:
    """grug#2375: a number of the wrong kind in a model answer must not end
    the reading of the whole answer."""
    out = provider_wire.responses_envelope_to_chat(
        {"model": "m", "status": status, "output": output},
    )
    assert out["choices"][0]["message"]["content"] is None
    assert isinstance(out["choices"][0]["finish_reason"], str)


def test_parse_response_normalises_a_responses_envelope() -> None:
    """End-to-end through the real parser: shape detection means all six
    _call_backend call sites work unchanged."""
    payload = {
        "model": "gpt-5.6-luna",
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(
                {"findings": [{"path": "a.py", "line": 1, "rule": "r",
                               "severity": "high", "message": "m"}]})}]},
        ],
    }
    findings, model, err = lc._parse_response(httpx.Response(200, json=payload))
    assert err == ""
    assert model == "gpt-5.6-luna"
    assert len(findings) == 1 and findings[0].severity == "high"


# --- grug#939: a starved cohort is not a failed one -------------------------
#
# `_run_staged_cohorts` synthesizes a placeholder for every cohort it never
# reaches, which is what makes them countable at all - but the placeholder is
# `kind="all_failed"`, so a cohort nobody opened arrived at the author
# indistinguishable from one that called a model and broke.


def test_retried_cohort_starves_the_cohorts_after_it() -> None:
    """The cascade behind the live reports: one retryable failure spends two
    model calls before the NEXT cohort is attempted at all, so a later cohort
    is skipped for budget and never runs."""
    elapsed = [0.0]
    attempted: list[int] = []

    def run(index: int) -> LlmReviewResponse:
        attempted.append(index)
        elapsed[0] += 200.0
        if index == 1:
            return LlmReviewResponse(kind="parse_failed", error="unparseable")
        return LlmReviewResponse(
            kind="reviewed", backend_used=Backend.CAVE, model_name="coder",
        )

    responses = lc._run_staged_cohorts(
        cohort_count=4, run_cohort=run, budget_seconds=700,
        reserve_seconds=100, cancel_event=None, clock=lambda: elapsed[0],
    )

    # Cohort 2 (index 1) burned its retry, so cohort 4 (index 3) never ran.
    assert attempted == [0, 1, 1, 2], attempted
    _, failed = lc._partition_cohort_responses(responses)
    assert failed == [2, 4], failed
    assert lc._unattempted_cohort_indexes(responses) == (4,), (
        "cohort 4 was never attempted and must not be lumped in with cohort 2, "
        "which ran and failed"
    )


def test_unattempted_cohorts_are_a_subset_of_failed_not_a_replacement() -> None:
    """`completed_cohorts`/`fraction` must not move (the eval harness reads
    them); the new field only says which of the shortfall was never opened."""
    plan = ReviewPlan(
        cohorts=(_plan_cohort("a"), _plan_cohort("b"), _plan_cohort("c")),
        total_diff_chars=100,
        total_cohorts_planned=3,
    )
    responses = [
        LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.CAVE, model_name="m",
        ),
        LlmReviewResponse(kind="parse_failed", error="unparseable"),
        LlmReviewResponse(
            kind="all_failed",
            error="cohort skipped: staged review budget exhausted",
        ),
    ]

    merged = lc._merge_cohort_responses(responses, 1, None, plan)
    coverage = merged.coverage

    assert coverage.completed_cohorts == 1
    assert coverage.failed_cohorts == (2, 3)
    assert coverage.unattempted_cohorts == (3,)
    assert set(coverage.unattempted_cohorts) <= set(coverage.failed_cohorts)


def test_merge_with_zero_successes_keeps_failed_and_starved_apart() -> None:
    """grug#985: one cohort really broke, the next was never opened, none
    succeeded. The merged response keeps the honest split in `coverage` so the
    renderer can tell this from every cohort having run and failed."""
    plan = ReviewPlan(
        cohorts=(_plan_cohort("a"), _plan_cohort("b")),
        total_diff_chars=100,
        total_cohorts_planned=2,
    )
    responses = [
        LlmReviewResponse(kind="parse_failed", error="unparseable"),
        LlmReviewResponse(
            kind="all_failed",
            error="cohort skipped: staged review budget exhausted",
        ),
    ]

    merged = lc._merge_cohort_responses(responses, 1, None, plan)

    assert merged.kind == "parse_failed"
    assert merged.coverage.completed_cohorts == 0
    assert merged.coverage.failed_cohorts == (1, 2)
    assert merged.coverage.unattempted_cohorts == (2,)


def test_cohort_failure_reasons_carry_the_cause_not_just_the_index() -> None:
    """grug#818 needs to tell transient from terminal in telemetry; the index
    alone cannot."""
    responses = [
        LlmReviewResponse(
            kind="reviewed", backend_used=Backend.CAVE, model_name="m",
        ),
        LlmReviewResponse(kind="parse_failed", error="unparseable"),
        LlmReviewResponse(
            kind="all_failed",
            error="cohort skipped: staged review budget exhausted",
        ),
    ]

    reasons = lc._cohort_failure_reasons(responses, [2, 3])

    assert reasons["2"].startswith("parse_failed: unparseable")
    assert "budget exhausted" in reasons["3"]
    assert "1" not in reasons


def test_unwalked_paths_cover_failed_and_truncated_cohorts() -> None:
    from review_pipeline import ReviewabilityConcern

    plan = ReviewPlan(
        cohorts=(
            ReviewCohort(label="a", hunk_indexes=(0,), paths=("a.py",), diff_chars=1,
                         oversized=False, layers=()),
            ReviewCohort(label="b", hunk_indexes=(1,), paths=("b.py", "c.py"), diff_chars=1,
                         oversized=False, layers=()),
        ),
        total_diff_chars=2,
        concerns=(ReviewabilityConcern(kind="plan-truncated", message="1 cut",
                                       paths=("z.py",)),),
        total_cohorts_planned=3,
    )
    assert lc._unwalked_paths(plan, [2]) == ("b.py", "c.py", "z.py")
    assert lc._unwalked_paths(plan, []) == ("z.py",)


# --- OpenRouter free-tier refusals are a retry-later outage (epic #869) -----
#
# Operator decision 2026-09-23: grug's OpenRouter key runs ONLY on the free
# tier, which refuses intermittently with a 403 "Key limit exceeded" (or a 402
# about credits). That is known flakiness, not a dead key: it must fall
# through, defer the learn job, and never page. A real revoked key (401) still
# must.

_FREE_TIER_403 = {"error": {"code": 403, "message": "Key limit exceeded (total limit)"}}
_FREE_TIER_402 = {"error": {"code": 402, "message": "Insufficient credits. Add more using https://openrouter.ai/settings/credits"}}
_INVALID_KEY_401 = {"error": {"code": 401, "message": "User not found."}}


@pytest.mark.parametrize("status,body", [
    (403, _FREE_TIER_403),
    (402, _FREE_TIER_402),
    (429, {"error": {"code": 429, "message": "Rate limit exceeded: free-models-per-day"}}),
])
def test_openrouter_free_tier_refusals_classify_as_rate_limited(status, body) -> None:
    text = availability._backend_error_message(httpx.Response(status, json=body))
    assert lc.classify_backend_failure(
        backend_value="openrouter", status=status, error_message=text,
    ) == "rate_limited"


@pytest.mark.parametrize("backend_value,status,body", [
    ("openrouter", 401, _INVALID_KEY_401),
    ("openrouter", 403, {"error": {"code": 403, "message": "Your input was flagged"}}),
    ("openrouter", 403, {}),
    ("openrouter", 404, {"error": {"message": "No endpoints found"}}),
    # Only OpenRouter's refusal bodies are known to mean "free tier, later".
    ("poolside", 402, {"error": {"message": "out of credits"}}),
])
def test_genuine_config_failures_stay_unusable(backend_value, status, body) -> None:
    text = availability._backend_error_message(httpx.Response(status, json=body))
    assert lc.classify_backend_failure(
        backend_value=backend_value, status=status, error_message=text,
    ) == "unusable"


def test_free_tier_refusal_logs_the_non_paging_token(caplog) -> None:
    # The llm_backend_unusable monitor pages. A free-tier refusal is expected
    # flakiness on this deployment, so it gets its own token.
    with caplog.at_level(logging.INFO, logger=lc.log.name):
        lc._log_backend_failure(
            backend_value="openrouter", status=403, error="http_403",
            error_message="Key limit exceeded (total limit)",
        )
        lc._log_backend_failure(
            backend_value="openrouter", status=401, error="http_401",
            error_message="User not found.",
        )
    msgs = [r.msg for r in caplog.records]
    assert msgs == ["llm_backend_rate_limited", "llm_backend_unusable"]


def test_classify_learning_free_tier_403_falls_through_to_poolside(caplog) -> None:
    # Odd install: OpenRouter is primary and refuses with the free-tier body;
    # Poolside answers, so the reply is classified with no page.
    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json=_FREE_TIER_403)
        return httpx.Response(200, json=_openai_json_response(
            '{"durable": false, "learning": "", "scope_path": ""}'))
    with caplog.at_level(logging.INFO, logger=lc.log.name):
        with patch.object(httpx, "post", side_effect=fake_post):
            out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=3)
    assert out == {"durable": False, "learning": "", "scope_path": ""}
    msgs = [r.msg for r in caplog.records]
    assert "llm_backend_rate_limited" in msgs
    assert "llm_backend_unusable" not in msgs


def test_classify_learning_every_backend_free_tier_refusing_is_deferred(monkeypatch, caplog) -> None:
    # Every backend refusing for a retry-later reason: not a verdict, not
    # unusable. The caller defers the job instead of completing or DLQing it.
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)

    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json=_FREE_TIER_403)
        return httpx.Response(429, json={"error": {"message": "slow down"}})
    with caplog.at_level(logging.INFO, logger=lc.log.name):
        with patch.object(httpx, "post", side_effect=fake_post):
            with pytest.raises(lc.LearnClassifierUnavailable) as info:
                lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert set(info.value.statuses) == {"openrouter:http_403", "poolside:http_429"}
    assert "llm_backend_unusable" not in [r.msg for r in caplog.records]


def test_classify_learning_free_tier_plus_dead_backend_is_deferred(monkeypatch) -> None:
    # The live 2026-09-23 mix: Poolside unfunded (402), OpenRouter free tier
    # over its limit. The free tier recovers on its own, so this defers
    # rather than dropping the reply as #1050 did.
    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json=_FREE_TIER_403)
        return httpx.Response(402, json={"error": {"message": "payment required"}})
    with patch.object(httpx, "post", side_effect=fake_post):
        with pytest.raises(lc.LearnClassifierUnavailable):
            lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)


def test_classify_learning_invalid_key_401_everywhere_is_still_unusable(caplog) -> None:
    response = httpx.Response(401, json=_INVALID_KEY_401)
    with caplog.at_level(logging.ERROR, logger=lc.log.name):
        with patch.object(httpx, "post", return_value=response):
            with pytest.raises(lc.LearnClassifierUnusable):
                lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert [r.msg for r in caplog.records] == ["llm_backend_unusable"] * 2


def test_interactive_order_adds_opencode_go_only_when_configured(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_OPENCODE_GO_API_KEY_SSM", raising=False)
    assert lc._interactive_backend_order(2) == (Backend.POOLSIDE, Backend.OPENROUTER)
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/some/param")
    assert lc._interactive_backend_order(3) == (
        Backend.OPENROUTER, Backend.POOLSIDE, Backend.OPENCODE_GO,
    )


def test_classify_learning_falls_through_to_opencode_go(monkeypatch) -> None:
    # Both free/unfunded backends refusing: the already-configured opencode Go
    # tier answers, so the job needs no deferral at all.
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/some/param")

    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json=_FREE_TIER_403)
        if "opencode" in url:
            return httpx.Response(200, json=_openai_json_response(
                '{"durable": false, "learning": "", "scope_path": ""}'))
        return httpx.Response(402, json={})
    with patch.object(httpx, "post", side_effect=fake_post) as post:
        out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert out == {"durable": False, "learning": "", "scope_path": ""}
    assert post.call_count == 3


def test_review_arm_free_tier_refusal_does_not_page(caplog) -> None:
    # The review path logs through the same helper; its SaaS arm must not
    # emit the paging token for a free-tier refusal either.
    response = httpx.Response(403, json=_FREE_TIER_403)
    with caplog.at_level(logging.INFO, logger=lc.log.name):
        with patch.object(httpx, "post", return_value=response):
            outcome = lc._run_review_arm(
                Backend.OPENROUTER, [{"role": "user", "content": "x"}], "v1", {},
                config_override=lc._BACKEND_CONFIGS[Backend.OPENROUTER],
            )
    assert outcome.kind == "http_failed"
    msgs = [r.msg for r in caplog.records]
    assert "llm_backend_rate_limited" in msgs
    assert "llm_backend_unusable" not in msgs


@pytest.mark.parametrize("status", [400, 422])
def test_classify_learning_permanent_4xx_redrives_rather_than_defers(status) -> None:
    # Codex adversarial review: a 400/422 is a request or wire regression
    # that waiting never fixes. Deferring it would hide it for a week; it
    # keeps the plain redrive toward the DLQ, whose monitor surfaces it.
    response = httpx.Response(status, json={"error": {"message": "bad request"}})
    with patch.object(httpx, "post", return_value=response):
        out = lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert out is None


def test_classify_learning_permanent_4xx_plus_free_tier_refusal_defers() -> None:
    # One backend has a request bug, the other is only rate limited: the
    # rate-limited one can still answer later, so the job waits for it.
    def fake_post(url, **kw):
        if "openrouter" in url:
            return httpx.Response(403, json=_FREE_TIER_403)
        return httpx.Response(400, json={})
    with patch.object(httpx, "post", side_effect=fake_post):
        with pytest.raises(lc.LearnClassifierUnavailable) as info:
            lc.classify_learning("q", "f", {"rule_name": "r"}, installation_id=2)
    assert info.value.statuses == ("openrouter:http_403",)


# --- 2026-09-26: deep pass off the Sparks, capped Cave, on-demand switch ---


def test_deep_append_under_cloud_priority_answers_from_cloud_not_cave(monkeypatch) -> None:
    """Operator decision 2026-09-26: the deep pass moves to the cloud chain.
    A healthy OpenCode Go answers it; the Cave reasoner is never called."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    _pin_deepseek_primary(monkeypatch)
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.OPENCODE_GO,)
    post.assert_called_once()
    assert post.call_args.kwargs["headers"].get("X-Spark-Caller") is None


def test_deep_append_falls_back_to_capped_cave_reasoner_when_cloud_is_down(monkeypatch) -> None:
    """The Cave stays the last fallback only, and with its completion cap."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    cave = httpx.Response(200, json=_openai_json_response('{"findings": []}'))
    go_429 = httpx.Response(429, json={"error": {"message": "Go usage limit exceeded"}})

    pool_down = httpx.ConnectError("poolside unreachable")
    with patch.object(httpx, "post", side_effect=[go_429, pool_down, cave]) as post:
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE_REASONER,)
    assert post.call_count == 3
    assert post.call_args_list[2].kwargs["json"]["max_tokens"] == 6_144


def test_deep_append_under_cave_priority_is_unchanged(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    response = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", return_value=response) as post:
        out = lc.review_reasoner_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.backends_used == (Backend.CAVE_REASONER,)
    post.assert_called_once()


def test_free_tier_parse_failure_falls_through_to_cave(monkeypatch) -> None:
    """grug#1025: a garbled `:free` answer must not become the review and
    block the Cave. OpenCode Go refuses, the free model returns junk, the
    Cave answers."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    go_429 = httpx.Response(429, json={"error": {"message": "Go usage limit exceeded"}})
    junk = httpx.Response(200, json=_openai_json_response("not json at all"))
    cave = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    pool_down = httpx.ConnectError("poolside unreachable")
    with patch.object(httpx, "post", side_effect=[go_429, junk, pool_down, cave]) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert post.call_count == 4


def test_opencode_go_parse_failure_is_still_the_answer_after_a_free_tier_miss(
    monkeypatch,
) -> None:
    """Only the free tier's parse failure is demoted to a miss; OpenCode Go's
    stays the answer, so no Cave call doubles an answered review."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    junk = httpx.Response(200, json=_openai_json_response("not json at all"))

    with patch.object(httpx, "post", side_effect=[junk, junk, junk]) as post:
        out = _one_ladder_walk([_hunk()], installation_id=1)

    assert out.kind == "parse_failed"
    assert out.backend_used == Backend.OPENCODE_GO
    assert post.call_count == 3


def _big_risky_hunks() -> list[Hunk]:
    body = "@@ -0,0 +1,300 @@\n" + "\n".join(f"+line {i}" for i in range(300))
    return [Hunk(path="src/auth/session.py", body=body)]


def test_deep_escalation_on_demand_ignores_size_path_and_sample(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_DEEP_ESCALATION", "on_demand")
    decision = lc.decide_deep_escalation(
        _big_risky_hunks(), {"title": "t", "body": "b"},
        sample_rate=1.0, diff_line_threshold=10,
    )
    assert decision.escalate is False
    assert decision.reasons == ()


def test_deep_escalation_on_demand_honors_an_explicit_request(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_DEEP_ESCALATION", "on_demand")
    decision = lc.decide_deep_escalation(
        [_hunk()], {"title": "fix: x", "body": "please deep review this"},
        sample_rate=0.0,
    )
    assert decision.escalate is True
    assert decision.reasons == ("explicit_deep_review",)


def test_deep_escalation_auto_keeps_every_trigger(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_DEEP_ESCALATION", raising=False)
    decision = lc.decide_deep_escalation(
        _big_risky_hunks(), {"title": "t", "body": "b"},
        sample_rate=1.0, diff_line_threshold=10,
    )
    assert decision.escalate is True
    assert len(decision.reasons) >= 2


def test_deep_escalation_invalid_mode_falls_back_to_auto(monkeypatch, caplog) -> None:
    monkeypatch.setenv("GRUG_DEEP_ESCALATION", "sometimes")
    with caplog.at_level("WARNING"):
        assert lc._deep_escalation_mode() == "auto"
    assert any("deep_escalation_mode_invalid" in r.message for r in caplog.records)


# --- 2026-09-26: Go breaker, degenerate empty reviews, cloud judge ---


def _go_limit_429(retry_after: str = "3600") -> httpx.Response:
    return httpx.Response(
        429,
        headers={"retry-after": retry_after},
        json={
            "type": "error",
            "error": {"type": "GoUsageLimitError", "message": "Go usage limit exceeded"},
            "metadata": {"limitName": "monthly"},
        },
    )


def test_opencode_go_usage_limit_opens_breaker_and_skips_go_until_retry_after(
    monkeypatch,
) -> None:
    """One refused call per window, not one per review. Pinned to a PAID
    primary (the revert target): free models are exempt from the breaker
    (test_usage_limit_breaker_never_blocks_the_free_models)."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    paid = "deepseek-v4.1-flash"
    monkeypatch.setattr(lc, "_OPENCODE_GO_MODEL", paid)
    monkeypatch.setitem(
        lc._BACKEND_CONFIGS, Backend.OPENCODE_GO,
        lc.replace(lc._BACKEND_CONFIGS[Backend.OPENCODE_GO], model=paid),
    )
    ok = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", side_effect=[_go_limit_429("105419"), ok, ok]) as post:
        review_diff(assemble_evidence([_hunk()]), installation_id=1)
        review_diff(assemble_evidence([_hunk()]), installation_id=1)

    urls = [c.args[0] for c in post.call_args_list]
    assert sum("opencode.ai" in u for u in urls) == 1
    assert not availability._opencode_go_available()
    assert availability._opencode_go_available(now=lc.time.time() + 105_420)


def test_ordinary_opencode_go_429_does_not_open_breaker() -> None:
    availability._note_opencode_go_response(
        httpx.Response(429, json={"error": {"message": "slow down"}}),
    )
    assert availability._opencode_go_available()


def test_breaker_caps_an_absurd_retry_after() -> None:
    availability._note_opencode_go_response(_go_limit_429("99999999"))
    assert availability._opencode_go_available(
        now=lc.time.time() + availability._OPENCODE_GO_MAX_BLOCK_SECONDS + 1,
    )


def test_breaker_honours_an_http_date_retry_after() -> None:
    from email.utils import formatdate

    availability._note_opencode_go_response(
        _go_limit_429(formatdate(lc.time.time() + 1800, usegmt=True)),
    )
    assert not availability._opencode_go_available(now=lc.time.time() + 1700)
    assert availability._opencode_go_available(now=lc.time.time() + 1900)


def test_open_breaker_drops_go_from_interactive_order(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/x")
    assert Backend.OPENCODE_GO in lc._interactive_backend_order(1)
    availability._note_opencode_go_response(_go_limit_429())
    assert Backend.OPENCODE_GO not in lc._interactive_backend_order(1)


def _usage_response(content: str, prompt_tokens: int, completion_tokens: int) -> httpx.Response:
    body = _openai_json_response(content)
    body["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    return httpx.Response(200, json=body)


def test_degenerate_empty_review_falls_through_to_the_next_tier(
    monkeypatch, caplog, review_attempt_pr,
) -> None:
    """Seen live: `{"findings": []}` in 7 output tokens for a 10-20k-token
    diff, published as a clean pass. It is a miss; Poolside answers."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    counted: list = []
    import observability
    monkeypatch.setattr(observability, "emit_count", lambda *a, **k: counted.append((a, k)))
    degenerate = _usage_response('{"findings": []}', 15_000, 7)
    real = _usage_response(
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
        '"severity": "medium", "message": "m"}]}', 15_000, 400,
    )

    with patch.object(
        httpx, "post", side_effect=[_go_limit_429(), degenerate, real],
    ) as post:
        evidence = assemble_evidence([_large_hunk()], pr_context=review_attempt_pr)
        out = review_diff(evidence, installation_id=42)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    assert len(out.findings) == 1
    assert post.call_count == 3
    assert counted and counted[0][0][0] == "grug.elder.degenerate_empty_review"
    assert counted[0][1]["tags"] == {
        "backend": Backend.OPENROUTER.value, "model": "test-model-id",
    }
    [warning] = [r for r in caplog.records if r.message == "llm_review_degenerate_empty"]
    _assert_review_attempt_log_context(warning)
    assert (warning.backend, warning.model) == (Backend.OPENROUTER.value, "test-model-id")
    assert (warning.input_tokens, warning.output_tokens) == (15_000, 7)


def test_small_empty_review_is_not_degenerate() -> None:
    assert not review_ladder._is_degenerate_empty_review((), {"input_tokens": 900, "output_tokens": 7})
    assert not review_ladder._is_degenerate_empty_review((), {"input_tokens": 15_000, "output_tokens": 300})
    assert not review_ladder._is_degenerate_empty_review((), {})
    assert review_ladder._is_degenerate_empty_review((), {"input_tokens": 15_000, "output_tokens": 7})
    # grug#1642: inside a review the diff's size decides, not the prompt's.
    usage = {"input_tokens": 23_000, "output_tokens": 7}
    assert not review_ladder._is_degenerate_empty_review((), usage, len(_hunk().body))
    assert review_ladder._is_degenerate_empty_review((), usage, len(_large_hunk().body))


def test_judge_truncated_at_output_cap_is_a_failure_not_a_verdict() -> None:
    """Seen live: 33,857 input tokens, hit the 4,096 cap, empty preview."""
    # Parseable on its own, so only the finish_reason check can reject it.
    body = _openai_json_response(
        '{"verdicts": [{"index": 0, "is_real_bug": false, "reasoning": "cut"}]}',
    )
    body["choices"][0]["finish_reason"] = "length"
    finding = {"rule_name": "r", "file": "src/x.py", "line": 1,
               "severity": "low", "message": "m"}
    cave = lc._cave_judge_config()
    with patch.object(httpx, "post", return_value=httpx.Response(200, json=body)):
        assert lc.judge_findings(
            [finding],
            assemble_evidence([_hunk()]),
            installation_id=1,
            config=cave,
        ) == ()


_JUDGED = {"rule_name": "r", "category": "c", "file": "src/x.py", "line": 1, "severity": "low", "message": "m"}


class _JudgeClock:
    """A clock the judge's HTTP calls and backoffs move. Like a real one it
    never shows the same time twice: each reading moves it a hair."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        self.now += 1e-6
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _ask_cave_judge(monkeypatch, answers):
    """judge_findings on the in-cluster judge, over `answers`: one (seconds,
    answer) per HTTP call. Returns its verdicts, the timeout each call got and
    the seconds that passed. A call past its timeout ends in one."""
    clock = _JudgeClock()
    monkeypatch.setattr(lc.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", clock.sleep)
    timeouts = []

    def post(_url, *, timeout, **_kw):
        seconds, answer = answers[len(timeouts)]
        timeouts.append(timeout)
        clock.now += min(seconds, timeout)
        if seconds > timeout:
            raise httpx.ReadTimeout("no answer")
        if isinstance(answer, Exception):
            raise answer
        return answer

    with patch.object(httpx, "post", side_effect=post):
        verdicts = lc.judge_findings(
            [_JUDGED], assemble_evidence([_hunk()]), installation_id=1,
            config=lc._cave_judge_config(),
        )
    return (
        [v.is_real_bug for v in verdicts],
        [round(t, 3) for t in timeouts],
        round(clock.now - 1000.0, 3),
    )


def _judge_failure(caplog) -> str:
    """The kind the judge logged when it gave up."""
    (kind,) = [r.kind for r in caplog.records if r.getMessage() == "judge_backend_failed"]
    return kind


def _judge_verdict():
    return httpx.Response(200, json=_openai_json_response(
        '{"verdicts": [{"index": 0, "is_real_bug": true, "confidence": 0.9, "reasoning": "seen"}]}',
    ))


def test_the_cave_judge_has_180_seconds_for_one_answer(monkeypatch) -> None:
    verdicts, timeouts, took = _ask_cave_judge(monkeypatch, [(170, _judge_verdict())])
    assert (verdicts, timeouts, took) == ([True], [180.0], 170)


def test_the_cave_judge_does_not_start_over_after_a_timeout(monkeypatch, caplog) -> None:
    verdicts, timeouts, took = _ask_cave_judge(monkeypatch, [(999, None)] * 3)
    assert (verdicts, timeouts, took) == ([], [180.0], 180)
    assert _judge_failure(caplog) == "ReadTimeout"


@pytest.mark.parametrize("failure", [
    httpx.Response(429, json={}),
    httpx.Response(503, json={}),
    httpx.ConnectError("refused"),
    httpx.RemoteProtocolError("closed"),
], ids=["429", "503", "refused", "closed"])
def test_the_cave_judge_tries_again_after_a_fast_failure(failure, monkeypatch) -> None:
    verdicts, timeouts, took = _ask_cave_judge(
        monkeypatch, [(1, failure), (1, failure), (20, _judge_verdict())],
    )
    assert verdicts == [True]
    assert len(timeouts) == 3
    assert took < 60


@pytest.mark.parametrize(("slow", "calls", "total"), [
    # 80 seconds are left for the second try, and it uses them up.
    (100, 2, 180),
    # Under ten seconds are left: too little to start another try.
    (175, 1, 175),
])
def test_the_cave_judges_tries_share_the_180_seconds(monkeypatch, slow, calls, total) -> None:
    busy = httpx.Response(503, json={})
    verdicts, timeouts, took = _ask_cave_judge(monkeypatch, [(slow, busy), (170, busy), (1, _judge_verdict())])
    assert verdicts == []
    assert len(timeouts) == calls
    assert total <= took <= 180


def test_the_review_deadline_ends_the_cave_judges_call(monkeypatch, caplog) -> None:
    """With 40 seconds left, the call gets those and not its own limit."""
    with lc._review_deadline(1040.0):
        verdicts, timeouts, took = _ask_cave_judge(monkeypatch, [(999, None)] * 3)
    assert (verdicts, timeouts, took) == ([], [40.0], 40)
    assert _judge_failure(caplog) == "ReviewDeadlineReached"


def test_the_cave_judges_call_fits_the_review_and_the_job() -> None:
    import consumer

    review_budget = lc._staged_review_budget_s()
    assert lc._CAVE_JUDGE_SECONDS < review_budget < consumer._MAX_REVIEW_JOB_TIMEOUT_S


def test_cloud_judge_configs_empty_under_cave_priority(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    assert lc.cloud_judge_configs() == []


def test_cloud_judge_configs_put_poolside_first_and_cap_output(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    configs = lc.cloud_judge_configs()
    assert [c.backend for c in configs] == [Backend.POOLSIDE, Backend.OPENROUTER]
    assert all(c.extra_body["max_tokens"] == 4_096 for c in configs)
    assert all(c.backend != Backend.CAVE for c in configs)


def test_poolside_parse_failure_falls_through_to_cave(monkeypatch) -> None:
    """2026-09-27: laguna-s-2.1 on Poolside answered in prose with no JSON
    18 times in 45 minutes, and each became the review. A fallback tier's
    parse failure is a miss; the Cave answers."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    go_down = httpx.ConnectError("opencode go unreachable")
    prose = httpx.Response(
        200, json=_openai_json_response("Grug squint at the stone. One thing bites."),
    )
    cave = httpx.Response(200, json=_openai_json_response('{"findings": []}'))

    with patch.object(httpx, "post", side_effect=[go_down, prose, cave]) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.CAVE
    assert post.call_count == 3


@pytest.mark.parametrize("arm", ["judge", Backend.CAVE, Backend.CAVE_REASONER])
def test_every_cave_arm_turns_thinking_off_in_both_dialects(arm, monkeypatch) -> None:
    """The Cave arms ask the gateway for `spark:warm-any`, so the model is
    whatever is warm. vLLM models honor `chat_template_kwargs.enable_thinking`;
    the Ollama-served nemotron ignores it and only honors
    `reasoning_effort: "none"`. Measured 2026-10-05 through the gateway: with
    only enable_thinking=false, nemotron wrote 2339 chars of hidden reasoning
    on a 2-line diff; with reasoning_effort none, zero. On real cohorts the
    reasoning filled max_tokens and returned empty content (finish_reason
    length): about 90 failed reviews in a week. The coder arm sent neither."""
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gw.example.svc:8080")
    cfg = lc._cave_judge_config() if arm == "judge" else lc._cave_review_config(arm)
    assert cfg is not None
    assert cfg.extra_body["reasoning_effort"] == "none"
    assert cfg.extra_body["chat_template_kwargs"] == {"enable_thinking": False}


def test_the_default_primary_is_deepseek_flash_with_thinking_off() -> None:
    """assay review_quality under this reviewer's real system prompt (2026-10-08):
    deepseek-v4.1-flash with thinking disabled caught 100% / 93% of planted
    defects at 10k / 40k tokens with 0% timeouts; the MiMo models fell to
    71-86% with timeouts. The production default is read from the constant,
    not the pinned test primary."""
    assert lc._OPENCODE_GO_DEFAULT_MODEL == "deepseek-v4.1-flash"
    assert lc._opencode_go_extra_body("deepseek-v4.1-flash", "chat") == {"thinking": {"type": "disabled"}}
    assert lc._opencode_go_extra_body("mimo-v2.5", "chat") == {"thinking": {"type": "disabled"}}
assert lc._opencode_go_extra_body("longcat-2.5-preview-free", "chat") == {}


def test_space_bunny_keeps_its_low_effort_body_in_case_it_returns(monkeypatch) -> None:
    """space-bunny-free is free and unlimited on OpenCode Go (limited-time
    promotion), not used for training, 0-day retention. It is a reasoning
    model: at its default effort it spent all 8192 output tokens reasoning on
    real cohorts of a large infrastructure-repo PR (95-163s, no content). At reasoning_effort low it
    answered in 3-8s and caught 3/3 planted bugs twice (2026-10-05). It
    rejects reasoning_effort none and thinking.disabled with HTTP 400, so low
    is the floor."""
    monkeypatch.delenv("GRUG_OPENCODE_GO_REASONING_EFFORT", raising=False)
    assert lc._opencode_go_extra_body("space-bunny-free", "chat") == {"reasoning_effort": "low"}
    monkeypatch.setenv("GRUG_OPENCODE_GO_REASONING_EFFORT", "medium")
    assert lc._opencode_go_extra_body("space-bunny-free", "chat") == {"reasoning_effort": "medium"}
    # Never on the Responses wire, where the field has a different shape.
    assert lc._opencode_go_extra_body("space-bunny-free", "responses") == {}


# --- second OpenCode Go model + empty-review consensus --------------------


def _degenerate_response() -> httpx.Response:
    return _usage_response('{"findings": []}', 15_000, 7)


def test_second_opencode_go_model_is_tier_two_when_configured(monkeypatch) -> None:
    """A second free OpenCode Go model (longcat-2.5-preview-free) sits right
    after the primary: same endpoint, its own model and body. Unset, the
    chain is unchanged."""
    monkeypatch.delenv("GRUG_OPENCODE_GO_SECOND_MODEL", raising=False)
    assert [t.model for t in lc._cloud_chain_tiers()][:1] == [lc._OPENCODE_GO_MODEL]
    assert all(t.model != "longcat-2.5-preview-free" for t in lc._cloud_chain_tiers())

    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    tiers = lc._cloud_chain_tiers()
    assert tiers[1].backend is Backend.OPENCODE_GO
    assert tiers[1].model == "longcat-2.5-preview-free"
    assert tiers[1].url == lc._OPENCODE_GO_URL
    # Its own body: never the primary's reasoning_effort, always the cap.
    assert tiers[1].extra_body == {"max_tokens": lc._CLOUD_CHAIN_MAX_TOKENS}
    assert tiers[1].timeout_seconds == lc._POOLSIDE_CHAIN_TIMEOUT_SECONDS


def test_two_models_agreeing_on_no_findings_is_a_clean_review(monkeypatch, caplog) -> None:
    """One short empty answer can be a skim (DeepSeek missed a cleanly placed
    bug that way, 2026-10-05). Two DIFFERENT models both answering empty is
    agreement: accept it instead of walking the rest of the chain, which
    burned the staged budget and starved later cohorts."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    _pin_deepseek_primary(monkeypatch)
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "mimo-v2.5")
    with caplog.at_level("INFO"), patch.object(
        httpx, "post", side_effect=[_degenerate_response(), _degenerate_response()],
    ) as post:
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.findings == ()
    assert post.call_count == 2  # no Poolside, no Cave
    assert post.call_args_list[1].kwargs["json"]["model"] == "mimo-v2.5"
    assert any(r.getMessage() == "llm_cloud_empty_consensus" for r in caplog.records)


def test_second_model_findings_win_over_a_primary_skim(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    real = _usage_response(
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
        '"severity": "medium", "message": "m"}]}', 15_000, 400,
    )
    with patch.object(httpx, "post", side_effect=[_degenerate_response(), real]) as post:
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert len(out.findings) == 1
    assert post.call_count == 2


def test_second_model_parse_failure_is_a_miss_not_the_answer(monkeypatch) -> None:
    """grug#1025 applies to every fallback tier: only the PRIMARY model's
    garbled answer stays the review. The second model returning prose moves
    the chain on."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    junk = httpx.Response(200, json=_openai_json_response("I will now review the diff."))
    real = _usage_response(
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
        '"severity": "medium", "message": "m"}]}', 15_000, 400,
    )
    with patch.object(
        httpx, "post", side_effect=[httpx.ConnectError("go down"), junk, real],
    ) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    assert post.call_count == 3


def test_the_same_model_twice_is_not_consensus(monkeypatch) -> None:
    """Agreement needs two different models; one empty answer then a dead
    second tier still walks on."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    real = _usage_response(
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
        '"severity": "medium", "message": "m"}]}', 15_000, 400,
    )
    with patch.object(
        httpx, "post",
        side_effect=[_degenerate_response(), httpx.ConnectError("longcat down"), real],
    ) as post:
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.backend_used == Backend.POOLSIDE
    assert post.call_count == 3


def test_usage_limit_breaker_never_blocks_the_free_models(monkeypatch) -> None:
    """The breaker exists for the PAID monthly quota. Free models
    (`*-free`: space-bunny-free, longcat-2.5-preview-free) never count
    against it, so an open breaker must not take them off the chain - that
    would turn one paid refusal into hours with no OpenCode Go review."""
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", lc.time.time() + 3600)
    assert not availability._opencode_go_available()

    models = [t.model for t in lc._cloud_chain_tiers()]
    assert models[:2] == ["space-bunny-free", "longcat-2.5-preview-free"]

    ok = _usage_response('{"findings": []}', 500, 20)
    with patch.object(httpx, "post", return_value=ok) as post:
        lc._call_backend(
            lc.replace(lc._opencode_go_chain_config(), key_loader=lambda: "k"),
            [{"role": "user", "content": "hi"}],
        )
    post.assert_called_once()

    # A paid model is still gated.
    paid = lc.replace(lc._opencode_go_chain_config(), model="deepseek-v4.1-flash", key_loader=lambda: "k")
    with pytest.raises(lc.OpencodeGoCircuitOpenError):
        lc._call_backend(paid, [{"role": "user", "content": "hi"}])


def test_the_free_openrouter_model_cannot_confirm_an_empty_answer(monkeypatch) -> None:
    """Seen live 2026-10-05 on an infrastructure-repo PR: Space Bunny answered empty,
    Longcat timed out, and the OpenRouter `:free` nemotron - which answers
    `{"findings": []}` in 7 tokens almost every time, the very model the
    degenerate rule was written for - cast the deciding vote. It must not
    count as agreement; the chain walks on to Poolside."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    real = _usage_response(
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
        '"severity": "medium", "message": "m"}]}', 15_000, 400,
    )
    with patch.object(
        httpx, "post",
        side_effect=[
            _degenerate_response(),
            httpx.ReadTimeout("longcat slow"),
            _degenerate_response(),
            real,
        ],
    ) as post:
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.backend_used == Backend.POOLSIDE
    assert len(out.findings) == 1
    assert post.call_count == 4


def test_second_model_gets_the_longer_fallback_timeout(monkeypatch) -> None:
    """Longcat answered in 7-16s in probes but hit the 25s chain timeout
    live under load; it gets the same 45s as Poolside."""
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    assert lc._opencode_go_second_chain_config().timeout_seconds == lc._POOLSIDE_CHAIN_TIMEOUT_SECONDS


# --- per-model bench and paid fallback tier --------------------------------

_JUNK_FINDING = (
    '{"findings": [{"path": "src/x.py", "line": 1, "rule": "r", '
    '"severity": "medium", "message": "m"}]}'
)


def _go_cfg(model: str = "space-bunny-free") -> lc.BackendConfig:
    return lc.replace(
        lc._opencode_go_chain_config(), model=model, key_loader=lambda: "k",
    )


def _call(cfg: lc.BackendConfig, resp: httpx.Response) -> None:
    with patch.object(httpx, "post", return_value=resp):
        lc._call_backend(cfg, [{"role": "user", "content": "hi"}])


def _err(status: int, message: str = "model not found") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message}})


def _free_models() -> list[str]:
    return [t.model for t in lc._cloud_chain_tiers()]


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_three_client_errors_bench_the_model(monkeypatch, caplog, status) -> None:
    emitted: list[tuple] = []
    import observability

    monkeypatch.setattr(
        observability, "emit_count",
        lambda name, value, tags=None: emitted.append((name, value, tags)),
    )
    # The provider breaker (grug#1225) stops calls after the first 401/402;
    # this test isolates the per-model bench underneath it.
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    cfg = _go_cfg()
    with caplog.at_level("WARNING"):
        for _ in range(2):
            _call(cfg, _err(status))
        assert "space-bunny-free" in _free_models()
        _call(cfg, _err(status))
    assert "space-bunny-free" not in _free_models()
    assert availability._model_is_benched("opencode-go", "space-bunny-free")
    rec = [r for r in caplog.records if r.getMessage() == "llm_model_benched"]
    assert len(rec) == 1
    assert (rec[0].backend, rec[0].model, rec[0].status) == (
        "opencode-go", "space-bunny-free", status,
    )
    assert emitted == [(
        "grug.elder.model_benched", 1,
        {"backend": "opencode-go", "model": "space-bunny-free", "status": str(status)},
    )]


def test_bench_lasts_an_hour_then_doubles_up_to_twelve(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(lc.time, "time", lambda: clock[0])
    cfg = _go_cfg()
    durations = []
    for _ in range(6):
        for _ in range(3):
            _call(cfg, _err(404))
        entry = availability._bench_state[("opencode-go", "space-bunny-free")]
        durations.append(entry.benched_until - clock[0])
        clock[0] = entry.benched_until + 1
    assert durations == [3600.0, 7200.0, 14400.0, 28800.0, 43200.0, 43200.0]


def test_failures_outside_the_window_do_not_accumulate(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(lc.time, "time", lambda: clock[0])
    cfg = _go_cfg()
    for _ in range(3):
        _call(cfg, _err(404))
        clock[0] += 400  # third lands 800s after the first
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")


_RESPONSE_FORMAT_MESSAGE = "Structured response_format is not enabled for model 'space-bunny-free'"


@pytest.mark.parametrize("status", [400, 422])
def test_a_response_format_rejection_benches_the_model_on_the_first_call(monkeypatch, status) -> None:
    # grug#1745: a model that rejects response_format will reject every review,
    # so one refusal is enough; counting three more costs a call per review.
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    clock = [1000.0]
    monkeypatch.setattr(lc.time, "time", lambda: clock[0])
    cfg = _go_cfg()
    assert "space-bunny-free" in _free_models()
    _call(cfg, _err(status, _RESPONSE_FORMAT_MESSAGE))
    assert availability._model_is_benched("opencode-go", "space-bunny-free")
    assert "space-bunny-free" not in _free_models(), "the chain moves on to the next tier"
    entry = availability._bench_state[("opencode-go", "space-bunny-free")]
    assert entry.benched_until - clock[0] == availability._BENCH_BASE_SECONDS


def test_the_chain_serves_from_the_next_tier_and_never_asks_the_refusing_model_again(
    monkeypatch,
) -> None:
    """grug#1745 criterion 2, through the real review chain: the first tier
    answers 400 naming response_format, the next tier serves the review, and
    across that review AND a second one inside the bench window the refusing
    model is called exactly once."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    refusing = lc._opencode_go_chain_config().model
    calls: list[str] = []
    served = httpx.Response(200, json=_openai_json_response(
        '{"findings": [{"path": "x.py", "line": 1, "rule": "next-tier-found-it",'
        ' "severity": "low", "message": "m"}]}'
    ))

    def post(url, **kwargs):
        model = kwargs["json"]["model"]
        calls.append(model)
        if model == refusing:
            return _err(400, f"Structured response_format is not enabled for model '{model}'")
        return served

    with patch.object(httpx, "post", side_effect=post):
        first = review_diff(assemble_evidence([_hunk()]), installation_id=1)
        second = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert first.kind == "reviewed" and second.kind == "reviewed"
    assert first.backend_used == Backend.OPENROUTER, "the next tier answered"
    assert second.backend_used == Backend.OPENROUTER
    assert calls.count(refusing) == 1, "asked once in total, not once per review"
    assert calls == [refusing, "z-ai/glm-5.2:free", "z-ai/glm-5.2:free"]
    assert availability._model_is_benched("opencode-go", refusing)


def test_a_response_format_bench_ends_when_it_expires(monkeypatch) -> None:
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    clock = [1000.0]
    monkeypatch.setattr(lc.time, "time", lambda: clock[0])
    _call(_go_cfg(), _err(400, _RESPONSE_FORMAT_MESSAGE))
    clock[0] += availability._BENCH_BASE_SECONDS + 1
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")
    assert "space-bunny-free" in _free_models()


def test_other_client_errors_still_wait_for_three_failures(monkeypatch) -> None:
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    _call(_go_cfg(), _err(400, "invalid temperature"))
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")


def test_a_success_unbenches_immediately(monkeypatch) -> None:
    cfg = _go_cfg()
    for _ in range(3):
        _call(cfg, _err(404))
    assert availability._model_is_benched("opencode-go", "space-bunny-free")
    # A direct call (judge, a probe) that succeeds clears the bench.
    _call(cfg, _usage_response('{"findings": []}', 500, 20))
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")
    assert "space-bunny-free" in _free_models()


def test_failures_before_a_success_do_not_carry_over() -> None:
    cfg = _go_cfg()
    for _ in range(2):
        _call(cfg, _err(404))
    _call(cfg, _usage_response('{"findings": []}', 500, 20))
    for _ in range(2):
        _call(cfg, _err(404))
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")


@pytest.mark.parametrize("resp", [
    httpx.Response(500, json={"error": {"message": "boom"}}),
    httpx.Response(502, text="bad gateway"),
    httpx.Response(503, text="unavailable"),
    httpx.Response(429, json={"error": {"message": "slow down"}}),
    httpx.Response(
        429, json={"error": {"type": "GoUsageLimitError", "message": "usage limit"}},
    ),
    httpx.Response(402, json={"error": {"message": "Insufficient credits"}}),
    httpx.Response(403, json={"error": {"message": "Key limit exceeded (total limit)"}}),
    httpx.Response(413, text="payload too large"),
    httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}}),
    httpx.Response(400, json={"error": {"message": "prompt is too long"}}),
    httpx.Response(408, text="request timeout"),
])
def test_outages_limits_and_request_errors_never_bench(monkeypatch, resp) -> None:
    # Spent-limit refusals trip the provider breaker (grug#1225), which would
    # refuse the repeat calls this test needs; the bench is what it checks.
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    # A 429 also cools the model in the free-call gate, which would refuse the
    # repeats; the gate has its own tests.
    monkeypatch.setattr(availability, "_opencode_go_free_slot", lambda _c: contextlib.nullcontext())
    cfg = lc.replace(_go_cfg(), retry_attempts=1)
    for _ in range(5):
        _call(cfg, resp)
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")


def test_transport_errors_never_bench() -> None:
    cfg = _go_cfg()
    for _ in range(5):
        with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
            with pytest.raises(httpx.RequestError):
                lc._call_backend(cfg, [{"role": "user", "content": "hi"}])
    assert not availability._model_is_benched("opencode-go", "space-bunny-free")


def test_the_bench_is_per_model(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    for _ in range(3):
        _call(_go_cfg("longcat-2.5-preview-free"), _err(404))
    models = _free_models()
    assert "longcat-2.5-preview-free" not in models
    assert "space-bunny-free" in models


def _cloud_chain_worst_case_s() -> float:
    """Seconds one walk of the cloud chain can take: every tier's timeout."""
    return sum(tier.timeout_seconds for tier in lc._cloud_chain_tiers())


def test_benched_tiers_are_skipped_in_the_walk_and_the_worst_case(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    before = _cloud_chain_worst_case_s()
    for _ in range(3):
        _call(_go_cfg(), _err(404))
    assert _cloud_chain_worst_case_s() == before - lc._opencode_go_chain_config().timeout_seconds
    real = _usage_response(_JUNK_FINDING, 15_000, 400)
    with patch.object(httpx, "post", return_value=real) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.backend_used == Backend.POOLSIDE
    assert post.call_count == 1


def test_fallback_tier_is_absent_when_unset() -> None:
    assert lc._opencode_go_fallback_chain_config() is None
    assert "deepseek-v4.1-flash" not in _free_models()


def test_fallback_tier_sits_after_the_free_go_tiers_before_openrouter(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "longcat-2.5-preview-free")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    tiers = lc._cloud_chain_tiers()
    assert [t.model for t in tiers][:4] == [
        "space-bunny-free", "longcat-2.5-preview-free", "deepseek-v4.1-flash",
        "z-ai/glm-5.2:free",
    ]
    assert tiers[-1].backend is Backend.POOLSIDE
    fb = tiers[2]
    assert fb.backend is Backend.OPENCODE_GO
    assert fb.wire == "chat"
    assert fb.url == lc._OPENCODE_GO_URL
    assert fb.extra_body == {
        "thinking": {"type": "disabled"}, "max_tokens": lc._CLOUD_CHAIN_MAX_TOKENS,
    }


def test_fallback_tier_follows_the_usage_limit_breaker(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    assert "deepseek-v4.1-flash" in _free_models()
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", lc.time.time() + 3600)
    models = _free_models()
    assert "deepseek-v4.1-flash" not in models
    assert "space-bunny-free" in models  # free primary still runs


def test_fallback_equal_to_an_existing_tier_is_not_duplicated(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "space-bunny-free")
    assert _free_models().count("space-bunny-free") == 1


def test_fallback_parse_failure_is_a_miss_not_the_answer(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    junk = httpx.Response(200, json=_openai_json_response("I will now review the diff."))
    real = _usage_response(_JUNK_FINDING, 15_000, 400)
    with patch.object(
        httpx, "post", side_effect=[httpx.ConnectError("go down"), junk, real],
    ) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.POOLSIDE
    assert post.call_args_list[1].kwargs["json"]["model"] == "deepseek-v4.1-flash"
    assert post.call_count == 3


def test_primary_parse_failure_is_still_the_answer_with_a_fallback(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    junk = httpx.Response(200, json=_openai_json_response("I will now review the diff."))
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(kwargs["json"]["model"])
        if len(calls) == 1:
            return junk
        raise httpx.ConnectError("down")

    with patch.object(httpx, "post", side_effect=fake_post):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "parse_failed"
    assert calls[:2] == ["space-bunny-free", "deepseek-v4.1-flash"]


def test_fallback_empty_answer_agrees_with_a_paid_empty_answer(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    _pin_deepseek_primary(monkeypatch)
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "mimo-v2.5")
    with patch.object(
        httpx, "post", side_effect=[_degenerate_response(), _degenerate_response()],
    ) as post:
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)
    assert out.kind == "reviewed" and out.findings == ()
    assert post.call_count == 2


def test_bench_metric_failure_never_escapes(monkeypatch) -> None:
    import observability

    def boom(*a, **k):
        raise RuntimeError("statsd down")

    monkeypatch.setattr(observability, "emit_count", boom)
    availability._announce_model_benched("opencode-go", "m", 404, 3600.0)  # must not raise


def test_primary_reasoning_model_gets_the_longer_chain_timeout(monkeypatch) -> None:
    """space-bunny-free at low effort took 17-25s on real 11-33k-token
    chunks (2026-10-05) against a 25s chain timeout: 14 ReadTimeouts that
    day, each a wasted tier walk. The primary gets the fallback-tier 45s."""
    assert lc._opencode_go_chain_config().timeout_seconds == lc._POOLSIDE_CHAIN_TIMEOUT_SECONDS


# --- slow bench: a model that keeps timing out -----------------------------

_GO = "opencode-go"
_MSG = [{"role": "user", "content": "hi"}]


def _timeout(cfg: lc.BackendConfig, n: int = 1, kind=httpx.ReadTimeout) -> None:
    """Drive n timeouts through the real attempt path (the failure has no
    response object)."""
    for _ in range(n):
        with patch.object(httpx, "post", side_effect=kind("slow")):
            out = lc._run_llm_attempt(
                backend=cfg.backend, config=cfg, messages=_MSG, variant="v1", pr_tags={},
            )
        assert out.error_kind == "transport"


def _slow_clock(monkeypatch, start: float = 1000.0) -> list[float]:
    clock = [start]
    monkeypatch.setattr(lc.time, "time", lambda: clock[0])
    return clock


def test_three_timeouts_slow_bench_the_model(monkeypatch, caplog) -> None:
    import observability

    emitted: list[tuple] = []
    monkeypatch.setattr(
        observability, "emit_count",
        lambda name, value, tags=None: emitted.append((name, value, tags)),
    )
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    cfg = _go_cfg()
    with caplog.at_level("WARNING"):
        _timeout(cfg, 3)
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")
    assert not availability._model_is_benched(_GO, "space-bunny-free")
    assert "space-bunny-free" not in _free_models()
    rec = [r for r in caplog.records if r.getMessage() == "llm_model_slow_benched"]
    assert len(rec) == 1
    assert (rec[0].backend, rec[0].model, rec[0].bench_seconds) == (_GO, "space-bunny-free", 600.0)
    assert emitted == [(
        "grug.elder.model_slow_benched", 1,
        {"backend": _GO, "model": "space-bunny-free"},
    )]


def test_two_timeouts_do_not_slow_bench(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    _timeout(_go_cfg(), 2)
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")
    assert "space-bunny-free" in _free_models()


def test_timeouts_outside_the_window_do_not_add_up(monkeypatch) -> None:
    clock = _slow_clock(monkeypatch)
    cfg = _go_cfg()
    _timeout(cfg, 2)
    clock[0] += availability._SLOW_BENCH_WINDOW_SECONDS + 1
    _timeout(cfg, 1)
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")


@pytest.mark.parametrize("kind", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.PoolTimeout])
def test_every_timeout_kind_counts(monkeypatch, kind) -> None:
    _timeout(_go_cfg(), 3, kind=kind)
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")


def test_non_timeout_transport_errors_do_not_count(monkeypatch) -> None:
    cfg = _go_cfg()
    for _ in range(3):
        with patch.object(httpx, "post", side_effect=httpx.ConnectError("down")):
            lc._run_llm_attempt(
                backend=cfg.backend, config=cfg, messages=_MSG, variant="v1", pr_tags={},
            )
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")


def test_slow_bench_expires(monkeypatch) -> None:
    clock = _slow_clock(monkeypatch)
    _timeout(_go_cfg(), 3)
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")
    clock[0] += availability._SLOW_BENCH_BASE_SECONDS + 1
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")


def test_slow_benched_tier_is_skipped_and_leaves_the_worst_case(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    before = _cloud_chain_worst_case_s()
    primary = next(t for t in lc._cloud_chain_tiers() if t.model == "space-bunny-free")
    _timeout(_go_cfg(), 3)
    assert _free_models()[0] == "deepseek-v4.1-flash"
    assert _cloud_chain_worst_case_s() == before - primary.timeout_seconds


def test_a_success_clears_the_slow_bench_and_the_backoff(monkeypatch) -> None:
    clock = _slow_clock(monkeypatch)
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    cfg = _go_cfg()
    _timeout(cfg, 3)
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")
    _call(cfg, httpx.Response(200, json=_openai_json_response('{"findings": []}')))
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")
    assert (_GO, "space-bunny-free") not in availability._slow_bench_state
    assert "space-bunny-free" in _free_models()
    # Backoff reset: the next trip is the base length again.
    clock[0] += 10
    _timeout(cfg, 3)
    assert availability._slow_bench_state[(_GO, "space-bunny-free")].benched_until == clock[0] + 600.0


def test_slow_bench_doubles_up_to_an_hour(monkeypatch) -> None:
    clock = _slow_clock(monkeypatch)
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    cfg = _go_cfg()
    lengths = []
    for _ in range(6):
        _timeout(cfg, 3)
        entry = availability._slow_bench_state[(_GO, "space-bunny-free")]
        lengths.append(entry.benched_until - clock[0])
        clock[0] += lengths[-1] + 1
    assert lengths == [600.0, 1200.0, 2400.0, 3600.0, 3600.0, 3600.0]


def test_a_timeout_never_feeds_the_client_error_bench(monkeypatch) -> None:
    _timeout(_go_cfg(), 6)
    assert (_GO, "space-bunny-free") not in availability._bench_state or not availability._model_is_benched(
        _GO, "space-bunny-free"
    )
    assert not availability._bench_state.get((_GO, "space-bunny-free"), availability._BenchEntry()).failures


def test_a_client_error_never_feeds_the_slow_bench(monkeypatch) -> None:
    cfg = _go_cfg()
    for _ in range(2):
        _call(cfg, _err(404))
    _timeout(cfg, 2)
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")
    assert not availability._model_is_benched(_GO, "space-bunny-free")
    for _ in range(3):
        _call(cfg, _err(404))
    assert not availability._model_is_slow_benched(_GO, "space-bunny-free")


def test_the_cave_is_never_slow_benched(monkeypatch) -> None:
    for arm in (Backend.CAVE, Backend.CAVE_REASONER):
        cave = lc._cave_review_config(arm)
        assert cave is not None and cave.backend not in availability._BENCH_CLOUD_BACKENDS
        _timeout(cave, 5)
        assert not availability._model_is_slow_benched(cave.backend.value, cave.model)
    assert availability._slow_bench_state == {}


def test_every_cloud_tier_slow_benched_still_leaves_one(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    tiers = lc._cloud_chain_tiers()
    assert len(tiers) >= 2
    for tier in tiers:
        _timeout(tier, 3)
        assert availability._model_is_slow_benched(tier.backend.value, tier.model)
    assert len(lc._cloud_chain_tiers()) == 1


def test_a_lone_tier_stays_even_when_slow_benched(monkeypatch) -> None:
    monkeypatch.setattr(lc, "_poolside_chain_config", lambda: None)
    assert _free_models() == ["space-bunny-free"]
    _timeout(_go_cfg(), 3)
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")
    assert _free_models() == ["space-bunny-free"]


def test_the_soonest_to_recover_tier_is_kept_when_all_are_slow_benched(monkeypatch) -> None:
    clock = _slow_clock(monkeypatch)
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setattr(lc, "_poolside_chain_config", lambda: None)
    _timeout(_go_cfg(), 3)
    clock[0] += 5
    _timeout(_go_cfg("deepseek-v4.1-flash"), 3)
    assert _free_models() == ["space-bunny-free"]


def test_slow_bench_metric_failure_never_escapes(monkeypatch) -> None:
    import observability

    def boom(*a, **k):
        raise RuntimeError("statsd down")

    monkeypatch.setattr(observability, "emit_count", boom)
    availability._announce_model_slow_benched(_GO, "m", 600.0)  # must not raise
    _timeout(_go_cfg(), 3)  # the tripping path must not raise either
    assert availability._model_is_slow_benched(_GO, "space-bunny-free")


def test_a_slow_primary_is_skipped_on_the_next_review(monkeypatch) -> None:
    """Longcat-like primary times out on three reviews, then the fourth goes
    straight to the DeepSeek-like tier with no wait on the slow one."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", "deepseek-v4.1-flash")
    real = _usage_response(_JUNK_FINDING, 15_000, 400)
    calls: list[str] = []

    def fake_post(*args, **kwargs):
        model = kwargs["json"]["model"]
        calls.append(model)
        if model == "space-bunny-free":
            raise httpx.ReadTimeout("slow")
        return real

    with patch.object(httpx, "post", side_effect=fake_post):
        for _ in range(3):
            assert review_diff(assemble_evidence([_hunk()]), installation_id=1).kind == "reviewed"
        assert calls == ["space-bunny-free", "deepseek-v4.1-flash"] * 3
        calls.clear()
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert out.kind == "reviewed"
    assert calls == ["deepseek-v4.1-flash"]


# --- grug#1097: a short empty answer is kept when nothing better answers ---


def _pin_deepseek_primary(monkeypatch) -> str:
    paid = "deepseek-v4.1-flash"
    monkeypatch.setattr(lc, "_OPENCODE_GO_MODEL", paid)
    monkeypatch.setitem(
        lc._BACKEND_CONFIGS, Backend.OPENCODE_GO,
        lc.replace(lc._BACKEND_CONFIGS[Backend.OPENCODE_GO], model=paid),
    )
    return paid


def test_deepseek_degenerate_with_every_later_tier_failing_is_low_confidence(
    monkeypatch,
) -> None:
    """grug#1097: DeepSeek answered `{"findings": []}` in a few tokens, then
    every later tier (the free tier, Poolside, the Cave) failed. The answer
    used to be discarded and the cohort failed, which spent the staged budget
    on retries. It is kept as a clean result with its own degraded reason."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CLOUD_FREE_TIER_MODEL", "z-ai/glm-5.2:free")
    _admit_free_tier(monkeypatch)
    paid = _pin_deepseek_primary(monkeypatch)
    models: list[str] = []

    def respond(_url, **kwargs) -> httpx.Response:
        model = kwargs["json"].get("model", "")
        models.append(model)
        if model == paid:
            return _degenerate_response()
        raise httpx.ConnectError("down")

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.backend_used == Backend.OPENCODE_GO
    assert out.error.startswith("low confidence:")
    # Kept, not retried: the chunk is a result, so the ladder stops.
    assert models.count(paid) == 1
    evaluation = evaluate_diff((), out)
    assert evaluation.degraded_reason == "low_confidence_review"
    assert evaluation.conclusion == "neutral"


def test_low_confidence_cohort_does_not_starve_the_next_cohort(monkeypatch) -> None:
    """grug#1097: one degenerate cohort walked the whole chain, failed, and
    was retried, so later cohorts went unreviewed. Now the degenerate cohort
    keeps its answer, the next cohort is reviewed, and nothing is failed."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "16000")
    paid = _pin_deepseek_primary(monkeypatch)
    hunks = [
        _hunk("src/x.py", "@@ -1 +1 @@\n+SRC_CHANGE\n" + "s" * 9002),
        _hunk("tests/test_x.py", "@@ -1 +1 @@\n+TEST_CHANGE\n" + "t" * 9000),
    ]
    src_primary_calls = 0

    def respond(_url, **kwargs) -> httpx.Response:
        nonlocal src_primary_calls
        body = kwargs["json"]
        prompt = body["messages"][1]["content"]
        if body.get("model") != paid:
            raise httpx.ConnectError("down")
        if "SRC_CHANGE" in prompt:
            src_primary_calls += 1
            return _degenerate_response()
        return _usage_response(
            '{"findings": [{"path": "tests/test_x.py", "line": 1, "rule": "r", '
            '"severity": "medium", "message": "m"}]}', 15_000, 400,
        )

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=1)

    assert out.kind == "reviewed"
    assert [f.path for f in out.findings] == ["tests/test_x.py"]
    assert out.coverage is not None
    assert out.coverage.failed_cohorts == ()
    assert out.error.startswith("low confidence:")
    assert "cohorts [1]" in out.error
    assert src_primary_calls == 1
    evaluation = evaluate_diff((), out)
    assert evaluation.degraded_reason == "low_confidence_review"


def _cohort_reply(model, *, findings=(), finish_reason="stop"):
    reply = _openai_json_response(json.dumps({"findings": findings}))
    reply["choices"][0]["finish_reason"] = finish_reason
    reply["usage"] = {"prompt_tokens": 22_000, "completion_tokens": 64 if findings else 9}
    reply["model"] = model
    return httpx.Response(200, json=reply)


def _script_cohort_replies(model, child_result, calls):
    empty = _cohort_reply(model)
    replies = {
        ("FIRST_CHANGE", "SECOND_CHANGE"): empty,
        ("FIRST_CHANGE",): empty,
        ("SECOND_CHANGE",): _cohort_reply(
            "unlisted-coder" if child_result == "untrusted" else model,
            finish_reason="length" if child_result == "truncated" else "stop",
        ),
        ("OTHER_CHANGE",): _cohort_reply(model, findings=[{
            "path": "tests/test_other.py", "line": 1, "rule": "logic-error", "severity": "medium",
            "message": "Other finding",
        }]),
    }

    def review_reply(url, **kwargs):
        assert url == "http://cave.test/v1/chat/completions"
        request = kwargs["json"]
        assert request["model"] == model
        prompt = request["messages"][1]["content"]
        scope = tuple(
            marker for marker in ("FIRST_CHANGE", "SECOND_CHANGE", "OTHER_CHANGE") if marker in prompt
        )
        calls.append(scope)
        return replies[scope]

    return review_reply


def _run_low_confidence_multifile_review(monkeypatch, staged, child_result):
    model = "fixture-coder"
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", model)
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", model)
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "16000")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS", "cave-reasoner,free-pool,opencode-go,openrouter,poolside,subscription",
    )
    second_size = 8400 if child_result == "large" else 4200
    hunks = [
        _hunk("src/first.py", "@@ -1 +1 @@\n+FIRST_CHANGE\n" + "a" * 4200),
        _hunk("src/second.py", "@@ -1 +1 @@\n+SECOND_CHANGE\n" + "b" * second_size),
    ]
    if staged:
        hunks.append(_hunk("tests/test_other.py", "@@ -1 +1 @@\n+OTHER_CHANGE\n" + "c" * 9000))
    calls = []

    review_reply = _script_cohort_replies(model, child_result, calls)
    with patch.object(httpx, "post", side_effect=review_reply):
        out = review_diff(assemble_evidence(hunks), installation_id=1)

    # cohort_risk_key runs the larger 9026-char OTHER_CHANGE cohort before
    # the 8456-char FIRST_CHANGE+SECOND_CHANGE cohort; both run before file splits.
    expected_calls = [("OTHER_CHANGE",), ("FIRST_CHANGE", "SECOND_CHANGE")] if staged else [
        ("FIRST_CHANGE", "SECOND_CHANGE"),
    ]
    if child_result != "large":
        expected_calls.extend((("FIRST_CHANGE",), ("SECOND_CHANGE",)))
    assert calls == expected_calls
    assert out.kind == "reviewed"
    assert [finding.path for finding in out.findings] == (["tests/test_other.py"] if staged else [])
    return out, {hunk.path for hunk in hunks}


@pytest.mark.parametrize("staged", [False, True])
def test_low_confidence_multifile_review_checks_each_file_after_original_cohorts(
    monkeypatch, staged,
) -> None:
    out, paths = _run_low_confidence_multifile_review(monkeypatch, staged, "complete")

    assert out.error == ""
    assert out.coverage is not None and out.coverage.complete
    assert set(out.coverage.reviewed_paths) == paths


@pytest.mark.parametrize(
    ("staged", "child_result", "reason"),
    [
        (True, "untrusted", "low_confidence_review"),
        (True, "truncated", "partial_review"),
        (False, "large", "low_confidence_review"),
    ],
)
def test_low_confidence_multifile_review_stays_degraded_when_recheck_cannot_cover_files(
    monkeypatch, staged, child_result, reason,
) -> None:
    out, _ = _run_low_confidence_multifile_review(monkeypatch, staged, child_result)

    if reason == "low_confidence_review":
        assert out.error.startswith("low confidence:")
    assert evaluate_diff((), out).degraded_reason == reason


# --- grug#2164: a large one-file chunk's short empty is rechecked in windows ---


_BIG_FILE_ROWS = 400


def _big_new_file_hunk() -> Hunk:
    """One new file of about 20k diff chars in a single hunk, like the
    markdown and script files that left a private PR low confidence on
    every pass."""
    rows = [f"+row {n:04d} " + "x" * 40 for n in range(1, _BIG_FILE_ROWS + 1)]
    return _hunk("src/big.py", f"@@ -0,0 +1,{_BIG_FILE_ROWS} @@\n" + "\n".join(rows))


def _run_windowed_recheck(monkeypatch, window_model):
    model = "fixture-coder"
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", model)
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", model)
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "32000")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS", "cave-reasoner,free-pool,opencode-go,openrouter,poolside,subscription",
    )
    hunk = _big_new_file_hunk()
    assert len(hunk.body) > 2 * lc._DEGENERATE_MIN_DIFF_CHARS
    window_sizes: list[int] = []

    def review_reply(url, **kwargs):
        prompt = kwargs["json"]["messages"][1]["content"]
        whole = "row 0001" in prompt and f"row {_BIG_FILE_ROWS:04d}" in prompt
        if whole:
            return _cohort_reply(model)
        window_sizes.append(len(prompt))
        findings = []
        if "+row 0300 " in prompt:
            findings = [{
                "path": "src/big.py", "line": 300, "rule": "logic-error",
                "severity": "medium", "message": "Row 300 is wrong",
            }]
        return _cohort_reply(window_model or model, findings=findings)

    with patch.object(httpx, "post", side_effect=review_reply):
        out = review_diff(assemble_evidence([hunk]), installation_id=1)
    return out, window_sizes


def test_low_confidence_one_file_chunk_is_rechecked_in_windows_under_the_short_empty_floor(
    monkeypatch,
) -> None:
    out, window_sizes = _run_windowed_recheck(monkeypatch, window_model=None)

    assert len(window_sizes) >= 3
    assert out.kind == "reviewed"
    assert out.error == ""
    assert [(f.path, f.line) for f in out.findings] == [("src/big.py", 300)]
    assert out.coverage is not None and out.coverage.complete
    assert evaluate_diff((), out).degraded_reason is None


def test_windowed_recheck_keeps_the_low_confidence_chunk_when_a_window_is_untrusted(
    monkeypatch,
) -> None:
    out, window_sizes = _run_windowed_recheck(monkeypatch, window_model="unlisted-coder")

    # #2292: an untrusted first answer makes every later window redundant.
    assert len(window_sizes) == 1
    assert out.kind == "reviewed"
    assert out.error.startswith("low confidence:")
    assert out.findings == ()
    assert evaluate_diff((), out).degraded_reason == "low_confidence_review"


@pytest.mark.parametrize("recovers", [False, True])
def test_window_retry_only_stops_siblings_after_a_final_failure(monkeypatch, recovers) -> None:
    """#2292: a window gets its retry. Other parents keep their own coverage."""
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "32000")
    first = _big_new_file_hunk()
    second = replace(first, path="src/other.py")
    windows = {first.path: [], second.path: []}
    finding = Finding(second.path, 300, "logic-error", "medium", "Row 300 is wrong")

    reviewed = LlmReviewResponse(kind="reviewed", backend_used=Backend.CAVE, model_name="fixture-coder")

    def dispatch(evidence, *args, **kwargs):
        hunk, = evidence.hunks
        if hunk.body == first.body:
            return replace(reviewed, error="low confidence: short empty")
        calls = windows[hunk.path]
        calls.append(hunk.body)
        if hunk.path == first.path and (len(calls) == 1 or not recovers):
            return LlmReviewResponse(kind="parse_failed", error="unreadable")
        found = hunk.path == second.path and "+row 0300 " in hunk.body
        return replace(reviewed, findings=(finding,) if found else ())

    monkeypatch.setattr(lc, "_review_diff_dispatch", dispatch)
    out = review_diff(assemble_evidence([first, second]), installation_id=1)

    attempts = windows[first.path]
    assert attempts[0] == attempts[1]
    assert len(windows[second.path]) >= 3
    assert any("+row 0400 " in body for body in windows[second.path])
    assert [(f.path, f.line) for f in out.findings] == [(second.path, 300)]
    if recovers:
        assert any("+row 0400 " in body for body in attempts)
        assert out.error == ""
        assert out.coverage is not None and out.coverage.complete
    else:
        assert len(attempts) == 2
        assert evaluate_diff((), out).degraded_reason == "low_confidence_review"


def test_recheck_windows_stay_under_the_short_empty_floor_and_cover_every_line() -> None:
    hunk = _big_new_file_hunk()
    cohort = ReviewCohort(
        label="all changes", hunk_indexes=(0,), paths=("src/big.py",),
        diff_chars=len(hunk.body), oversized=False, layers=(),
    )

    windows, pieces = lc._empty_recheck_windows(cohort, [hunk], lc._MAX_EMPTY_RECHECK_WINDOWS)

    assert all(window.diff_chars < lc._DEGENERATE_MIN_DIFF_CHARS for window in windows)
    added = [
        line for piece in pieces for line in piece.body.splitlines()[1:]
        if line.startswith("+")
    ]
    assert added == hunk.body.splitlines()[1:]
    assert lc._empty_recheck_windows(cohort, [hunk], 1) is None


def test_deepseek_degenerate_then_a_garbled_cave_reaches_the_subscription_lane(
    monkeypatch,
) -> None:
    """The fleet outage of 2026-11-01: DeepSeek answered short and empty, the
    Cave spilled to a free model that spent its output on reasoning, and the
    parse failure stopped the walk short of the lane. The review ended low
    confidence, so a blocking repo's check failed with the lane idle."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    paid = _pin_deepseek_primary(monkeypatch)
    lanes: list[str] = []

    def respond(url, **kwargs) -> httpx.Response:
        if kwargs["json"].get("model", "") == paid:
            return _degenerate_response()
        if "/subscription/" in url:
            lanes.append(url)
            return _usage_response('{"findings": []}', 15_000, 400)
        return httpx.Response(200, json=_openai_json_response("not json"))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert len(lanes) == 1
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.SUBSCRIPTION
    assert evaluate_diff((), out).degraded_reason is None


def test_deep_append_keeps_a_degenerate_answer_when_the_reasoner_fails(
    monkeypatch,
) -> None:
    """grug#1097, deep-append path: the Cave reasoner is the last tier there."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    paid = _pin_deepseek_primary(monkeypatch)

    def respond(_url, **kwargs) -> httpx.Response:
        if kwargs["json"].get("model") == paid:
            return _degenerate_response()
        raise httpx.ConnectError("down")

    with patch.object(httpx, "post", side_effect=respond):
        out = lc.review_reasoner_diff(assemble_evidence([_large_hunk()]), installation_id=1)

    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.backend_used == Backend.OPENCODE_GO
    assert out.error.startswith("low confidence:")


# --- grug#1642: the degenerate rule keys on the reviewed diff, not the prompt ---


def _only_the_lane_answers(monkeypatch, input_tokens: int):
    """Every backend but the subscription lane is down; the lane answers
    `{"findings": []}` in 7 output tokens on `input_tokens` of prompt."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    lanes: list[str] = []

    def respond(url, **kwargs) -> httpx.Response:
        if "/subscription/" in url:
            lanes.append(url)
            return _usage_response('{"findings": []}', input_tokens, 7)
        raise httpx.ConnectError("down")

    return lanes, respond


def test_short_empty_answer_on_a_small_diff_is_a_trusted_clean_review(monkeypatch) -> None:
    """grug#1642: a docs-only PR got four low-confidence passes in a row. The
    lane answered `{"findings": []}` on about 23,000 input tokens, nearly all
    of it fixed review context, so the rule read it as a skim. On a diff this
    small an empty answer is the right one."""
    lanes, respond = _only_the_lane_answers(monkeypatch, 23_000)
    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert len(lanes) == 1
    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.backend_used == Backend.SUBSCRIPTION
    assert not (out.error or "").startswith("low confidence:")
    assert evaluate_diff((), out).degraded_reason is None


def test_short_empty_answer_on_a_large_diff_is_still_low_confidence(monkeypatch) -> None:
    """grug#1642 regression: the same answer on a 20,000-character diff is
    still untrusted, and with no later model answering it is low confidence.
    The window recheck (grug#2164) is off here, so this pins the rule itself."""
    monkeypatch.setattr(lc, "_MAX_EMPTY_RECHECK_WINDOWS", 0)
    lanes, respond = _only_the_lane_answers(monkeypatch, 23_000)
    large = _hunk(body="@@ -1 +1 @@\n+" + "x = 1\n" * 3_334)
    assert len(large.body) >= 20_000
    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([large]), installation_id=1)

    assert lanes
    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.error.startswith("low confidence:")
    assert evaluate_diff((), out).degraded_reason == "low_confidence_review"


def test_cloud_short_empty_on_a_large_diff_is_rechecked_in_windows(monkeypatch) -> None:
    """grug#2164: the same large diff with the window recheck on. The whole
    diff's short empty is still untrusted, so it is asked again in windows
    under the floor, and their short empties are the review."""
    lanes, respond = _only_the_lane_answers(monkeypatch, 23_000)
    large = _hunk(body="@@ -1 +1 @@\n+" + "x = 1\n" * 3_334)
    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence([large]), installation_id=1)

    assert len(lanes) > 2
    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.error == ""
    assert evaluate_diff((), out).degraded_reason is None


def test_small_diff_empty_answer_ends_the_cloud_chain_at_its_first_tier(monkeypatch) -> None:
    """grug#1642, the cloud chain's arm: the first tier's short empty answer
    on a small diff is the review, so no second model is asked."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    _pin_deepseek_primary(monkeypatch)
    with patch.object(httpx, "post", side_effect=[_usage_response('{"findings": []}', 23_000, 7)]) as post:
        out = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert post.call_count == 1
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENCODE_GO
    assert not (out.error or "").startswith("low confidence:")


# --- grug#2041: a mechanical diff's short empty answer is a verdict ---

_CONTEXT_LINES = (
    "  annotations: { team: review, tier: production, region: us-east-1 }\n"
    "  owner: platform-review\n"
)


def _version_bump_hunks(count: int = 40) -> list[Hunk]:
    """`count` hunks in one file that each move one version string and
    nothing else. One file keeps the diff in one review cohort, so the
    #1642 size rule sees the whole diff, as it did in the incident."""
    return [
        _hunk(
            path="deploy/values.yaml",
            body=(
                f"@@ -{i * 10 + 1},6 +{i * 10 + 1},6 @@\n"
                f" service-{i:02d}:\n"
                f"   name: service-{i:02d}\n"
                f"{_CONTEXT_LINES}"
                f"-    image: registry.example.com/app:v1.2.3\n"
                f"+    image: registry.example.com/app:v1.2.4\n"
                f"   replicas: 2\n"
            ),
        )
        for i in range(count)
    ]


def _logic_hunks(count: int = 40) -> list[Hunk]:
    """The same file, shape and size, but every hunk carries a different
    multi-token edit."""
    return [
        _hunk(
            path="src/handlers.py",
            body=(
                f"@@ -{i * 10 + 1},6 +{i * 10 + 1},6 @@\n"
                f" def handler_{i}(value):\n"
                f"     total = value * {i}\n"
                f"{_CONTEXT_LINES}"
                f"-    return total\n"
                f"+    return compute_{i}(total, limit={i})\n"
                f" \n"
            ),
        )
        for i in range(count)
    ]


def _repeated(old: str, new: str, count: int = 12) -> list[str]:
    """One edit repeated in `count` hunks."""
    return [f"@@ -{i},1 +{i},1 @@\n-{old}\n+{new}" for i in range(count)]


def _changed_chars(hunks: list[Hunk]) -> int:
    return sum(len(hunk.body) for hunk in hunks)


def test_mechanical_diff_classifier() -> None:
    mechanical = review_ladder.is_mechanical_diff
    assert mechanical([h.body for h in _version_bump_hunks(5)])
    assert mechanical(_repeated("version = '1.2.3'", "version = '1.3.0'"))
    assert mechanical(_repeated("image: app@sha256:3f2a9c1e", "image: app@sha256:7b4d0e88"))
    assert mechanical(_repeated("ref: v2.1", "ref: v2.2-rc.1"))
    assert not mechanical([h.body for h in _logic_hunks(5)])
    # Pure additions are not a substitution, however repetitive.
    assert not mechanical([_large_hunk().body])
    # One substitution is below the floor.
    assert not mechanical(["@@ -1 +1 @@\n-app:v1.2.3\n+app:v1.2.4"])
    assert not mechanical([])


def test_repeated_logic_edit_is_never_mechanical() -> None:
    """The classifier's strict side: an edit repeated in many hunks still
    carries logic unless all it moves is a version string."""
    mechanical = review_ladder.is_mechanical_diff
    for old, new in [
        ("    check_auth(user)", "    pass"),
        ("    return True", "    return False"),
        ("    if count > limit:", "    if count >= limit:"),
        ("    retries = 5", "    retries = 6"),
        ("    timeout = 1.5", "    timeout = 2.5"),
        ("    window_us = 3000000", "    window_us = 6000000"),
        ("    api: v1", "    api: v2"),
        ("    mode: defaced", "    mode: effaced"),
        ("    image: app:v1.2.3", "    image: evil:v1.2.4"),
        ("    image: app:v1.2.3  # pinned", "    image: app:v1.2.4  # unpinned"),
    ]:
        assert not mechanical(_repeated(old, new)), (old, new)
    # A version bump beside a removed line is not a pure bump.
    assert not mechanical(
        _repeated("app:v1.2.3", "app:v1.2.4")
        + ["@@ -90,2 +90,1 @@\n-app:v1.2.3\n-    check_auth(user)\n+app:v1.2.4"]
    )
    # Many unrelated bumps are not one mechanical change.
    assert not mechanical(
        [f"@@ -{i},1 +{i},1 @@\n-lib{i}==1.0.{i}\n+lib{i}==1.1.{i}" for i in range(12)]
    )


def test_mechanical_diff_short_empty_answer_is_a_trusted_verdict(monkeypatch) -> None:
    """grug#2041: a mechanical version bump got three low-confidence passes in
    a row, so its PR could never be approved. An empty answer on it is the
    review."""
    hunks = _version_bump_hunks()
    assert _changed_chars(hunks) >= review_ladder._DEGENERATE_MIN_DIFF_CHARS
    lanes, respond = _only_the_lane_answers(monkeypatch, 23_000)
    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=1)

    assert lanes
    assert out.kind == "reviewed"
    assert out.findings == ()
    assert not (out.error or "").startswith("low confidence:")
    assert evaluate_diff((), out).degraded_reason is None


def test_logic_diff_of_the_same_size_is_still_low_confidence(monkeypatch) -> None:
    """The classifier's conservative side: a diff of the same size whose
    hunks carry real logic keeps the strict rule. The window recheck
    (grug#2164) is off here, so this pins the rule itself."""
    monkeypatch.setattr(lc, "_MAX_EMPTY_RECHECK_WINDOWS", 0)
    hunks = _logic_hunks()
    assert _changed_chars(hunks) >= review_ladder._DEGENERATE_MIN_DIFF_CHARS
    lanes, respond = _only_the_lane_answers(monkeypatch, 23_000)
    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=1)

    assert lanes
    assert out.kind == "reviewed"
    assert out.findings == ()
    assert out.error.startswith("low confidence:")
    assert evaluate_diff((), out).degraded_reason == "low_confidence_review"


def test_coerce_finding_validates_category_and_degrades_to_general() -> None:
    base = {"path": "a.py", "line": 1, "rule": "r", "severity": "low", "message": "m"}
    for given, want in [
        ("security", "security"), ("data-integrity", "data-integrity"),
        (None, "general"), ("bogus", "general"), (["x"], "general"), ({}, "general"),
    ]:
        raw = dict(base) if given is None else {**base, "category": given}
        finding, reason = lc._coerce_finding(raw)
        assert finding is not None and reason == ""
        assert finding.category == want


def test_cave_schema_and_prompt_declare_category() -> None:
    from code_review_prompt import _OUTPUT_CONTRACT
    from review_types import CATEGORIES, DEFAULT_CATEGORY
    props = lc._CAVE_FINDINGS_RESPONSE_FORMAT["json_schema"]["schema"][
        "properties"]["findings"]["items"]["properties"]
    # Criterion 1 fixes the settable taxonomy at five; "general" is the
    # parse-time default for an unset/invalid value (criterion 4), not a
    # choice offered to the reviewer.
    assert set(props["category"]["enum"]) == CATEGORIES - {DEFAULT_CATEGORY}
    assert '"category"' in _OUTPUT_CONTRACT


def test_answer_pr_question_prompt_demands_grug_not_know(monkeypatch) -> None:
    """#822 criterion: conversational answers follow the no-fabrication
    rule - when the diff/thread does not hold the answer, the model must
    say "Grug not know" (and may offer a suggestion block for a fix)."""
    _capture_llmobs(monkeypatch)
    monkeypatch.setattr(lc, "_llmobs_llm", lambda **kw: _NullSpan())
    seen: dict = {}

    def _post(_url, **kw):
        seen.update(kw)
        payload = json.dumps({"answer": "Grug not know."})
        return httpx.Response(200, json=_openai_json_response(payload))

    with patch.object(httpx, "post", side_effect=_post):
        out = lc.answer_pr_question(
            "why is the sky blue?", "diff --git a/x.py", installation_id=3,
        )
    assert out == "Grug not know."
    messages = seen["json"]["messages"]
    system = messages[0]["content"]
    assert "Grug not know" in system
    assert "suggestion" in system  # a fix may be offered as a suggestion block


class _NullSpan:
    def __enter__(self): return self
    def __exit__(self, *a): return False


# --- grug#1811: the subscription tier rides out a gateway flap ---------------


def _flap_setup(monkeypatch):
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", "http://lane.test/v1/chat/completions")
    monkeypatch.setattr(availability, "_note_provider_response", lambda *_: None)
    sleeps: list[float] = []
    monkeypatch.setattr(lc, "_FLAP_SLEEP", sleeps.append)
    return sleeps, lc._subscription_fallback_config()


def _flap_run(cfg, outcomes, cancel_event=None):
    """Feed `outcomes` (a response or an exception) to successive POSTs."""
    seq = list(outcomes)

    def post(url, **kwargs):
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch.object(httpx, "post", side_effect=post) as m:
        try:
            return lc._call_backend(cfg, [{"role": "user", "content": "hi"}]), m.call_count
        except httpx.RequestError as e:
            return e, m.call_count


def _status(code: int) -> httpx.Response:
    return httpx.Response(code, json={"error": {"message": "x"}})


def test_flap_502_then_200_is_served_by_the_subscription_tier_with_one_retry(monkeypatch, caplog) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    ok = _usage_response('{"findings": []}', 500, 20)
    with caplog.at_level("WARNING"):
        out, calls = _flap_run(cfg, [_status(502), ok])
    assert out is ok and calls == 2
    assert len(sleeps) == 1 and 4.5 <= sleeps[0] <= 5.5
    rec = [r for r in caplog.records if r.getMessage() == "llm_subscription_flap_retry"]
    assert [(r.attempt, r.outcome) for r in rec] == [(1, "recovered")]


def test_flap_502_504_200_is_served_on_the_third_attempt(monkeypatch, caplog) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    ok = _usage_response('{"findings": []}', 500, 20)
    with caplog.at_level("WARNING"):
        out, calls = _flap_run(cfg, [_status(502), _status(504), ok])
    assert out is ok and calls == 3
    assert 4.5 <= sleeps[0] <= 5.5 and 7.2 <= sleeps[1] <= 8.8
    assert sum(sleeps) > 10 * 0.9
    rec = [r for r in caplog.records if r.getMessage() == "llm_subscription_flap_retry"]
    assert [(r.attempt, r.outcome) for r in rec] == [(1, "http_504"), (2, "recovered")]


def test_flap_three_failures_fall_through_as_before(monkeypatch) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    out, calls = _flap_run(cfg, [_status(502), _status(503), _status(504)])
    assert isinstance(out, httpx.Response) and out.status_code == 504
    assert calls == 3 and len(sleeps) == 2


def test_flap_connect_error_and_fast_read_failure_are_retried(monkeypatch) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    ok = _usage_response('{"findings": []}', 500, 20)
    out, calls = _flap_run(cfg, [httpx.ConnectError("refused"), httpx.RemoteProtocolError("closed"), ok])
    assert out is ok and calls == 3


@pytest.mark.parametrize("code", [400, 401, 429])
def test_flap_client_errors_and_429_are_not_retried(monkeypatch, code) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    out, calls = _flap_run(cfg, [_status(code), _usage_response("{}", 1, 1)])
    assert out.status_code == code and calls == 1 and sleeps == []


def test_flap_slow_read_timeout_is_not_retried(monkeypatch) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    out, calls = _flap_run(cfg, [httpx.ReadTimeout("slow"), _usage_response("{}", 1, 1)])
    assert isinstance(out, httpx.ReadTimeout) and calls == 1 and sleeps == []


def test_flap_a_read_failure_after_a_long_call_is_not_retried(monkeypatch) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    ticks = iter([0.0, 90.0, 90.0, 90.0])
    monkeypatch.setattr(lc.time, "monotonic", lambda: next(ticks, 90.0))
    out, calls = _flap_run(cfg, [httpx.ReadError("reset"), _usage_response("{}", 1, 1)])
    assert isinstance(out, httpx.ReadError) and calls == 1 and sleeps == []


def test_flap_a_nearly_spent_budget_skips_the_retry(monkeypatch, caplog) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    token = lc._REVIEW_DEADLINE.set(lc.time.monotonic() + 12.0)  # < 5s wait + 10s call floor
    try:
        with caplog.at_level("WARNING"):
            out, calls = _flap_run(cfg, [_status(502), _usage_response("{}", 1, 1)])
    finally:
        lc._REVIEW_DEADLINE.reset(token)
    assert out.status_code == 502 and calls == 1 and sleeps == []
    rec = [r for r in caplog.records if r.getMessage() == "llm_subscription_flap_retry"]
    assert [r.outcome for r in rec] == ["skipped_budget"]


def test_flap_other_backends_are_not_retried(monkeypatch) -> None:
    sleeps, _ = _flap_setup(monkeypatch)
    cfg = _go_cfg()
    out, calls = _flap_run(cfg, [_status(502), _usage_response("{}", 1, 1)])
    assert out.status_code == 502 and calls == 1 and sleeps == []


def test_flap_a_flap_does_not_bench_the_subscription_tier(monkeypatch) -> None:
    sleeps, cfg = _flap_setup(monkeypatch)
    monkeypatch.undo()  # keep the real bench code: only the env and sleep matter here
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", "http://lane.test/v1/chat/completions")
    monkeypatch.setattr(lc, "_FLAP_SLEEP", lambda _s: None)
    cfg = lc._subscription_fallback_config()
    _flap_run(cfg, [_status(502), _status(504), _status(502)])
    assert not availability._model_is_benched("subscription", cfg.model)
    assert availability.subscription_status(cfg) != "unavailable"


def test_fallback_tiers_forward_cancel_event_and_abort(monkeypatch) -> None:
    """Fallback tiers must forward cancel_event into _run_llm_attempt and stop
    iterating once cancellation fires, and primary callers must pass it down."""
    import threading

    hunks = [Hunk(path="a.py", body="@@ -1 +1 @@\n+x = 1\n")]
    evidence = assemble_evidence(hunks)
    walk = review_ladder.ReviewWalk(diff_chars=20, mechanical_diff=False)
    messages = [{"role": "user", "content": "diff"}]

    # 1. _run_free_provider_fallback forwards cancel_event and aborts before 2nd config.
    free_cancel = threading.Event()
    free_seen: list[threading.Event | None] = []
    cfg1 = replace(lc._BACKEND_CONFIGS[Backend.POOLSIDE], model="free-a")
    cfg2 = replace(lc._BACKEND_CONFIGS[Backend.OPENROUTER], model="free-b")
    monkeypatch.setattr(lc, "_free_provider_fallback_configs", lambda: (cfg1, cfg2))

    def fake_free_attempt(**kwargs):
        free_seen.append(kwargs["cancel_event"])
        free_cancel.set()
        return lc.AttemptOutcome(
            backend=kwargs["backend"], model=None, findings=(), content="",
            error_kind="transport", error_text="cancelled", status_code=None,
            finish_reason="", usage_metrics={}, span_context=None, raw_response=None,
        )

    monkeypatch.setattr(lc, "_run_llm_attempt", fake_free_attempt)
    resp, _, _, _ = lc._run_free_provider_fallback(
        messages, "v2", {}, hunks, None, 1, walk=walk, cancel_event=free_cancel,
    )
    assert resp is None
    assert free_seen == [free_cancel]

    # 2. _ask_subscription_lanes forwards cancel_event and skips standby lane once set.
    lane_cancel = threading.Event()
    lane_seen: list[tuple[str, threading.Event | None]] = []
    sub_cfg = replace(
        lc._BACKEND_CONFIGS[Backend.POOLSIDE],
        backend=Backend.SUBSCRIPTION,
        url="http://lane-1.test/v1/chat/completions",
    )
    monkeypatch.setattr(
        lc, "_subscription_lanes",
        lambda: (
            ("lane-1", "http://lane-1.test/v1/chat/completions"),
            ("lane-2", "http://lane-2.test/v1/chat/completions"),
        ),
    )

    def fake_lane_attempt(**kwargs):
        lane_seen.append((kwargs["config"].url, kwargs["cancel_event"]))
        lane_cancel.set()
        return lc.AttemptOutcome(
            backend=Backend.SUBSCRIPTION, model=None, findings=(), content="",
            error_kind="transport", error_text="cancelled", status_code=None,
            finish_reason="", usage_metrics={}, span_context=None, raw_response=None,
        )

    monkeypatch.setattr(lc, "_run_llm_attempt", fake_lane_attempt)
    _, lane_name = lc._ask_subscription_lanes(
        sub_cfg, messages, "v2", {}, 1, walk=walk, cancel_event=lane_cancel,
    )
    assert lane_name == "lane-1"
    assert lane_seen == [("http://lane-1.test/v1/chat/completions", lane_cancel)]

    # 3. _run_subscription_fallback and _run_go_last_resort exit immediately when already set.
    already_cancelled = threading.Event()
    already_cancelled.set()
    called: list[str] = []
    monkeypatch.setattr(lc, "_run_llm_attempt", lambda **kw: called.append("attempt"))
    assert lc._run_subscription_fallback(
        messages, "v2", {}, hunks, None, 1, walk=walk, cancel_event=already_cancelled,
    ) is None
    assert lc._run_go_last_resort(
        messages, "v2", {}, hunks, None, 1, walk=walk, cancel_event=already_cancelled,
    ) is None
    assert called == []

    # 4. Primary callers forward cancel_event into fallback helpers.
    forwarded: list[tuple[str, threading.Event | None]] = []
    caller_cancel = threading.Event()

    def spy_sub(*args, **kwargs):
        forwarded.append(("subscription", kwargs.get("cancel_event")))
        return None

    def spy_free(*args, **kwargs):
        forwarded.append(("free", kwargs.get("cancel_event")))
        return None, None, "", None

    def spy_go(*args, **kwargs):
        forwarded.append(("go", kwargs.get("cancel_event")))
        return None

    monkeypatch.setattr(lc, "_run_subscription_fallback", spy_sub)
    monkeypatch.setattr(lc, "_run_free_provider_fallback", spy_free)
    monkeypatch.setattr(lc, "_run_go_last_resort", spy_go)
    monkeypatch.setattr(availability, "second_lineage_share_spent", lambda: False)

    lc.review_second_lineage(evidence, 1, ("model-a",), cancel_event=caller_cancel)
    assert ("subscription", caller_cancel) in forwarded

    forwarded.clear()
    cloud_walk = review_ladder.ReviewWalk(diff_chars=20, mechanical_diff=False, lane_first=True)
    monkeypatch.setattr(
        lc, "_try_cloud_primary",
        lambda *a, **kw: lc._CloudPrimaryResult(
            answer=LlmReviewResponse(kind="all_failed", error="skip"),
        ),
    )
    lc._review_cloud_primary(evidence, 1, "caveman", caller_cancel, "", cloud_walk)
    assert ("subscription", caller_cancel) in forwarded

    forwarded.clear()
    monkeypatch.setattr(
        lc, "_run_review_arm",
        lambda *a, **kw: lc._ArmOutcome(
            backend=Backend.CAVE, kind="transport_error", error_text="down",
        ),
    )
    cave_walk = review_ladder.ReviewWalk(diff_chars=20, mechanical_diff=False)
    lc._review_cave_primary(evidence, 1, "caveman", caller_cancel, "", cave_walk)
    assert ("free", caller_cancel) in forwarded
    assert ("subscription", caller_cancel) in forwarded
    assert ("go", caller_cancel) in forwarded


def test_judge_findings_honors_cancel_event(monkeypatch) -> None:
    """judge_findings returns () immediately when cancel_event is set, forwards
    cancel_event to _call_backend otherwise, and _judge_evidence_packet skips
    backup backends once cancellation fires."""
    import threading
    from personas.code_reviewer import judge as cr_judge

    hunks = [Hunk(path="a.py", body="@@ -1 +1 @@\n+x = 1\n")]
    evidence = assemble_evidence(hunks)
    findings_repr: list[lc.JudgeFindingRepr] = [{
        "rule_name": "bug",
        "category": "correctness",
        "file": "a.py",
        "line": 1,
        "severity": "medium",
        "message": "bad value",
    }]

    # Pre-set cancel_event short-circuits before _call_backend.
    cancelled = threading.Event()
    cancelled.set()
    backend_calls: list[threading.Event | None] = []

    def spy_call_backend(config, messages, cancel_event=None):
        backend_calls.append(cancel_event)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"verdicts": [
                {"index": 0, "is_real_bug": True, "confidence": 0.9, "reasoning": "real"},
            ]})}}]},
        )

    monkeypatch.setattr(lc, "_call_backend", spy_call_backend)
    assert lc.judge_findings(findings_repr, evidence, 1, cancel_event=cancelled) == ()
    assert backend_calls == []

    # Unset cancel_event is forwarded into _call_backend.
    active = threading.Event()
    verdicts = lc.judge_findings(findings_repr, evidence, 1, cancel_event=active)
    assert len(verdicts) == 1
    assert backend_calls == [active]

    # _judge_evidence_packet skips backup cloud/cave backends once cancel_event fires.
    packet_cancel = threading.Event()
    attempted_configs: list[str] = []
    cfg1 = replace(lc._BACKEND_CONFIGS[Backend.POOLSIDE], model="judge-1")
    cfg2 = replace(lc._BACKEND_CONFIGS[Backend.OPENROUTER], model="judge-2")
    monkeypatch.setattr(cr_judge, "cloud_judge_configs", lambda: [cfg1, cfg2])
    monkeypatch.setattr(cr_judge, "_cave_judge_config", lambda: cfg2)

    def fake_judge_findings(*args, config=None, cancel_event=None, **kwargs):
        attempted_configs.append(config.model if config else "default")
        assert cancel_event is packet_cancel
        packet_cancel.set()
        return ()

    monkeypatch.setattr(cr_judge, "judge_findings", fake_judge_findings)
    assert cr_judge._judge_evidence_packet(
        findings_repr, evidence, 1, cancel_event=packet_cancel,
    ) == ()
    assert attempted_configs == ["judge-1"]

