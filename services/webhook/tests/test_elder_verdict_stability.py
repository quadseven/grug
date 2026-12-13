"""grug#2160: one head, one verdict, and a block that says why.

A private pull request's head was approved and then blocked with no push in
between, and each block read "changes requested · 0 finding(s)". These pin
the three parts of the fix that are pure: the review body names every
blocking reason, the PR-level reviewability planner gives one answer per
diff, and the `weakened-test` rule's severity does not move when the box
the pull request claims is ticked.
"""
from __future__ import annotations

from personas.code_reviewer.dedup import finding_key
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.lane_work import lane_work_findings
from personas.code_reviewer.markings import build_review_result
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from review_pipeline import ReviewabilityConcern, ReviewCoverage, plan_review
from reviewability import assess_reviewability

_HEAD = "abcd1234efgh5678"


def _finding(line=1, severity="high", rule="weakened-test") -> Finding:
    return Finding(
        file="tests/test_engine.py", line=line, severity=severity,  # type: ignore[arg-type]
        rule_name=rule, message="this diff deletes 2 tests it does not add back.",
        suggestion=None,
    )


def _block(evaluation: CodeReviewEvaluation, prior=frozenset()) -> str:
    review, _ = build_review_result(
        evaluation, head_sha=_HEAD, event="REQUEST_CHANGES",
        posts_verdict=True, prior_keys=prior,
    )
    assert review is not None and review.event == "REQUEST_CHANGES"
    return review.body


def test_a_block_whose_finding_is_already_posted_names_it():
    """The incident's body: the blocking finding was posted inline on this
    head by an earlier run, so this run posted no inline comment, and the
    body said 0 findings and nothing else."""
    finding = _finding()
    body = _block(
        CodeReviewEvaluation(findings=(finding,), conclusion="failure"),
        prior=frozenset({finding_key("tests/test_engine.py", 1, "weakened-test")}),
    )
    assert "0 finding(s)" not in body
    assert "1 finding(s)" in body
    assert "`weakened-test` at `tests/test_engine.py:1`" in body


def test_a_block_by_the_pr_level_gate_alone_names_the_gate():
    concern = ReviewabilityConcern(
        kind="cross-cohort-proof", message="split the pull request",
        paths=("src/a.py", "tests/test_a.py"),
    )
    evaluation = CodeReviewEvaluation(
        findings=(), conclusion="failure", reviewability_blocking=True,
        coverage=ReviewCoverage(
            total_cohorts=2, completed_cohorts=2, failed_cohorts=(),
            cohort_labels=("a", "b"), concerns=(concern,),
        ),
    )
    body = _block(evaluation)
    assert "reviewability gate (`cross-cohort-proof`)" in body
    assert "0 finding(s)" in body  # no finding, and the gate is named


def test_an_inline_block_lists_nothing_twice():
    """A finding posted inline in this review is in the table already."""
    finding = _finding(line=2)
    review, _ = build_review_result(
        CodeReviewEvaluation(findings=(finding,), conclusion="failure"),
        head_sha=_HEAD, event="REQUEST_CHANGES", posts_verdict=True,
    )
    assert review is not None
    assert "1 finding(s)" in review.body
    assert "does not post inline again" not in review.body


def test_an_approval_carries_no_blocking_paragraph():
    review, _ = build_review_result(
        CodeReviewEvaluation(findings=(_finding(severity="medium"),), conclusion="success"),
        head_sha=_HEAD, event="APPROVE", posts_verdict=True,
        prior_keys=frozenset({finding_key("tests/test_engine.py", 1, "weakened-test")}),
    )
    assert review is not None
    assert "Changes requested" not in review.body


# --- the PR-level gate is deterministic -------------------------------------


def _diff(files: dict[str, int]) -> str:
    """A unified diff adding `n` lines to each file."""
    parts = []
    for path, n in files.items():
        added = "".join(f"+line {i} of {path}\n" for i in range(n))
        parts.append(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -0,0 +1,{n} @@\n{added}"
        )
    return "".join(parts)


def test_the_reviewability_planner_gives_one_answer_per_diff():
    """Run it twice on the same input: same cohorts, same concerns, same
    decision. Nineteen files over the path cap split one area into parts,
    the shape that raised `cross-cohort-proof` on the incident's head."""
    files = {f"production/fleet/bin/alpha_{i}.py": 40 for i in range(10)}
    files |= {f"production/fleet/tests/test_beta_{i}.py": 30 for i in range(9)}
    hunks = parse_diff(_diff(files))

    def once():
        plan = plan_review(hunks_for_plan(hunks), max_cohorts=8)
        assessment = assess_reviewability(hunks_for_plan(hunks), policy="block")
        return (
            [c.label for c in plan.cohorts],
            [(c.kind, c.paths) for c in plan.concerns],
            assessment.decision,
        )

    first, second = once(), once()
    assert first == second
    assert "cross-cohort-proof" in [kind for kind, _ in first[1]]


def hunks_for_plan(hunks):
    from llm_client import Hunk

    return [Hunk(h.file_path, h.body) for h in hunks]


# --- ticking a claimed box does not move the weakened-test verdict ----------

_TEST_DIFF = """diff --git a/tests/test_engine.py b/tests/test_engine.py
--- a/tests/test_engine.py
+++ b/tests/test_engine.py
@@ -1,9 +1,3 @@
 import engine
-def test_old_grant_is_listed_last():
-    assert engine.drivers()[-1] == "old"
-    assert engine.cap("old") == 1
-def test_no_other_lead_uses_the_old_grant():
-    assert "old" not in engine.others()
-    assert engine.count("old") == 0
 def test_kept():
     assert engine.ok()
"""

_CLAIMED = (
    "The tests `test_old_grant_is_listed_last` and "
    "`test_no_other_lead_uses_the_old_grant` are replaced by tests of the new rule."
)


def _weakened(state: str) -> list[tuple[str, str]]:
    findings = lane_work_findings(
        diff_text=_TEST_DIFF, hunks=parse_diff(_TEST_DIFF), file_contents={},
        base_line_counts={}, boxes=[(6, 1, state, _CLAIMED)],
        pr_title="engine: drivers move to the new plan (Refs #6)",
        pr_body=f"Refs #6\n\n- [x] {_CLAIMED}",
    )
    return [(f.rule_name, f.severity) for f in findings if f.rule_name == "weakened-test"]


def test_the_weakened_test_verdict_holds_when_the_claimed_box_is_ticked():
    """The ticket named both deleted tests. Before the fix the open box
    excused them and the ticked box (at merge) did not, so one head read
    medium and then high."""
    open_box = _weakened("open")
    assert open_box == _weakened("ticked")
    assert open_box == _weakened("open")  # and twice on the same input
    assert open_box == [("weakened-test", "medium")]  # main gave high once ticked


def test_a_box_another_pr_delivered_still_does_not_excuse():
    """A box a merged PR delivered is out of scope (grug#1530): its words
    do not excuse this diff's deletions."""
    assert _weakened("delivered") == [("weakened-test", "high")]
