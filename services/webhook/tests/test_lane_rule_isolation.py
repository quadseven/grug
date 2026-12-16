"""One deterministic lane-work rule raising must not abort the others (#1834).

Seen live: the sanitiser rule raised on a replacement literal with an
escape, the dispatcher swallowed the error for the whole pass, and every
other deterministic rule was skipped while the pass still read clear.
"""

from __future__ import annotations

import logging

import pytest
from personas.code_reviewer import dispatch, lane_work
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

_DIFF = (
    "diff --git a/notes.md b/notes.md\nnew file mode 100644\n"
    "index 0000000..1111111\n--- /dev/null\n+++ b/notes.md\n"
    "@@ -0,0 +1,1 @@\n+hello\n"
)


def _call(failed=None):
    return lane_work.lane_work_findings(
        diff_text=_DIFF, hunks=parse_diff(_DIFF), file_contents={},
        base_line_counts={}, boxes=(), pr_title="Notes", pr_body="", failed=failed,
    )


def _finding(rule: str) -> Finding:
    return Finding(
        file="notes.md", line=1, severity="medium", rule_name=rule,
        message="m", suggestion=None, effort="quick-win",
    )


def _boom(*_args, **_kwargs):
    raise ValueError("bad escape")


def test_a_rule_that_raises_does_not_stop_the_rules_after_it(monkeypatch):
    monkeypatch.setattr(lane_work, "scan_sanitizers", _boom)
    monkeypatch.setattr(
        lane_work, "scan_fabricated_results", lambda *_a, **_k: [_finding("after-the-failure")],
    )
    failed: list[tuple[str, str]] = []
    found = _call(failed)
    assert [f.rule_name for f in found] == ["after-the-failure"]
    assert failed == [("sanitizers", "ValueError")]


def test_a_failed_rule_is_logged_once_by_name_and_kind(monkeypatch, caplog):
    monkeypatch.setattr(lane_work, "scan_sanitizers", _boom)
    with caplog.at_level(logging.WARNING):
        _call()
    records = [r for r in caplog.records if r.getMessage() == "lane_work_rule_failed"]
    assert len(records) == 1
    assert records[0].rule == "sanitizers"
    assert records[0].kind == "ValueError"


def test_a_generator_rule_that_raises_midway_is_isolated(monkeypatch):
    def lazy(*_a, **_k):
        yield _finding("first")
        raise RuntimeError("late")

    monkeypatch.setattr(lane_work, "scan_wrong_target", lazy)
    failed: list[tuple[str, str]] = []
    _call(failed)
    assert failed == [("wrong-target", "RuntimeError")]


def test_a_pass_with_no_failure_reports_none():
    failed: list[tuple[str, str]] = []
    _call(failed)
    assert failed == []


def test_the_summary_names_a_rule_that_could_not_run(monkeypatch):
    monkeypatch.setattr(lane_work, "scan_sanitizers", _boom)
    skipped: list[tuple[str, str]] = []
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")
    dispatch._merge_lane_work(
        evaluation, parse_diff(_DIFF), _DIFF, {}, {}, {}, correctness_only=False,
        skipped=skipped,
    )
    note = dispatch._analyzer_skip_note(skipped)
    assert "lane-work:sanitizers (ValueError)" in note
    assert "without them" in note


def test_a_rule_that_does_not_fail_adds_no_summary_note():
    skipped: list[tuple[str, str]] = []
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")
    dispatch._merge_lane_work(
        evaluation, parse_diff(_DIFF), _DIFF, {}, {}, {}, correctness_only=False,
        skipped=skipped,
    )
    assert skipped == []
    assert dispatch._analyzer_skip_note(skipped) == ""


# --- grug#2156: which whole-PR rules a pass may count as re-measured -------
#
# Carry-forward drops an earlier criteria-coverage or unbacked-claim thread
# only when this pass ran that rule cleanly over a complete read: the
# current PR body, every linked ticket, and at least one criterion in scope.

_ISSUE_BODY = "## Acceptance criteria\n\n- [ ] The rule cites #4242 as the measured example.\n"
_PR_BODY = "Closes #5\n\nAdds the rule."
_BOTH = frozenset({"criteria-coverage", "unbacked-claims"})


def _linked_context() -> str:
    from personas.code_reviewer.linked_issue import build_linked_issue_context

    block = build_linked_issue_context(_PR_BODY, fetch_issue=lambda n: _ISSUE_BODY)
    assert block
    return block


