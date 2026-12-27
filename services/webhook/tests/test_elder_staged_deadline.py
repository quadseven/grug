"""grug#1216: the staged scheduler starves later cohorts.

Live 2026-10-17: the Tier-1 scheduler started a cohort only while
`elapsed + reserve <= budget`, with the reserve set to one worst-case ladder
walk (Cave review timeout + two SaaS fallbacks + every cloud tier: 480-575s
of a 600-700s budget). Staged and file-split reviews stopped starting cohorts
after 68-157s and ended `partial_review` with cohorts "never attempted", while
the review still had minutes left.

The fix runs the review under a deadline: every model call is clamped to the
time left, so the scheduler only reserves what one cohort needs.
"""
from __future__ import annotations

import json
import time
from unittest.mock import patch

import httpx
import llm_client as lc
import pytest
from llm_client import Backend, Hunk, LlmReviewResponse, review_diff
from review_evidence import assemble_evidence
import model_availability as availability
import provider_wire

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")


@pytest.fixture(autouse=True)
def _owned_ladder(monkeypatch):
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "700")
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "330")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)


class _Clock:
    """Monotonic time that only moves when a model call says so."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


def _completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "model": "test-model-id",
        },
    )


def _big_hunk(path: str, marker: str) -> Hunk:
    body = "@@ -1 +1 @@\n" + "\n".join(f"+{marker} line {i}" for i in range(500))
    return Hunk(path=path, body=body)


def test_later_cohorts_still_run_while_the_budget_has_time(monkeypatch) -> None:
    """Three cohorts, each answered in 150s of a 700s budget. The old reserve
    (330 + 2 x 40 = 410s) skipped cohorts 2 and 3 after the first; under the
    deadline all three run and the review is complete."""
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [
        _big_hunk("src/a.py", "AAA"),
        _big_hunk("src/b.py", "BBB"),
        _big_hunk("src/c.py", "CCC"),
    ]
    assert lc.review_is_staged(hunks)
    timeouts: list[float] = []

    def respond(_url, **kwargs) -> httpx.Response:
        timeouts.append(kwargs["timeout"])
        clock.now += 150.0
        return _completion(json.dumps({"findings": []}))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert out.coverage is not None
    assert out.coverage.unattempted_cohorts == ()
    assert out.coverage.completed_cohorts == out.coverage.total_cohorts == 3
    assert out.kind == "reviewed", out.error
    # Every call was clamped to the deadline, never past it.
    assert all(t <= 700.0 for t in timeouts)
    assert timeouts[-1] <= 700.0 - 300.0


def test_a_call_is_clamped_to_the_time_left() -> None:
    sent: list[float] = []

    def respond(_url, **kwargs) -> httpx.Response:
        sent.append(kwargs["timeout"])
        return httpx.Response(200, json={})

    deadline = time.monotonic() + 30.0
    with patch.object(httpx, "post", side_effect=respond):
        provider_wire._post_with_retries("http://x.test", {}, {}, 330.0, 1, 1, deadline, public=True)

    assert len(sent) == 1
    assert sent[0] <= 30.0


def test_a_call_is_not_sent_once_the_deadline_has_passed() -> None:
    with patch.object(httpx, "post") as post, pytest.raises(lc.ReviewDeadlineReached):
        provider_wire._post_with_retries(
            "http://x.test", {}, {}, 330.0, 1, 1, time.monotonic() + 1.0,
            public=True,
        )
    post.assert_not_called()


def test_no_deadline_keeps_the_configured_timeout() -> None:
    sent: list[float] = []

    def respond(_url, **kwargs) -> httpx.Response:
        sent.append(kwargs["timeout"])
        return httpx.Response(200, json={})

    with patch.object(httpx, "post", side_effect=respond):
        provider_wire._post_with_retries("http://x.test", {}, {}, 330.0, 1, 1, public=True)

    assert sent == [330.0]


def test_a_deadline_cut_timeout_does_not_slow_bench_the_model() -> None:
    """The clamp, not the model, made the call time out: re-raised as
    ReviewDeadlineReached, which the slow bench ignores."""
    def respond(_url, **_kwargs) -> httpx.Response:
        raise httpx.ReadTimeout("clamped")

    with (
        patch.object(httpx, "post", side_effect=respond),
        pytest.raises(lc.ReviewDeadlineReached) as cut,
    ):
        provider_wire._post_with_retries(
            "http://x.test", {}, {}, 45.0, 1, 1, time.monotonic() + 20.0,
            public=True,
        )

    for _ in range(10):
        availability._note_model_timeout(Backend.POOLSIDE, lc._POOLSIDE_MODEL, cut.value)
    assert availability._slow_bench_state == {}


def test_a_full_timeout_under_a_distant_deadline_is_still_a_timeout() -> None:
    def respond(_url, **_kwargs) -> httpx.Response:
        raise httpx.ReadTimeout("slow model")

    with (
        patch.object(httpx, "post", side_effect=respond),
        pytest.raises(httpx.ReadTimeout),
    ):
        provider_wire._post_with_retries(
            "http://x.test", {}, {}, 45.0, 1, 1, time.monotonic() + 600.0,
            public=True,
        )


def test_the_deadline_reaches_calls_inside_the_block_only() -> None:
    assert lc._REVIEW_DEADLINE.get() is None
    with lc._review_deadline(time.monotonic() + 100.0):
        outer = lc._REVIEW_DEADLINE.get()
        with lc._review_deadline(time.monotonic() + 500.0):
            assert lc._REVIEW_DEADLINE.get() == outer, "an inner block never extends"
    assert lc._REVIEW_DEADLINE.get() is None


def test_a_cohort_the_deadline_cut_is_reported_never_attempted() -> None:
    with lc._review_deadline(time.monotonic() + 5.0):
        responses = lc._run_staged_cohorts(
            cohort_count=1,
            run_cohort=lambda _index: LlmReviewResponse(
                kind="all_failed", error="poolside: ReviewDeadlineReached",
            ),
            budget_seconds=700,
            reserve_seconds=60,
            cancel_event=None,
            max_attempts=1,
        )

    assert responses[0].error.startswith(lc._SKIPPED_COHORT_PREFIX)
    assert lc._unattempted_cohort_indexes(responses) == (1,)


def test_a_cohort_that_really_failed_stays_failed() -> None:
    """Failed with time still on the deadline: a real failure, not a cut."""
    with lc._review_deadline(time.monotonic() + 600.0):
        responses = lc._run_staged_cohorts(
            cohort_count=1,
            run_cohort=lambda _index: LlmReviewResponse(
                kind="all_failed", error="poolside: ReadTimeout",
            ),
            budget_seconds=700,
            reserve_seconds=60,
            cancel_event=None,
            max_attempts=1,
        )

    assert responses[0].error == "poolside: ReadTimeout"
    assert lc._unattempted_cohort_indexes(responses) == ()


def test_a_cohort_cut_mid_ladder_by_the_deadline_is_never_attempted(monkeypatch) -> None:
    """Cohort 1 answers; cohort 2's models each run out their timeout. The
    deadline cuts its ladder, so it ends as budget-starved ("never
    attempted"), not as a model outage, and nothing runs past the budget."""
    clock = _Clock()
    started = clock.now
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [_big_hunk("src/a.py", "AAA"), _big_hunk("src/b.py", "BBB")]

    def respond(_url, **kwargs) -> httpx.Response:
        prompt = kwargs["json"]["messages"][1]["content"]
        if "AAA" in prompt:
            clock.now += 100.0
            return _completion(json.dumps({"findings": []}))
        clock.now += kwargs["timeout"]
        raise httpx.ReadTimeout("slow")

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert out.coverage is not None
    assert out.coverage.unattempted_cohorts == (2,)
    assert out.coverage.completed_cohorts == 1
    # `_Tier1Review.started_at` reads the real clock a moment after `started`.
    assert clock.now - started <= 700.0 + 1.0


def test_slow_rungs_leave_every_cohort_room_for_the_subscription_lane(monkeypatch) -> None:
    """Live 2026-11-01: each cohort spent its time on rungs that could not
    answer, so six cohorts ran out the budget before the last ones started.
    Cohorts share what is left, and the lane keeps a reserve inside each share:
    every cohort below is served by the lane and none is starved."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    availability._subscription_daily_calls.clear()
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [_big_hunk(f"src/m{i}.py", f"C{i}C") for i in range(6)]
    lane_calls = 0

    def respond(url, **kwargs) -> httpx.Response:
        nonlocal lane_calls
        if "/subscription/" in url:
            lane_calls += 1
            clock.now += 30.0
            return _completion(json.dumps({"findings": []}))
        clock.now += kwargs["timeout"]
        raise httpx.ReadTimeout("slow")

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    availability._subscription_daily_calls.clear()
    assert out.kind == "reviewed"
    assert lane_calls == 6
    assert not out.error


def test_a_lane_at_its_daily_cap_reserves_nothing(monkeypatch) -> None:
    """When the lane cannot answer, lane_reserve is 0s, so cohort 0 of 6 in a
    600s deadline still receives its full fair share (600 / 6 = 100s) rather
    than leaving _RUNG_DEADLINE unset."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "0")
    now = time.monotonic()
    with lc._review_deadline(now + 600.0):
        with lc._cohort_share(0, 6):
            rung = lc._RUNG_DEADLINE.get()
    assert rung is not None
    assert 95.0 < rung - now <= 100.5


def test_a_tight_share_still_asks_the_first_rungs(monkeypatch) -> None:
    """Eleven cohorts share 70s each. Without a floor the reserve eats the
    share, and every rung but the lane would go unasked."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    with lc._review_deadline(time.monotonic() + 700.0):
        with lc._cohort_share(0, 11):
            left = lc._RUNG_DEADLINE.get() - time.monotonic()
    assert 25.0 < left <= 30.0


def test_run_staged_cohorts_respects_tighter_outer_review_deadline() -> None:
    """An active outer _REVIEW_DEADLINE below reserve_seconds stops starting later cohorts."""
    now = time.monotonic()
    calls: list[int] = []
    with lc._review_deadline(now + 40.0):
        responses = lc._run_staged_cohorts(
            cohort_count=2,
            run_cohort=lambda idx: (
                calls.append(idx),
                LlmReviewResponse(kind="reviewed", findings=()),
            )[1],
            budget_seconds=700.0,
            reserve_seconds=60.0,
            cancel_event=None,
        )
    assert calls == [0]
    assert responses[1].error.startswith(lc._SKIPPED_COHORT_PREFIX)


def test_tier1_retry_and_split_respect_tighter_outer_review_deadline() -> None:
    """_Tier1Review._can_retry and _split_budget_s obey a tighter outer _REVIEW_DEADLINE."""
    review = lc._Tier1Review(
        evidence=assemble_evidence([_big_hunk("src/a.py", "AAA")]),
        installation_id=2,
        voice="caveman",
        cancel_event=None,
    )
    now = time.monotonic()
    with lc._review_deadline(now + 20.0):
        assert review._can_retry() is False
        assert review._split_budget_s() is None
    with lc._review_deadline(now + 300.0):
        assert review._can_retry() is True
        split_budget = review._split_budget_s()
        assert split_budget is not None and split_budget <= 300.0


def test_review_reasoner_diff_sets_deadline_without_extending_outer(monkeypatch) -> None:
    """review_reasoner_diff runs inside _REVIEW_DEADLINE and never extends an outer deadline."""
    seen: list[float | None] = []

    def fake_once(*_args, **_kwargs) -> LlmReviewResponse:
        seen.append(lc._REVIEW_DEADLINE.get())
        return LlmReviewResponse(kind="reviewed", findings=())

    monkeypatch.setattr(lc, "_review_reasoner_diff_once", fake_once)
    evidence = assemble_evidence([_big_hunk("src/a.py", "AAA")])

    lc.review_reasoner_diff(evidence, installation_id=2)
    assert seen[0] is not None

    outer = time.monotonic() + 90.0
    with lc._review_deadline(outer):
        lc.review_reasoner_diff(evidence, installation_id=2)
    assert seen[1] == outer


def test_review_reasoner_diff_uses_deadline_and_runs_cohorts_past_370s(monkeypatch) -> None:
    """Three cohorts taking 200s each in a 700s budget with timeout=330s:
    with a 60s reserve (_MIN_DEADLINE_COHORT_SECONDS) instead of 330s, cohort 3
    starts at 400s (300s left >= 60s) and all three complete with clamped timeouts."""
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "700")
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "330")
    hunks = [
        _big_hunk("src/a.py", "AAA"),
        _big_hunk("src/b.py", "BBB"),
        _big_hunk("src/c.py", "CCC"),
    ]
    assert lc.review_is_staged(hunks)
    timeouts: list[float] = []
    seen_job_headers: list[str | None] = []

    def respond(_url, **kwargs) -> httpx.Response:
        timeouts.append(kwargs["timeout"])
        seen_job_headers.append(kwargs.get("headers", {}).get("X-Spark-Job"))
        clock.now += 200.0
        return _completion(json.dumps({"findings": []}))

    evidence = assemble_evidence(
        hunks, pr_context={"repo": "org/repo", "pr_number": 42},
    )
    with patch.object(httpx, "post", side_effect=respond):
        out = lc.review_reasoner_diff(evidence, installation_id=2)

    assert out.kind == "reviewed", out.error
    assert out.coverage is not None
    assert out.coverage.completed_cohorts == out.coverage.total_cohorts == 3
    assert out.coverage.unattempted_cohorts == ()
    assert len(timeouts) == 3
    # Cohort 1 at t=0 (700s left), cohort 2 at t=200 (500s left), cohort 3 at t=400 (300s left).
    # Allow 1e-9s tolerance for IEEE-754 rounding on (t0 + 700.0) - (t0 + 400.0).
    assert timeouts[0] <= 330.0
    assert timeouts[1] <= 330.0
    assert timeouts[2] <= 300.0 + 1e-9
    assert all(header is not None for header in seen_job_headers)


def test_tier1_review_honors_inherited_outer_deadline(monkeypatch) -> None:
    """An outer _REVIEW_DEADLINE tighter than the 700s staged budget governs
    _schedule, _can_retry, _split_budget_s, and _SparkPace.route, and an
    already-expired deadline yields 0.0 remaining budget."""
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [
        _big_hunk("src/a.py", "AAA"),
        _big_hunk("src/b.py", "BBB"),
        _big_hunk("src/c.py", "CCC"),
    ]
    evidence = assemble_evidence(hunks)
    seen_budgets: list[float] = []
    real_schedule = lc._Tier1Review._schedule

    def spy_schedule(self, cohorts, run_chunk, budget_seconds, **options):
        seen_budgets.append(budget_seconds)
        return real_schedule(self, cohorts, run_chunk, budget_seconds, **options)

    monkeypatch.setattr(lc._Tier1Review, "_schedule", spy_schedule)

    def respond(_url, **_kwargs) -> httpx.Response:
        clock.now += 70.0
        return _completion(json.dumps({"findings": []}))

    with (
        lc._review_deadline(clock.now + 120.0),
        patch.object(httpx, "post", side_effect=respond),
    ):
        out = review_diff(evidence, installation_id=2)

    # _schedule received the 120s outer budget, not 700s; after cohort 1 takes
    # 70s only 50s remain (< 60s reserve), so cohorts 2 and 3 are skipped.
    assert seen_budgets == [pytest.approx(120.0)]
    assert out.coverage is not None
    assert out.coverage.completed_cohorts == 1
    assert out.coverage.unattempted_cohorts == (2, 3)

    # Direct checks for _SparkPace.route and expired outer deadline returning 0.0.
    review = lc._Tier1Review(
        evidence=evidence,
        installation_id=2,
        voice="caveman",
        cancel_event=None,
    )
    pace = lc._SparkPace(count=3, budget_seconds=700.0)
    pace.note(lc.ChunkAttempt(), 50.0)
    with lc._review_deadline(clock.now + 80.0):
        # 2 remaining chunks * 50s mean = 100s > 80s outer deadline -> demoted.
        routed = pace.route(1, lc.ChunkAttempt())
        assert routed.skip_self_hosted is True

    with lc._review_deadline(clock.now - 5.0):
        assert review._remaining_budget_s() == 0.0
        assert review._can_retry() is False
        assert review._split_budget_s() is None


def test_cohort_share_caps_cohort_zero_without_subscription_lane(monkeypatch) -> None:
    """With the subscription lane disabled, cohort 0 is still capped to its
    1/6 fair share (~100s of 600s) so cohorts 1..5 are not starved, and the
    final cohort caps _RUNG_DEADLINE at _REVIEW_DEADLINE."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "false")
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "600")
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [_big_hunk(f"src/m{i}.py", f"C{i}C") for i in range(6)]
    cohort0_timeouts: list[float] = []

    def respond(_url, **kwargs) -> httpx.Response:
        prompt = kwargs["json"]["messages"][1]["content"]
        if "C0C" in prompt:
            cohort0_timeouts.append(kwargs["timeout"])
            clock.now += kwargs["timeout"]
            raise httpx.ReadTimeout("slow cohort 0")
        clock.now += 20.0
        return _completion(json.dumps({"findings": []}))

    with patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert cohort0_timeouts
    assert max(cohort0_timeouts) <= 100.0 + 0.5
    assert out.coverage is not None
    assert out.coverage.completed_cohorts == 5
    assert out.coverage.unattempted_cohorts == ()

    # Final cohort with less than _MIN_RUNG_SECONDS left must not exceed deadline.
    deadline = clock.now + 15.0
    with lc._review_deadline(deadline):
        with lc._cohort_share(5, 6):
            assert lc._RUNG_DEADLINE.get() == deadline
            with lc._post_lane_rung_context(False):
                assert lc._RUNG_DEADLINE.get() == deadline

    # When the subscription lane could answer, _post_lane_rung_context releases the cap.
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.delenv("GRUG_SUBSCRIPTION_DAILY_CAP", raising=False)
    availability._subscription_daily_calls.clear()
    with lc._review_deadline(clock.now + 600.0):
        with lc._cohort_share(0, 6):
            assert lc._RUNG_DEADLINE.get() is not None
            with lc._post_lane_rung_context(True):
                assert lc._RUNG_DEADLINE.get() is None


