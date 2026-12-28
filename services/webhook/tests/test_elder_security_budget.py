"""grug#2167: the security pass keeps time when the main review spends the budget.

The main Tier-1 review and the code-only security pass share one deadline,
``started + _staged_review_budget_s()``. A main pass that runs until that
instant leaves the security pass nothing, so it logs outcome ``unavailable``
and Elder does not approve. The reserve holds a slice back for that pass
when the diff has sensitive paths, and both deadlines stay inside
``GRUG_REVIEW_JOB_TIMEOUT_S``.
"""
from __future__ import annotations

import logging
import time
from unittest.mock import patch

import httpx
import pytest

from llm_client import (
    Backend,
    FindingJudgement,
    LlmReviewResponse,
    _review_deadline,
    _REVIEW_DEADLINE,
    _staged_review_budget_s,
)
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.judge import RefuteOutcome

_DIFF = """diff --git a/src/auth/session.py b/src/auth/session.py
--- a/src/auth/session.py
+++ b/src/auth/session.py
@@ -1,2 +1,3 @@
 context
+check = token == expected
 tail
diff --git a/src/plain.py b/src/plain.py
--- a/src/plain.py
+++ b/src/plain.py
@@ -1,2 +1,3 @@
 context
+x = 1
 tail
"""

_PLAIN_DIFF = """diff --git a/src/plain.py b/src/plain.py
--- a/src/plain.py
+++ b/src/plain.py
@@ -1,2 +1,3 @@
 context
+x = 1
 tail
"""


def _payload() -> dict:
    return {
        "action": "opened",
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7,
            "head": {"sha": "abcd1234efgh"},
            "base": {"sha": "base5678ijkl"},
            "title": "Audited hardening",
            "body": "plain",
            "user": {"login": "alice"},
        },
    }


def _diff_response(diff: str) -> httpx.Response:
    return httpx.Response(
        200, text=diff, request=httpx.Request("GET", "https://example.test"),
    )


class _Clock:
    """Monotonic time that stays put until a model call spends its deadline."""

    def __init__(self) -> None:
        # Whole seconds: these budgets fit to the second, and a fraction can round
        # a minute to just under one, which failed this file on main now and then.
        self.now = float(int(time.monotonic()))

    def __call__(self) -> float:
        return self.now

    def advance_to(self, deadline: float) -> None:
        if deadline > self.now:
            self.now = deadline


class _Harness:
    def __init__(self, monkeypatch, clock: _Clock):
        self.clock = clock
        self.passes: list[tuple[float | None, float, float]] = []
        self.grade_deadlines: list[float | None] = []
        self.grade_at: list[float] = []
        monkeypatch.setattr(time, "monotonic", clock)
        monkeypatch.setattr(cr_dispatch, "review_diff", self._review)
        monkeypatch.setattr(cr_dispatch, "grade_findings", self._grade)
        monkeypatch.setattr(cr_dispatch, "refute_with_outcome", self._refute)
        monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
        self.events: list[str] = []
        monkeypatch.setattr(
            cr_dispatch, "post_review",
            lambda *a, **kw: self.events.append(kw["result"].event) or {},
        )
        monkeypatch.setattr(
            cr_dispatch, "with_install_token_retry",
            lambda inst_id, fn: fn("fake-token"),
        )
        monkeypatch.setattr(
            review_publish, "with_install_token_retry",
            lambda inst_id, fn: fn("fake-token"),
        )
        monkeypatch.setattr(
            cr_dispatch, "fetch_file_contents",
            lambda token, owner, repo, paths, sha: {
                path: "context\ncheck = token == expected\ntail\n" for path in paths
            },
        )

    def _review(self, evidence, installation_id, voice="caveman", cancel_event=None):
        now = time.monotonic()
        outer = _REVIEW_DEADLINE.get()
        budget = _staged_review_budget_s()
        # No outer deadline: Tier-1 starts its own clock here and keeps the
        # whole staged budget. An outer deadline shortens that, and the pass
        # spends whatever it was given.
        effective = now + budget if outer is None else min(outer, now + budget)
        self.passes.append((outer, now, effective))
        if effective <= now:
            return LlmReviewResponse(kind="all_failed", error="ReviewDeadlineReached")
        self.clock.advance_to(effective)
        return LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        )

    def _grade(self, evaluation, evidence, installation_id, cancel_event=None):
        now = time.monotonic()
        deadline = _REVIEW_DEADLINE.get()
        self.grade_deadlines.append(deadline)
        self.grade_at.append(now)
        # The main funnel fail-opens when its judge starts on the deadline.
        # The security pass's except turns that same start into outcome
        # unavailable. The first grade is the main funnel. A later one is
        # the security pass.
        if len(self.grade_deadlines) > 1 and (deadline is None or now >= deadline):
            raise RuntimeError("ReviewDeadlineReached")
        return tuple(
            FindingJudgement(i, True, "real", 0.9)
            for i, _ in enumerate(evaluation.findings)
        )

    def _refute(self, findings, evidence, installation_id, cancel_event=None):
        return RefuteOutcome(
            tuple(
                FindingJudgement(i, True, "quoted line shows it", 0.99)
                for i, _ in enumerate(findings)
            ),
            frozenset(),
        )


