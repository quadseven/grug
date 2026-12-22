"""#2016: a linked criterion an earlier merged PR delivered is met.

The rule under test, from the ticket: a criterion counts as already met when
its box is ticked AND its `Done:` mark cites a merged pull request of the same
repository other than the one under review. Anything short of that keeps the
finding. Each case runs the path a review runs: the ticket body and the merged
pull requests in, the lane-work findings out.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "services" / "_shared"))  # noqa: E402

from personas.code_reviewer.diff_parser import parse_diff  # noqa: E402
from personas.code_reviewer.lane_work import lane_work_findings  # noqa: E402
from personas.code_reviewer.linked_issue import (  # noqa: E402
    build_linked_issue_context,
    rendered_criteria_with_state,
)
from personas.tpm.sibling_evidence import SiblingPr  # noqa: E402

_RUNTIME = "The picker no longer skips a ticket under a stopped state label."
# Its body shares no words with the criterion, so only the mark can prove it.
_MERGED = SiblingPr(5, "Refs #9", "abc1234def5678900000000000000000000000ff")

# The ticket's shape: one prose brief and one test file change, nothing that runs.
_DOCS_AND_TESTS_DIFF = """\
diff --git a/briefs/CLOSER.md b/briefs/CLOSER.md
--- a/briefs/CLOSER.md
+++ b/briefs/CLOSER.md
@@ -1,2 +1,2 @@
 # Closer
-Skip every state label.
+Skip only the label that waits for a person.
diff --git a/tests/test_picker.py b/tests/test_picker.py
--- a/tests/test_picker.py
+++ b/tests/test_picker.py
@@ -1,1 +1,4 @@
 from picker import pick
+
+def test_picker_takes_a_ticket_under_a_stopped_label():
+    assert pick(["stopped"]) == ["stopped"]
"""


def _mismatches(first_criterion: str, *, fetch_siblings) -> list[str]:
    """Messages of the `intent-mismatch` findings on the docs-and-tests diff,
    for a ticket whose other criteria that diff satisfies."""
    ticket = (
        f"## Acceptance criteria\n- {first_criterion}\n"
        "- [x] The `briefs/CLOSER.md` clause names the label that waits for a person.\n"
        "- [x] A regression test covers the picker.\n"
    )
    pr_body = "Closes #9"
    block = build_linked_issue_context(
        pr_body, fetch_issue=lambda _n: ticket, owner="owner", repo="name",
        fetch_siblings=fetch_siblings,
    )
    assert block and _RUNTIME in block
    findings = lane_work_findings(
        diff_text=_DOCS_AND_TESTS_DIFF, hunks=parse_diff(_DOCS_AND_TESTS_DIFF),
        file_contents={}, base_line_counts={},
        boxes=rendered_criteria_with_state(block),
        pr_title="Match the closer brief to the picker", pr_body=pr_body,
    )
    return [f.message for f in findings if f.rule_name == "intent-mismatch"]


@pytest.mark.parametrize("mark", [
    "Done: #5",
    "done: #5 (abc1234de); the picker reads the new list.",
    "Done: abc1234de",
    # The mark sits past the length a criterion is cut to for the review.
    "A long explanation of the change. " * 12 + "Done: #5",
])
def test_ticked_criterion_citing_another_merged_pr_raises_nothing(mark: str) -> None:
    assert _mismatches(
        f"[x] {_RUNTIME} {mark}", fetch_siblings=lambda _n: (_MERGED,),
    ) == []


@pytest.mark.parametrize("criterion", [
    f"[ ] {_RUNTIME}",
    f"[ ] {_RUNTIME} Done: #5",
    f"{_RUNTIME} Done: #5",
    f"[x] {_RUNTIME}",
    f"[x] {_RUNTIME} See #5",
    # Not a merged pull request of this repository that links the ticket: the
    # read leaves out open ones, other repositories and the one under review.
    f"[x] {_RUNTIME} Done: #6",
    f"[x] {_RUNTIME} Done: #55",
    f"[x] {_RUNTIME} Done: pull 5 of another repository",
    f"[x] {_RUNTIME} Done: 0123456789",
    # One unproven mark leaves part of the criterion undelivered.
    f"[x] {_RUNTIME} Done: #5 for the list. Done: #6 for the picker.",
    f"[x] {_RUNTIME} Done: #5 for the list. Done: by hand for the picker.",
])
def test_criterion_without_a_proven_mark_keeps_the_finding(criterion: str) -> None:
    found = _mismatches(criterion, fetch_siblings=lambda _n: (_MERGED,))
    assert len(found) == 1
    assert "#9 criterion 1" in found[0]


def _failed_read(_number: int):
    raise RuntimeError("the read failed")


@pytest.mark.parametrize("fetch_siblings", [_failed_read, lambda _n: (), None])
def test_mark_that_cannot_be_read_keeps_the_finding(fetch_siblings) -> None:
    assert len(_mismatches(
        f"[x] {_RUNTIME} Done: #5", fetch_siblings=fetch_siblings,
    )) == 1
