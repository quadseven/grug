"""The shared review-publish seam (#1185): one derivation of "did it degrade /
did publish fail" for the check-run, the persona result and the activity feed.

Guard, Smasher and Elder all import from `personas.review_publish`; no
persona reaches into another persona's underscore-private names.
"""
from __future__ import annotations

import ast
import pathlib

import pytest
from personas import review_publish as rp
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

_PERSONAS = pathlib.Path(rp.__file__).parent


def _eval(conclusion="success", degraded_reason=None, findings=()):
    return CodeReviewEvaluation(
        findings=findings, conclusion=conclusion, degraded_reason=degraded_reason,
    )


def test_public_surface_is_explicit():
    assert set(rp.__all__) >= {
        "PublishOutcome", "plan_publish", "fetch_pr_diff", "fetch_file_contents",
        "prior_finding_keys", "ReviewMode", "PersonaResultStr",
    }
    assert all(not name.startswith("_") for name in rp.__all__)
    assert all(hasattr(rp, name) for name in rp.__all__)


@pytest.mark.parametrize("mode,fails_closed,reason,want", [
    ("blocking", False, "all_failed", ("neutral", "COMMENT")),
    ("blocking", True, "all_failed", ("failure", "COMMENT")),
    ("advisory", True, "all_failed", ("neutral", "COMMENT")),
    ("blocking", True, "no_diff", ("neutral", "COMMENT")),
])
def test_plan_publish_gate(mode, fails_closed, reason, want):
    plan = rp.plan_publish(
        _eval("neutral", reason), mode=mode, degraded_fails_closed=fails_closed,
    )
    assert (plan.conclusion, plan.event) == want


def test_plan_publish_blocking_failure_requests_changes():
    finding = Finding(
        file="a.py", line=1, severity="high", rule_name="null-deref",
        message="the pointer is unchecked", suggestion=None,
    )
    plan = rp.plan_publish(_eval("failure", findings=(finding,)), mode="blocking")
    assert (plan.conclusion, plan.event) == ("failure", "REQUEST_CHANGES")
    assert rp.plan_publish(_eval("failure"), mode="advisory").conclusion == "neutral"


def test_empty_finding_list_does_not_request_changes():
    """grug#2144: a blocking verdict with nothing published is a comment.

    The check may still fail. The review does not request changes, and it
    does not approve, so a failed review cannot open the merge gate."""
    empty = _eval("failure")
    plan = rp.plan_publish(empty, mode="blocking")
    assert (plan.conclusion, plan.event) == ("failure", "COMMENT")
    assert rp.verdict_event(empty, conclusion="failure") == "COMMENT"


def test_a_vouched_neutral_run_with_no_findings_is_not_an_approval():
    """grug#2144: an empty neutral evaluation is not a clean pass.

    A neutral conclusion vouches for nothing, so the review stays a comment.
    A vouched success whose check did not fail is the approval.
    """
    neutral = _eval("neutral")
    assert rp.verdict_event(
        neutral, conclusion="neutral", vouched=True, carried_blocking=False,
    ) == "COMMENT"


def test_unsettled_outcome_reads_the_evaluation_verdict():
    assert rp.plan_publish(_eval("success"), mode="advisory").result == "pass"
    assert rp.plan_publish(_eval("failure"), mode="advisory").result == "fail"
    assert rp.plan_publish(
        _eval("neutral", "all_failed"), mode="advisory",
    ).result == "skipped"


def test_publish_failure_outranks_everything_and_feeds_the_activity_row():
    plan = rp.plan_publish(_eval("neutral", "all_failed"), mode="advisory")
    check_down = plan.settled(check_publish_failed=True)
    assert check_down.result == "publish_failed"
    # The eval's own degradation keeps its label; a clean eval whose check
    # never landed is recorded as a publish failure, never a fake verdict.
    assert check_down.feed_degraded_reason == "all_failed"
    clean_down = rp.plan_publish(_eval(), mode="advisory").settled(
        check_publish_failed=True,
    )
    assert clean_down.feed_degraded_reason == "check_publish_failed"
    assert rp.plan_publish(_eval(), mode="advisory").feed_degraded_reason is None


def test_review_publish_failure_is_publish_failed_but_not_a_feed_error():
    plan = rp.plan_publish(_eval(), mode="advisory").settled(review_publish_failed=True)
    assert plan.result == "publish_failed"
    assert plan.feed_degraded_reason is None


def test_rejected_review_ranks_below_publish_failure_and_degradation():
    clean = rp.plan_publish(_eval(), mode="advisory")
    assert clean.settled(review_publish_rejected=True).result == "review_rejected"
    assert clean.settled(
        review_publish_rejected=True, review_publish_failed=True,
    ).result == "publish_failed"
    degraded = rp.plan_publish(_eval("neutral", "all_failed"), mode="advisory")
    assert degraded.settled(review_publish_rejected=True).result == "skipped"