def _run(diff: str):
    with patch("httpx.get", return_value=_diff_response(diff)):
        return cr_dispatch.dispatch_code_review(_payload(), blocking=False)


def _arm(monkeypatch, *, budget: str):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    monkeypatch.setenv("GRUG_DEEP_ASYNC", "0")
    monkeypatch.delenv("GRUG_SECOND_LINEAGE_REVIEW", raising=False)
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", budget)
    clock = _Clock()
    origin = clock.now
    harness = _Harness(monkeypatch, clock)
    return origin, harness


def _outcomes(caplog) -> list[str]:
    name = cr_dispatch.log.name
    return [
        rec.outcome
        for rec in caplog.records
        if rec.name == name and rec.message == "elder_quarantined_pass"
    ]


def test_security_pass_reviews_after_the_main_pass_spends_its_budget(monkeypatch, caplog):
    """The main pass runs until the deadline it is given. The security pass
    still logs outcome reviewed. On main both share one deadline, so this fails.
    """
    origin, harness = _arm(monkeypatch, budget="240")
    with caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_DIFF)

    assert _outcomes(caplog) == ["reviewed"]
    assert len(harness.passes) == 2, harness.passes
    main_outer, _main_now, main_effective = harness.passes[0]
    security_outer, security_now, _security_effective = harness.passes[1]
    floor = 60  # #2167 worked example: a minute per model call, including each judge.
    assert main_outer is not None
    assert security_outer is not None
    # #2167: four one-minute calls in 240s must end at 60, 120, 180 and 240s.
    assert main_effective - origin == pytest.approx(60)
    assert security_outer - main_outer == pytest.approx(2 * floor)
    assert security_outer == pytest.approx(origin + 240 - floor)
    assert security_now < security_outer
    assert harness.grade_at[0] < harness.grade_deadlines[0]
    assert harness.grade_deadlines[0] == pytest.approx(origin + 240 - 2 * floor)
    assert harness.grade_deadlines[0] - harness.grade_at[0] == pytest.approx(floor)
    assert harness.grade_at[-1] < harness.grade_deadlines[-1]
    assert harness.grade_deadlines[-1] == pytest.approx(origin + 240)
    assert _outcomes(caplog) == ["reviewed"]


def test_empty_sensitive_paths_leave_the_main_deadline_unchanged(monkeypatch, caplog):
    origin, harness = _arm(monkeypatch, budget="700")
    with caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_PLAIN_DIFF)

    assert harness.passes, "the main review did not run"
    outer, now, effective = harness.passes[0]
    assert outer is None
    # #2167 requires all 700 configured seconds when there are no sensitive paths.
    assert effective == pytest.approx(now + 700)
    assert len(harness.passes) == 1
    assert _outcomes(caplog) == []
    assert origin <= now


def test_both_pass_deadlines_end_at_or_before_the_job_timeout(monkeypatch, caplog):
    """The staged budget's ceiling is 740s and the job timeout defaults under
    that. Every deadline the two passes run under has to end at the timeout.
    """
    timeout = 720.0
    # The consumer reserves 40s of this job for publication.
    origin, harness = _arm(monkeypatch, budget="740")
    with _review_deadline(origin + timeout - 40), caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_DIFF)

    assert len(harness.passes) == 2, harness.passes
    bound = origin + timeout - 40
    for outer, now, effective in harness.passes:
        assert effective <= bound
        if outer is not None:
            assert outer <= bound
        assert now <= bound
    assert harness.grade_deadlines, "the judge never ran under a deadline"
    for deadline in harness.grade_deadlines:
        assert deadline is not None
        assert deadline <= bound
    assert _outcomes(caplog) == ["reviewed"]


