"""Bounded concurrency for Elder adjudication and additional lineage passes.

Verifies parallel speedup, contextvar propagation (_REVIEW_DEADLINE and
_SPARK_JOB), single-unit fast path (no thread pool), deterministic ordering
under out-of-order completion, and fail-open behavior across:
  - judge.grade_findings
  - judge.refute_with_outcome
  - judge.falsify_with_outcome
  - dispatch._review_additional_lineages
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from llm_client import (
    Backend,
    Finding as LlmFinding,
    FindingJudgement as FJ,
    FindingOrigin,
    Hunk,
    LlmReviewResponse,
    _REVIEW_DEADLINE,
    _SPARK_JOB,
    _review_deadline,
    _spark_job_scope,
)
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import judge
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.judge import RefuteOutcome
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from review_evidence import assemble_evidence


def _make_finding(
    index: int,
    *,
    severity: str = "medium",
    path: str = "src/app.py",
    rule: str | None = None,
) -> Finding:
    return Finding(
        file=path,
        line=index + 1,
        severity=severity,  # type: ignore[arg-type]
        rule_name=rule or f"rule-{index}",
        message=f"finding message {index}",
        suggestion=None,
    )


def _make_evidence(paths: tuple[str, ...] = ("src/app.py",)):
    hunks = [Hunk(p, "+x = 1\n") for p in paths]
    return assemble_evidence(
        hunks,
        pr_context={
            "repo": "quadseven/grug",
            "pr_number": 42,
            "head_sha": "abcd1234",
            "base_sha": "base1234",
            "installation_id": 7,
            "repo_private": False,
        },
        file_contents={p: "x = 1\n" for p in paths},
    )


def _patch_plain_judge(monkeypatch, fn):
    monkeypatch.setattr(judge, "_cave_judge_config", lambda: None)
    monkeypatch.setattr(judge, "cloud_judge_configs", lambda: [])
    monkeypatch.setattr(judge, "judge_findings", fn)


# ---------------------------------------------------------------------------
# Parallel speedup & concurrency benchmarks
# ---------------------------------------------------------------------------


def test_grade_findings_runs_three_batches_concurrently(monkeypatch):
    """3 batches of 25 findings with 0.12s per-call delay finish near 1 batch
    duration rather than 3 serial batches (0.36s)."""
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    delay = 0.12

    def fake_judge(findings, evidence, installation_id, **kwargs):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(delay)
            return tuple(FJ(i, True, "ok", 0.9) for i in range(len(findings)))
        finally:
            with lock:
                in_flight -= 1

    _patch_plain_judge(monkeypatch, fake_judge)
    findings = tuple(_make_finding(i) for i in range(judge.JUDGE_BATCH_SIZE * 3))
    evaluation = CodeReviewEvaluation(
        conclusion="success",
        findings=findings,
    )

    started = time.monotonic()
    verdicts = judge.grade_findings(evaluation, _make_evidence(), installation_id=7)
    elapsed = time.monotonic() - started

    assert len(verdicts) == 75
    assert max_in_flight >= 2
    assert elapsed < delay * 2.5


def test_refute_with_outcome_runs_batches_concurrently(monkeypatch):
    """3 batches in refute_with_outcome run concurrently in bounded workers."""
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    delay = 0.12

    def fake_judge(findings, evidence, installation_id, **kwargs):
        nonlocal in_flight, max_in_flight
        assert kwargs.get("refute") is True
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(delay)
            return tuple(FJ(i, True, "grounded", 0.95) for i in range(len(findings)))
        finally:
            with lock:
                in_flight -= 1

    _patch_plain_judge(monkeypatch, fake_judge)
    findings = tuple(
        _make_finding(i, severity="high")
        for i in range(judge.JUDGE_BATCH_SIZE * 3)
    )

    started = time.monotonic()
    outcome = judge.refute_with_outcome(findings, _make_evidence(), installation_id=7)
    elapsed = time.monotonic() - started

    assert len(outcome.verdicts) == 75
    assert outcome.unavailable == frozenset()
    assert max_in_flight >= 2
    assert elapsed < delay * 2.5


def test_falsify_with_outcome_runs_six_findings_in_two_waves_within_budget(
    monkeypatch,
):
    """6 blocking findings with 0.12s per-call delay and default 4 workers
    finish in ~2 waves (~0.24s) with zero unavailable under a 0.45s budget
    where serial execution (0.72s) would mark findings unavailable."""
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    delay = 0.12

    def fake_judge(findings, evidence, installation_id, **kwargs):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(delay)
            return (FJ(0, True, "confirmed", 0.95),)
        finally:
            with lock:
                in_flight -= 1

    _patch_plain_judge(monkeypatch, fake_judge)
    monkeypatch.delenv("GRUG_FALSIFIER_MAX_WORKERS", raising=False)
    monkeypatch.setattr(judge, "_VERIFIER_BUDGET_SECONDS", 0.45)

    findings = tuple(_make_finding(i, severity="high") for i in range(6))
    started = time.monotonic()
    outcome, cost = judge.falsify_with_outcome(
        findings, _make_evidence(), installation_id=7,
    )
    elapsed = time.monotonic() - started

    assert len(outcome.verdicts) == 6
    assert outcome.unavailable == frozenset()
    assert cost.model_calls == 6
    assert max_in_flight >= 2
    assert max_in_flight <= 4
    assert elapsed < delay * 4.0


def test_falsify_with_outcome_respects_env_worker_cap(monkeypatch):
    """GRUG_FALSIFIER_MAX_WORKERS overrides the default 4-worker cap."""
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def fake_judge(findings, evidence, installation_id, **kwargs):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.06)
            return (FJ(0, True, "ok", 0.95),)
        finally:
            with lock:
                in_flight -= 1

    _patch_plain_judge(monkeypatch, fake_judge)
    monkeypatch.setenv("GRUG_FALSIFIER_MAX_WORKERS", "2")
    findings = tuple(_make_finding(i, severity="high") for i in range(6))

    outcome, cost = judge.falsify_with_outcome(
        findings, _make_evidence(), installation_id=7,
    )

    assert len(outcome.verdicts) == 6
    assert cost.model_calls == 6
    assert max_in_flight == 2


# ---------------------------------------------------------------------------
# Single-unit fast path (no thread pool)
# ---------------------------------------------------------------------------


def test_single_batch_or_finding_skips_thread_pool(monkeypatch):
    """Single-batch grade/refute and single-finding falsify do not create a
    ThreadPoolExecutor."""
    def forbid_pool(*args, **kwargs):
        raise AssertionError("ThreadPoolExecutor should not be created for 1 item")

    monkeypatch.setattr(judge, "ThreadPoolExecutor", forbid_pool)
    _patch_plain_judge(
        monkeypatch,
        lambda findings, evidence, installation_id, **kwargs: tuple(
            FJ(i, True, "ok", 0.95) for i in range(len(findings))
        ),
    )

    one_finding = (_make_finding(0, severity="high"),)
    evaluation = CodeReviewEvaluation(
        conclusion="failure", findings=one_finding,
    )
    evidence = _make_evidence()

    assert len(judge.grade_findings(evaluation, evidence, installation_id=7)) == 1
    assert len(judge.refute_with_outcome(one_finding, evidence, installation_id=7).verdicts) == 1
    outcome, cost = judge.falsify_with_outcome(one_finding, evidence, installation_id=7)
    assert len(outcome.verdicts) == 1
    assert cost.model_calls == 1


# ---------------------------------------------------------------------------
# contextvars propagation & deadline clamping
# ---------------------------------------------------------------------------


def _assert_judge_context(
    observed: list[tuple[float | None, object]],
    *,
    expected_job: str,
    outer_deadline: float,
    clamped: bool = False,
    check_public: bool = False,
) -> None:
    assert len(observed) == 2
    for seen_deadline, seen_job in observed:
        assert seen_deadline is not None
        if clamped:
            assert seen_deadline < outer_deadline
        else:
            assert seen_deadline == outer_deadline
        assert seen_job is not None
        assert seen_job.job == expected_job
        if check_public:
            assert seen_job.public is True


def test_judge_workers_inherit_review_deadline_and_spark_job(monkeypatch):
    """grade_findings, refute_with_outcome, and falsify_with_outcome propagate
    _REVIEW_DEADLINE and _SPARK_JOB into every worker thread."""
    observed: list[tuple[float | None, object]] = []
    lock = threading.Lock()

    def fake_judge(findings, evidence, installation_id, **kwargs):
        with lock:
            observed.append((_REVIEW_DEADLINE.get(), _SPARK_JOB.get()))
        return tuple(FJ(i, True, "ok", 0.95) for i in range(len(findings)))

    _patch_plain_judge(monkeypatch, fake_judge)
    evidence = _make_evidence()
    outer_deadline = time.monotonic() + 300.0
    pr_ctx = {"repo": "quadseven/grug", "pr_number": 42, "repo_private": False}
    expected_job = f"{pr_ctx['repo']}#{pr_ctx['pr_number']}"

    with _spark_job_scope(pr_ctx), _review_deadline(outer_deadline):
        # 2 batches for grade_findings
        many = tuple(_make_finding(i, severity="high") for i in range(judge.JUDGE_BATCH_SIZE + 1))
        judge.grade_findings(
            CodeReviewEvaluation(conclusion="failure", findings=many),
            evidence,
            installation_id=7,
        )
        _assert_judge_context(
            observed,
            expected_job=expected_job,
            outer_deadline=outer_deadline,
            check_public=True,
        )

        # 2 batches for refute_with_outcome
        observed.clear()
        judge.refute_with_outcome(many, evidence, installation_id=7)
        _assert_judge_context(
            observed,
            expected_job=expected_job,
            outer_deadline=outer_deadline,
        )

        # 2 findings for falsify_with_outcome: deadline clamped to earlier of
        # outer_deadline and now + _VERIFIER_BUDGET_SECONDS (30s < 300s).
        observed.clear()
        monkeypatch.setattr(judge, "_VERIFIER_BUDGET_SECONDS", 30.0)
        judge.falsify_with_outcome(many[:2], evidence, installation_id=7)
        _assert_judge_context(
            observed,
            expected_job=expected_job,
            outer_deadline=outer_deadline,
            clamped=True,
        )


def test_falsify_with_outcome_clamps_to_earlier_outer_deadline_and_skips_queued(
    monkeypatch,
):
    """When _REVIEW_DEADLINE is earlier than _VERIFIER_BUDGET_SECONDS, workers
    inherit the outer deadline and queued tasks starting after it return
    unavailable immediately without issuing new HTTP calls."""
    calls: list[str] = []
    lock = threading.Lock()

    def fake_judge(findings, evidence, installation_id, **kwargs):
        with lock:
            calls.append(findings[0]["rule_name"])
        time.sleep(0.15)
        return (FJ(0, True, "ok", 0.95),)

    _patch_plain_judge(monkeypatch, fake_judge)
    monkeypatch.setenv("GRUG_FALSIFIER_MAX_WORKERS", "2")
    monkeypatch.setattr(judge, "_VERIFIER_BUDGET_SECONDS", 120.0)
    findings = tuple(_make_finding(i, severity="high") for i in range(4))

    outer_deadline = time.monotonic() + 0.08
    with _review_deadline(outer_deadline):
        outcome, cost = judge.falsify_with_outcome(
            findings, _make_evidence(), installation_id=7,
        )

    assert len(calls) == 2
    assert cost.model_calls == 2
    assert len(outcome.verdicts) == 2
    assert outcome.unavailable == frozenset({2, 3})


# ---------------------------------------------------------------------------
# Deterministic ordering under out-of-order completion & fail-open
# ---------------------------------------------------------------------------


def test_out_of_order_completion_preserves_deterministic_order_and_fail_open(
    monkeypatch,
):
    """Reverse-delayed workers produce verdicts in exact input index order and
    keep surviving batches/findings when one worker raises."""
    def fake_grade(findings, evidence, installation_id, **kwargs):
        first_line = findings[0]["line"]
        # Batch 0 (line 1) sleeps longest; batch 2 (line 51) finishes first.
        if first_line == 1:
            time.sleep(0.12)
        elif first_line == 26:
            time.sleep(0.06)
            raise RuntimeError("transient batch 1 error")
        return tuple(
            FJ(i, True, f"line-{f['line']}", 0.95)
            for i, f in enumerate(findings)
        )

    _patch_plain_judge(monkeypatch, fake_grade)
    findings = tuple(
        _make_finding(i, severity="high")
        for i in range(judge.JUDGE_BATCH_SIZE * 3)
    )
    evaluation = CodeReviewEvaluation(
        conclusion="failure", findings=findings,
    )

    verdicts = judge.grade_findings(evaluation, _make_evidence(), installation_id=7)
    # Batch 1 failed open; batches 0 and 2 remain in exact input index order.
    expected_indices = list(range(0, 25)) + list(range(50, 75))
    assert [v.finding_index for v in verdicts] == expected_indices

    refute_outcome = judge.refute_with_outcome(
        findings, _make_evidence(), installation_id=7,
    )
    assert [v.finding_index for v in refute_outcome.verdicts] == expected_indices
    assert refute_outcome.unavailable == frozenset(range(25, 50))


def test_falsify_out_of_order_completion_is_deterministic_and_fail_open(monkeypatch):
    """Out-of-order falsify workers reassemble verdicts and unavailable in
    deterministic index order while tolerating per-finding exceptions."""
    def fake_falsify(findings, evidence, installation_id, **kwargs):
        line = findings[0]["line"]
        # Reverse sleep: index 0 finishes last, index 3 finishes first.
        time.sleep((4 - line) * 0.03)
        if line == 2:
            raise RuntimeError("transient verifier error")
        return (FJ(0, True, f"line-{line}", 0.95),)

    _patch_plain_judge(monkeypatch, fake_falsify)
    findings = tuple(_make_finding(i, severity="high") for i in range(4))

    outcome, cost = judge.falsify_with_outcome(
        findings, _make_evidence(), installation_id=7,
    )

    assert [v.finding_index for v in outcome.verdicts] == [0, 2, 3]
    assert [v.reasoning for v in outcome.verdicts] == ["line-1", "line-3", "line-4"]
    assert outcome.unavailable == frozenset({1})
    assert cost.model_calls == 4


# ---------------------------------------------------------------------------
# _review_additional_lineages: concurrency, contextvars, deterministic merge
# ---------------------------------------------------------------------------


def _lineage_inputs():
    hunk = DiffHunk(
        file_path="src/auth/session.py",
        new_start=1,
        new_lines=frozenset({2}),
        body="@@ -1,2 +1,3 @@\n context\n+check = token == expected\n tail\n",
    )
    evidence = assemble_evidence(
        [Hunk("src/auth/session.py", "+check = token == expected")],
        pr_context={
            "repo": "quadseven/grug",
            "pr_number": 9,
            "head_sha": "head123",
            "base_sha": "base123",
            "installation_id": 11,
            "repo_private": False,
        },
        file_contents={
            "src/auth/session.py": "context\ncheck = token == expected\ntail\n",
        },
    )
    owner = "quadseven"
    repo_name = "grug"
    pull_number = 9
    run = SimpleNamespace(
        installation_id=11,
        owner=owner,
        repo_name=repo_name,
        pr_name=f"{owner}/{repo_name}#{pull_number}",
        pull_number=pull_number,
        head_sha="head123",
        timing=SimpleNamespace(started=time.monotonic()),
        cancel_event=None,
    )
    diff = SimpleNamespace(
        hunks=(hunk,),
        repo_config=cr_dispatch.RepoConfig(),
        config_note="base-note",
        unreviewed_paths=(),
    )
    llm_response = LlmReviewResponse(
        kind="reviewed",
        backend_used=Backend.POOLSIDE,
        models_used=("deepseek-v4.1-flash",),
    )
    evaluation = CodeReviewEvaluation(
        conclusion="success",
        findings=(
            Finding(
                file="src/auth/session.py",
                line=1,
                severity="medium",
                rule_name="primary-rule",
                message="primary finding",
                suggestion=None,
            ),
        ),
    )
    return run, diff, evidence, llm_response, evaluation


def _setup_lineage_mocks(
    monkeypatch,
    *,
    q_delay: float,
    s_delay: float,
    q_findings: tuple[LlmFinding, ...],
    s_findings: tuple[LlmFinding, ...],
    q_raises: bool = False,
    s_raises: bool = False,
    observed_ctx: list | None = None,
    in_flight_tracker: dict | None = None,
):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    monkeypatch.setenv("GRUG_SECOND_LINEAGE_REVIEW", "1")
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(
        cr_dispatch,
        "refute_with_outcome",
        lambda *a, **kw: RefuteOutcome((), frozenset()),
    )
    monkeypatch.setattr(cr_dispatch, "submit_evals", lambda *a, **kw: None)
    ledger_rows: list[dict] = []
    monkeypatch.setattr(
        cr_dispatch, "put_second_lineage_rows", lambda rows: ledger_rows.extend(rows),
    )
    lock = threading.Lock()

    def _enter():
        if in_flight_tracker is not None:
            with lock:
                in_flight_tracker["now"] += 1
                in_flight_tracker["max"] = max(
                    in_flight_tracker["max"], in_flight_tracker["now"],
                )

    def _exit():
        if in_flight_tracker is not None:
            with lock:
                in_flight_tracker["now"] -= 1

    def fake_review_diff(evidence, **kwargs):
        _enter()
        try:
            if observed_ctx is not None:
                with lock:
                    observed_ctx.append(("quarantined", _REVIEW_DEADLINE.get(), _SPARK_JOB.get()))
            time.sleep(q_delay)
            if q_raises:
                raise RuntimeError("quarantined boom")
            return LlmReviewResponse(
                kind="reviewed",
                findings=q_findings,
                backend_used=Backend.POOLSIDE,
                models_used=("deepseek-v4.1-flash",),
            )
        finally:
            _exit()

    def fake_second_lineage(evidence, installation_id, primary_models, **kwargs):
        _enter()
        try:
            if observed_ctx is not None:
                with lock:
                    observed_ctx.append(("second", _REVIEW_DEADLINE.get(), _SPARK_JOB.get()))
            time.sleep(s_delay)
            if s_raises:
                raise RuntimeError("second lineage boom")
            return LlmReviewResponse(
                kind="reviewed",
                findings=s_findings,
                backend_used=Backend.SUBSCRIPTION,
                tier_served="subscription",
                model_name="gpt-6-luna",
                models_used=("gpt-6-luna",),
            )
        finally:
            _exit()

    monkeypatch.setattr(cr_dispatch, "review_diff", fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "review_second_lineage", fake_second_lineage)
    return ledger_rows


def _assert_lineage_context(
    observed_ctx: list[tuple[str, float | None, object]],
    *,
    expected_job: str,
    outer_deadline: float,
) -> None:
    assert len(observed_ctx) == 2
    for _name, seen_deadline, seen_job in observed_ctx:
        assert seen_deadline is not None
        assert seen_deadline <= outer_deadline
        assert seen_job is not None
        assert seen_job.job == expected_job


def test_review_additional_lineages_runs_concurrently_and_propagates_context(
    monkeypatch,
):
    """Both eligible lineage passes run concurrently (wall-clock ~max rather
    than sum) and inherit _REVIEW_DEADLINE and _SPARK_JOB."""
    run, diff, evidence, llm_response, evaluation = _lineage_inputs()
    observed_ctx: list = []
    tracker = {"now": 0, "max": 0}
    delay = 0.14
    q_finding = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule="auth-bypass",
        severity="high",
        message="missing auth check",
        category="security",
    )
    s_finding = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule="timing-unsafe-compare",
        severity="high",
        message="token compared with ==",
        category="security",
        origins=(FindingOrigin(backend=Backend.SUBSCRIPTION, model="gpt-6-luna"),),
    )
    ledger_rows = _setup_lineage_mocks(
        monkeypatch,
        q_delay=delay,
        s_delay=delay,
        q_findings=(q_finding,),
        s_findings=(s_finding,),
        observed_ctx=observed_ctx,
        in_flight_tracker=tracker,
    )

    outer_deadline = time.monotonic() + 400.0
    pr_ctx = {"repo": "quadseven/grug", "pr_number": 9, "repo_private": False}
    started = time.monotonic()
    with _spark_job_scope(pr_ctx), _review_deadline(outer_deadline):
        merged_eval, q_gap, config_note = cr_dispatch._review_additional_lineages(
            run, diff, evidence, voice=None, llm_response=llm_response, evaluation=evaluation,
        )
    elapsed = time.monotonic() - started

    assert tracker["max"] == 2
    assert elapsed < delay * 1.8
    assert q_gap == ""
    assert config_note == "base-note"
    assert [f.rule_name for f in merged_eval.findings] == [
        "primary-rule",
        "auth-bypass",
        "timing-unsafe-compare",
    ]
    _assert_lineage_context(
        observed_ctx,
        expected_job=f"{pr_ctx['repo']}#{pr_ctx['pr_number']}",
        outer_deadline=outer_deadline,
    )
    assert any(r["verdict"] == "second-only" and r["class"] == "timing-unsafe-compare" for r in ledger_rows)


def test_review_additional_lineages_merge_order_is_deterministic_regardless_of_completion_order(
    monkeypatch,
):
    """Whether quarantined finishes first or second-lineage finishes first,
    quarantined findings merge first, second-lineage merges second, shared
    fingerprints are never duplicated or counted as second-only, and
    config_note order is identical."""
    shared_rule = "shared-security-bug"
    q_only = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule="quarantined-only",
        severity="high",
        message="q only",
        category="security",
    )
    q_shared = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule=shared_rule,
        severity="high",
        message="found by quarantined",
        category="security",
    )
    s_shared = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule=shared_rule,
        severity="high",
        message="found by second",
        category="security",
        origins=(FindingOrigin(backend=Backend.SUBSCRIPTION, model="gpt-6-luna"),),
    )
    s_only = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule="second-only-bug",
        severity="high",
        message="s only",
        category="security",
        origins=(FindingOrigin(backend=Backend.SUBSCRIPTION, model="gpt-6-luna"),),
    )

    results = []
    for q_delay, s_delay in ((0.12, 0.01), (0.01, 0.12)):
        run, diff, evidence, llm_response, evaluation = _lineage_inputs()
        rows = _setup_lineage_mocks(
            monkeypatch,
            q_delay=q_delay,
            s_delay=s_delay,
            q_findings=(q_only, q_shared),
            s_findings=(s_shared, s_only),
        )
        merged_eval, q_gap, config_note = cr_dispatch._review_additional_lineages(
            run, diff, evidence, voice=None, llm_response=llm_response, evaluation=evaluation,
        )
        second_only_classes = [r["class"] for r in rows if r["verdict"] == "second-only"]
        results.append((
            [(f.rule_name, f.message) for f in merged_eval.findings],
            q_gap,
            config_note,
            second_only_classes,
        ))

    assert results[0] == results[1]
    finding_rules = [rule for rule, _msg in results[0][0]]
    assert finding_rules == [
        "primary-rule",
        "quarantined-only",
        shared_rule,
        "second-only-bug",
    ]
    # Shared fingerprint was already added by quarantined pass, so only
    # second-only-bug is recorded as second-only.
    assert results[0][3] == ["second-only-bug"]


def test_review_additional_lineages_skips_thread_pool_when_only_one_pass_eligible(
    monkeypatch,
):
    """When only one lineage pass is enabled, no ThreadPoolExecutor is created."""
    run, diff, evidence, llm_response, evaluation = _lineage_inputs()
    _setup_lineage_mocks(
        monkeypatch, q_delay=0.0, s_delay=0.0, q_findings=(), s_findings=(),
    )
    monkeypatch.delenv("GRUG_SECOND_LINEAGE_REVIEW", raising=False)

    def forbid_pool(*args, **kwargs):
        raise AssertionError("ThreadPoolExecutor should not be created for 1 pass")

    monkeypatch.setattr(cr_dispatch, "ThreadPoolExecutor", forbid_pool)
    merged_eval, q_gap, config_note = cr_dispatch._review_additional_lineages(
        run, diff, evidence, voice=None, llm_response=llm_response, evaluation=evaluation,
    )
    assert q_gap == ""
    assert config_note == "base-note"
    assert len(merged_eval.findings) == 1


def test_review_additional_lineages_fail_open_when_one_pass_raises(monkeypatch):
    """If quarantined pass raises while running concurrently, second-lineage
    findings still merge and quarantine gap note is recorded in order."""
    run, diff, evidence, llm_response, evaluation = _lineage_inputs()
    s_finding = LlmFinding(
        path="src/auth/session.py",
        line=2,
        rule="second-only-bug",
        severity="high",
        message="s only",
        category="security",
        origins=(FindingOrigin(backend=Backend.SUBSCRIPTION, model="gpt-6-luna"),),
    )
    _setup_lineage_mocks(
        monkeypatch,
        q_delay=0.02,
        s_delay=0.02,
        q_findings=(),
        s_findings=(s_finding,),
        q_raises=True,
    )

    merged_eval, q_gap, config_note = cr_dispatch._review_additional_lineages(
        run, diff, evidence, voice=None, llm_response=llm_response, evaluation=evaluation,
    )

    assert q_gap != ""
    assert q_gap in config_note
    assert [f.rule_name for f in merged_eval.findings] == [
        "primary-rule",
        "second-only-bug",
    ]
