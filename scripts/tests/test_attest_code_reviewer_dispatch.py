"""The dispatch attester follows the staged Elder review pass (#725)."""

import ast
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[2]
ATTESTER = REPO / "infra/scripts/attest_code_reviewer_dispatch.py"
DISPATCH = REPO / "services/_shared/personas/code_reviewer/dispatch.py"
CHECK_DISPATCH = runpy.run_path(str(ATTESTER))["_check_dispatch"]


def _failures(source: str) -> list[str]:
    return CHECK_DISPATCH(ast.parse(source), DISPATCH)


def test_dispatch_attestation_accepts_the_staged_pass():
    assert _failures(DISPATCH.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("original", "replacement", "expected"),
    [
        (
            '    mode: ReviewMode = "blocking" if blocking else "advisory"',
            '    mode: ReviewMode = "advisory"',
            "mode` not derived",
        ),
        ("blocking=blocking, mode=mode, cancel_event", "blocking=blocking, mode=\"advisory\", cancel_event", "derived `mode`"),
        ("evaluation, mode=run.mode, degraded_fails_closed=True,", 'evaluation, mode="advisory", degraded_fails_closed=True,', "non-`run.mode`"),
        ("evaluation, mode=run.mode, degraded_fails_closed=True,", "evaluation, mode=run.mode, degraded_fails_closed=False,", "degraded_fails_closed=True"),
        ("conclusion=plan.conclusion,\n        title=plan.title,", 'conclusion="success",\n        title=plan.title,', "CheckRunResult(conclusion=)"),
        ("        event=plan.event,\n", '        event="COMMENT",\n', "FinishedPass(event=)"),
        (
            "        return _PostedCheck(failed=True, rejected=rejected)",
            "        return _PostedCheck()",
            "check-run except",
        ),
        (
            "        return _PostedReview(\n"
            "            response=recovered,\n"
            "            failed=failed,\n"
            "            rejected=rejected,\n"
            "            comments_dropped=comments_dropped,\n"
            "            posted_body=marked_result.body if recovered is not None else \"\",\n"
            "        )",
            "        return _PostedReview()",
            "review except",
        ),
        ("        review_publish_failed=review.failed,\n", "", "review_publish_failed"),
        ("    check = _post_tier1_check(run, plan)\n", "", "never calls `_post_tier1_check`"),
        ("return _review_pass(", "return _other_pass(", "return _review_pass"),
        (
            "    finally:\n        _withdraw_other_commit_approvals(payload)\n",
            "    finally:\n        pass\n",
            "finally withdraws",
        ),
        ("payload, blocking=blocking, cancel_event=cancel_event,\n            rerun_pending", "payload, blocking=False, cancel_event=cancel_event,\n            rerun_pending", "forward blocking"),
    ],
)
def test_dispatch_attestation_rejects_a_broken_stage(original, replacement, expected):
    source = DISPATCH.read_text(encoding="utf-8")
    assert source.count(original) == 1, original
    failures = _failures(source.replace(original, replacement))
    assert failures, "mutation was not detected"
    assert any(expected in failure for failure in failures), failures


def test_the_funcdef_index_is_reused_and_a_broken_copy_still_fails():
    """Function lookups share one name index per tree: a second check of the
    same tree walks less than the first, and a freshly parsed broken copy is
    still rejected. The mutation and its expected failure text are the
    `return _review_pass` case of the parametrized list above, whose source
    is the staged-pass contract the attester documents."""
    source = DISPATCH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    real_walk = ast.walk
    calls = []

    def counting_walk(node):
        calls.append(1)
        return real_walk(node)

    with patch.object(ast, "walk", counting_walk):
        assert CHECK_DISPATCH(tree, DISPATCH) == []
        first = len(calls)
        assert CHECK_DISPATCH(tree, DISPATCH) == []
        second = len(calls) - first
    assert second < first, (first, second)
    broken = ast.parse(source.replace("return _review_pass(", "return _other_pass("))
    failures = CHECK_DISPATCH(broken, DISPATCH)
    assert any("return _review_pass" in failure for failure in failures), failures