def test_no_module_imports_a_private_name_from_the_code_reviewer_dispatch():
    """The cross-persona seam is `review_publish`; Elder's dispatch module is
    not a library for Guard and Smasher (the ticket's grep-clean criterion)."""
    offenders = []
    for path in _PERSONAS.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "personas.code_reviewer.dispatch"
            ):
                offenders += [
                    f"{path.name}: {a.name}" for a in node.names
                    if a.name.startswith("_")
                ]
    assert offenders == []


def test_no_persona_imports_a_private_name_from_another_persona():
    """The issue's first criterion in full (#511): a persona may share code
    with another persona only through public names, so a rename inside one
    persona cannot silently break another."""
    offenders = []
    for path in _PERSONAS.rglob("*.py"):
        rel = path.relative_to(_PERSONAS).parts
        own = rel[0] if len(rel) > 1 else None
        for node in ast.walk(ast.parse(path.read_text())):
            if not (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("personas.")
            ):
                continue
            other = node.module.split(".")[1]
            if other == own:
                continue
            offenders += [
                f"{'/'.join(rel)}: {node.module}.{a.name}"
                for a in node.names if a.name.startswith("_")
            ]
    assert offenders == []


def test_fetch_pr_diff_from_files_synthesizes_unified_diff_and_tracks_omissions(
    monkeypatch,
):
    """fetch_pr_diff_from_files must synthesize parse_diff-compatible unified diff
    blocks for added, modified, renamed, and deleted files, record patchless
    entries as omitted, and stop at 5 pages (500 files) with truncated=True."""
    import httpx
    from personas.code_reviewer.diff_parser import parse_diff

    pages: dict[int, list[dict]] = {
        1: [
            {
                "filename": "src/added.py",
                "status": "added",
                "patch": "@@ -0,0 +1,2 @@\n+x = 1\n+y = 2",
            },
            {
                "filename": "src/mod.py",
                "status": "modified",
                "patch": "@@ -1,2 +1,2 @@\n-old = 1\n+new = 2\n keep = 3",
            },
            {
                "filename": "src/new_name.py",
                "previous_filename": "src/old_name.py",
                "status": "renamed",
                "patch": "@@ -1,1 +1,2 @@\n a = 1\n+b = 2",
            },
            {
                "filename": "src/deleted.py",
                "status": "removed",
                "patch": "@@ -1,2 +0,0 @@\n-gone = 1\n-also_gone = 2",
            },
            {
                "filename": "assets/logo.png",
                "status": "added",
            },
        ],
    }

    def fake_get_single(url: str, *, params=None, **_kw):
        page = (params or {}).get("page", 1)
        return httpx.Response(
            200,
            json=pages.get(page, []),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(rp.httpx, "get", fake_get_single)
    diff_text, omitted, truncated = rp.fetch_pr_diff_from_files("tok", "o", "r", 9)

    assert truncated is False
    assert omitted == ("assets/logo.png",)
    assert "diff --git a/src/added.py b/src/added.py\n" in diff_text
    assert "new file mode 100644\n--- /dev/null\n+++ b/src/added.py\n" in diff_text
    assert "diff --git a/src/old_name.py b/src/new_name.py\n" in diff_text
    assert "rename from src/old_name.py\nrename to src/new_name.py\n" in diff_text
    assert "deleted file mode 100644\n--- a/src/deleted.py\n+++ /dev/null\n" in diff_text

    hunks = parse_diff(diff_text)
    assert [h.file_path for h in hunks] == [
        "src/added.py", "src/mod.py", "src/new_name.py",
    ]

    # Verify 5-page cap (5 x 100 = 500 files) sets truncated=True and stops at page 5.
    seen_pages: list[int] = []

    def fake_get_capped(url: str, *, params=None, **_kw):
        page = (params or {}).get("page", 1)
        seen_pages.append(page)
        batch = [
            {
                "filename": f"pkg/f_{page}_{idx}.py",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n a = 1\n+b = 2",
            }
            for idx in range(100)
        ]
        return httpx.Response(200, json=batch, request=httpx.Request("GET", url))

    monkeypatch.setattr(rp.httpx, "get", fake_get_capped)
    capped_diff, capped_omitted, capped_truncated = rp.fetch_pr_diff_from_files(
        "tok", "o", "r", 9,
    )
    assert seen_pages == [1, 2, 3, 4, 5]
    assert capped_truncated is True
    assert capped_omitted == ()
    assert len(parse_diff(capped_diff)) == 500