def test_cancellable_post_raises_deadline_reached_and_stops_abandoned_retries(
    monkeypatch,
) -> None:
    """_post_with_retries_cancellable must enforce deadline in its 0.25s poll loop,
    note the abandoned call, and stop abandoned retry threads on cancel or deadline."""
    import threading

    clock = _Clock()
    monkeypatch.setattr(provider_wire.time, "monotonic", clock)

    entered = threading.Event()
    release = threading.Event()
    post_calls = 0

    def blocking_post(_url, **_kwargs) -> httpx.Response:
        nonlocal post_calls
        post_calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return httpx.Response(503, json={"error": "retryable"})

    monkeypatch.setattr(provider_wire, "post", blocking_post)
    cfg = lc._BACKEND_CONFIGS[Backend.POOLSIDE]
    cancel_event = threading.Event()
    deadline = clock.now + 30.0
    abandoned_calls: list[str] = []
    orig_note = provider_wire._abandoned_calls.note_abandoned

    def spy_note(call_state, backend):
        abandoned_calls.append(backend)
        orig_note(call_state, backend)

    monkeypatch.setattr(provider_wire._abandoned_calls, "note_abandoned", spy_note)

    def advance_past_deadline() -> None:
        assert entered.wait(timeout=2.0)
        clock.now = deadline + 1.0

    driver = threading.Thread(target=advance_past_deadline, daemon=True)
    driver.start()
    try:
        with pytest.raises(provider_wire.ReviewDeadlineReached):
            provider_wire._post_with_retries_cancellable(
                cfg, {}, {}, transport_attempts=3, cancel_event=cancel_event,
                deadline=deadline, sleep=lambda _s: None,
                public=True,
            )
    finally:
        release.set()
        driver.join(timeout=2.0)

    assert abandoned_calls == [Backend.POOLSIDE.value]
    # Give the daemon thread a moment to exit after release; it must NOT retry past deadline.
    time.sleep(0.05)
    assert post_calls == 1

    # Direct check: cancel_event set during attempt 1 stops retries before sleeping.
    retry_cancel = threading.Event()
    sleeps: list[float] = []
    retry_calls = 0

    def fail_then_cancel(_url, **_kwargs) -> httpx.Response:
        nonlocal retry_calls
        retry_calls += 1
        retry_cancel.set()
        return httpx.Response(503, json={"error": "overload"})

    monkeypatch.setattr(provider_wire, "post", fail_then_cancel)
    with pytest.raises(httpx.RequestError, match="cancelled before retry"):
        provider_wire._post_with_retries(
            "http://x.test", {}, {}, 60.0, 3, 3,
            sleep=sleeps.append, cancel_event=retry_cancel,
            public=True,
        )
    assert retry_calls == 1
    assert sleeps == []