def test_second_lineage_deadline_ends_at_the_job_timeout(monkeypatch, caplog):
    """A concurrent pass inherits the same 720s job less 40s for publication."""
    seen: list[float | None] = []

    def _second(*_args, **_kwargs):
        seen.append(_REVIEW_DEADLINE.get())
        return LlmReviewResponse(kind="all_failed", error="stopped")

    origin, _harness = _arm(monkeypatch, budget="740")
    monkeypatch.setenv("GRUG_SECOND_LINEAGE_REVIEW", "1")
    monkeypatch.setattr(cr_dispatch, "review_second_lineage", _second)
    with _review_deadline(origin + 680), caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_DIFF)

    assert seen, "second lineage did not run"
    assert seen[0] == pytest.approx(origin + 680)
    assert seen[0] <= origin + 680


def _incomplete(caplog):
    return [rec for rec in caplog.records if rec.message == "elder_review_incomplete"]


def test_main_judge_keeps_a_cohort_after_the_diff(monkeypatch, caplog):
    """Staged budget 700 without an outer cap. The diff used to stop on the judge's deadline."""
    origin, harness = _arm(monkeypatch, budget="700")
    with caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_DIFF)

    # #2167: reserve the final three minutes of 700s for the main judge,
    # security read and security judge. That leaves 520s for the main diff.
    floor = 60
    assert _outcomes(caplog) == ["reviewed"]
    assert _incomplete(caplog) == []
    _main_outer, _main_now, main_effective = harness.passes[0]
    assert main_effective - origin == pytest.approx(520)
    assert harness.grade_at[0] == pytest.approx(main_effective)
    assert harness.grade_deadlines[0] - origin == pytest.approx(580)
    assert harness.grade_deadlines[0] - harness.grade_at[0] == pytest.approx(floor)
    security_outer, security_now, _security_effective = harness.passes[1]
    assert security_outer - origin == pytest.approx(640)
    assert security_now < security_outer
    assert harness.grade_deadlines[-1] == pytest.approx(origin + 700)
    assert harness.grade_at[-1] < harness.grade_deadlines[-1]


def _assert_short_window_drops_the_grade(monkeypatch, caplog, timeout: str):
    """60s and 90s cannot hold a diff and its grade. The leftover is not a slice."""
    origin, harness = _arm(monkeypatch, budget="700")
    with _review_deadline(origin + float(timeout)), caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        _run(_DIFF)

    incomplete = _incomplete(caplog)
    assert incomplete, "a short window stayed silent"
    assert all(record.complete is False for record in incomplete)
    dropped = {name for record in incomplete for name in record.dropped}
    assert "main grade" in dropped
    assert "security diff" in dropped
    assert "security grade" in dropped
    assert len(harness.passes) == 1, harness.passes
    assert harness.grade_at == []
    assert _outcomes(caplog) == ["dropped"]
    assert harness.events
    assert "APPROVE" not in harness.events


def test_a_60s_window_drops_the_passes_that_do_not_fit(monkeypatch, caplog):
    _assert_short_window_drops_the_grade(monkeypatch, caplog, "60")


def test_a_90s_window_drops_the_passes_that_do_not_fit(monkeypatch, caplog):
    _assert_short_window_drops_the_grade(monkeypatch, caplog, "90")

def test_two_sensitive_cohorts_reserve_an_extra_read(monkeypatch, caplog):
    """#2167 option 1 sizes the reserve from sensitive text alone."""
    origin, harness = _arm(monkeypatch, budget="700")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    with caplog.at_level(logging.INFO, logger=cr_dispatch.log.name):
        # Each hunk must fit individually or the planner excludes it.
        first = _DIFF.split("diff --git a/src/plain.py")[0].replace("check = token == expected", "x" * 4100)
        _run(first + first.replace("session.py", "access.py"))

    # Two security reads and two grades at one minute each leave 460s of 700.
    assert harness.passes[0][2] - origin == pytest.approx(460)
    assert _outcomes(caplog) == ["reviewed"]