def _measured(pr_context: dict, **kw) -> frozenset[str]:
    dispatch._merge_lane_work(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        parse_diff(_DIFF), _DIFF, {}, {}, pr_context, correctness_only=False, **kw,
    )
    return pr_context["lane_work_measured"]


def _with_criteria() -> dict:
    return {"body": _PR_BODY, "linked_issue_context": _linked_context()}


@pytest.mark.parametrize(("broken", "measured"), [
    (None, _BOTH),
    ("scan_criteria_coverage", {"unbacked-claims"}),
    ("scan_unbacked_claims", {"criteria-coverage"}),
])
def test_a_complete_pass_records_the_rules_it_ran_cleanly(monkeypatch, broken, measured):
    if broken:
        monkeypatch.setattr(lane_work, broken, _boom)
    assert _measured(_with_criteria(), inputs_complete=True) == frozenset(measured)


def test_an_incomplete_read_records_no_rule():
    assert _measured(_with_criteria(), inputs_complete=False) == frozenset()
    # The default is the fail-closed one.
    assert _measured(_with_criteria()) == frozenset()


def test_a_pass_with_no_criterion_in_scope_records_no_rule():
    # The earlier thread names a criterion; a pass with none cannot judge it.
    assert _measured({"body": "Adds the rule."}, inputs_complete=True) == frozenset()


def _pass_context(monkeypatch, *, fetch_issue, pr_details):
    """`_merge_lane_work_for_pass` on a re-review, with the reads stubbed."""
    monkeypatch.setattr(dispatch, "_fetch_pr_title_and_body", lambda *a: pr_details)
    monkeypatch.setattr(dispatch, "build_issue_details_fetcher", lambda **kw: fetch_issue)
    monkeypatch.setattr(dispatch, "build_merged_siblings_fetcher", lambda **kw: None)
    monkeypatch.setattr(dispatch, "_note_engine_private", lambda *a, **kw: None)
    pr_context: dict = {
        "repo": "o/r", "pr_number": 7, "installation_id": 1, "body": _PR_BODY,
        # A criteria block left from the first pass: it must not count.
        "linked_issue_context": _linked_context(),
    }
    dispatch._merge_lane_work_for_pass(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        dispatch._LaneWorkInputs(_DIFF, parse_diff(_DIFF), {}, {}),
        pr_context, living_range="", base_sha="b", correctness_only=False,
        action="rerun",
    )
    return pr_context


def _unmet_thread():
    from personas.code_reviewer import carry_forward as cf
    from personas.code_reviewer.dedup import rule_marker

    body = (
        "🔥 high | _general_ | `intent-mismatch` | 🪨 heavy lift | `SKILL.md:3` | "
        'No hunk in this diff can satisfy #5 criterion 1 "The rule cites #4242 '
        'as the measured example.".\n\n' + rule_marker("intent-mismatch")
    )
    thread = {
        "id": "T1", "isResolved": False, "isOutdated": False,
        "comments": {"totalCount": 1, "nodes": [{
            "id": "C1", "databaseId": 1, "isMinimized": False, "url": "u",
            "author": {"login": "grug-tribe"}, "path": "SKILL.md", "line": 3,
            "originalLine": 3, "originalCommit": {"oid": "c0ffee"}, "body": body,
        }]},
    }
    return cf, thread


def _boom_fetch(number):
    raise RuntimeError("issue read failed")


def test_a_degraded_linked_issue_fetch_keeps_the_carried_finding_open(monkeypatch):
    ctx = _pass_context(
        monkeypatch, fetch_issue=_boom_fetch, pr_details=("t", _PR_BODY, []),
    )
    assert ctx["lane_work_measured"] == frozenset()
    cf, thread = _unmet_thread()
    carried = cf.select_carried([thread], (), remeasured=ctx["lane_work_measured"])
    assert [c.rule for c in carried] == ["intent-mismatch"]


def test_an_unread_pr_body_keeps_the_carried_finding_open(monkeypatch):
    ctx = _pass_context(monkeypatch, fetch_issue=lambda n: _ISSUE_BODY, pr_details=None)
    assert ctx["lane_work_measured"] == frozenset()


def test_a_clean_fetch_with_the_evidence_present_clears_it(monkeypatch):
    ctx = _pass_context(
        monkeypatch, fetch_issue=lambda n: _ISSUE_BODY, pr_details=("t", _PR_BODY, []),
    )
    assert ctx["lane_work_measured"] == _BOTH
    cf, thread = _unmet_thread()
    assert cf.select_carried([thread], (), remeasured=ctx["lane_work_measured"]) == ()