def test_fallback_stays_inside_cohort_share(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    monkeypatch.setattr(lc, "_subscription_lane_can_answer", lambda: True)
    outer = clock.now + 600
    with lc._review_deadline(outer):
        with lc._cohort_share(0, 6):
            assert lc._call_deadline(Backend.SUBSCRIPTION) == clock.now + 100
        clock.now += 50
        with lc._cohort_share(1, 6):
            assert lc._call_deadline(Backend.SUBSCRIPTION) == clock.now + 110
        assert lc._call_deadline(Backend.SUBSCRIPTION) == outer


def test_releasing_reserve_preserves_cohort_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    monkeypatch.setattr(lc, "_subscription_lane_can_answer", lambda: True)
    with lc._review_deadline(clock.now + 120):
        with lc._cohort_share(0, 6), lc._post_lane_rung_context(True):
            assert lc._call_deadline(Backend.CAVE) == clock.now + 20
        assert lc._call_deadline(Backend.CAVE) == clock.now + 120


def test_slow_fallback_reports_partial_review(monkeypatch):
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setattr(availability, "_subscription_daily_calls", {})
    clock = _Clock()
    started = clock.now
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [_big_hunk(f"src/m{i}.py", f"C{i}C") for i in range(6)]
    fallback_limits = []

    def respond(url, **kwargs):
        if "C0C" not in kwargs["json"]["messages"][1]["content"]:
            return _completion(json.dumps({"findings": []}))
        if "/subscription/" in url:
            fallback_limits.append(clock.now + kwargs["timeout"] - started)
        clock.now += kwargs["timeout"]
        raise httpx.ReadTimeout("slow")

    with lc._review_deadline(started + 700), patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert fallback_limits and max(fallback_limits) <= 700 / 6 + 0.01
    assert out.coverage.completed_cohorts == 5
    assert out.error.startswith("partial review:")
    assert clock.now - started <= 700


def test_huge_pr_reviews_riskiest_files_first_within_deadline_and_names_unreviewed(
    monkeypatch,
) -> None:
    """#2022: a huge PR finishes within its job deadline, reviewing riskiest
    cohorts (contracts, then implementation) ahead of larger documentation
    files and naming the skipped remainder as unreviewed."""
    from personas.code_reviewer.markings import _coverage_file_lines

    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    monkeypatch.setenv("GRUG_REVIEW_MAX_COHORTS", "10")
    clock = _Clock()
    started = clock.now
    monkeypatch.setattr(lc.time, "monotonic", clock)
    hunks = [
        Hunk(path="docs/guide.md", body="@@ -1 +1 @@\n+DOC_MARK\n" + "d" * 6500),
        Hunk(path="services/auth.py", body="@@ -1 +1 @@\n+AUTH_MARK\n" + "a" * 4500),
        Hunk(path="schemas/token.py", body="@@ -1 +1 @@\n+SCHEMA_MARK\n" + "s" * 4500),
    ]
    seen_order: list[str] = []

    def respond(_url, **kwargs):
        prompt = kwargs["json"]["messages"][1]["content"]
        for marker in ("SCHEMA_MARK", "AUTH_MARK", "DOC_MARK"):
            if marker in prompt:
                seen_order.append(marker)
        clock.now += 80.0
        return _completion(json.dumps({"findings": []}))

    # Budget of 200s fits two 80s cohorts (160s); the remaining 40s is under
    # _MIN_DEADLINE_COHORT_SECONDS (45s), so the third cohort is skipped cleanly.
    with lc._review_deadline(started + 200.0), patch.object(httpx, "post", side_effect=respond):
        out = review_diff(assemble_evidence(hunks), installation_id=2)

    assert clock.now - started <= 200.0
    assert seen_order == ["SCHEMA_MARK", "AUTH_MARK"]
    assert out.kind == "reviewed"
    assert out.coverage is not None
    assert out.coverage.reviewed_paths == ("schemas/token.py", "services/auth.py")
    assert out.coverage.unwalked_paths == ("docs/guide.md",)
    summary_lines = _coverage_file_lines(out.coverage)
    assert "Files reviewed (2): `schemas/token.py`, `services/auth.py`." in summary_lines
    assert "Files not reviewed (1): `docs/guide.md`." in summary_lines
