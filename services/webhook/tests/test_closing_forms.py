"""Every form of a closing line that GitHub knows reads the same."""
from __future__ import annotations

from personas.code_reviewer.finding_funnel import filter_intent_mismatches
from personas.code_reviewer.intent_filter import scope_intent_mismatch_to_claimed_boxes
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.tpm.dor_checks import check_linked_issue_completeness

_REPO = "myorg/myrepo"
_CRITERION = "encrypt user passwords with Argon2 before storing"
_LINKED_CTX = (
    "### LINKED ISSUE ACCEPTANCE CRITERIA\n"
    f"#42 criterion 1 [open]: {_CRITERION}\n"
)


def _blocking_intent_eval() -> CodeReviewEvaluation:
    finding = Finding(
        file="src/auth.py",
        line=12,
        severity="high",
        rule_name="intent-mismatch",
        message=(
            f'The PR says "Implemented auth update" while #42 criterion 1 asks to '
            f'"{_CRITERION}", which is missing from the diff.'
        ),
        suggestion=None,
    )
    return CodeReviewEvaluation(findings=(finding,), conclusion="failure")


def test_colon_closing_keyword_keeps_blocking_intent_mismatch_and_runs_completeness():
    body = "Closes: #42\n\nImplemented auth update."
    ev = filter_intent_mismatches(
        _blocking_intent_eval(),
        pr_context={
            "repo": _REPO,
            "body": body,
            "linked_issue_context": _LINKED_CTX,
        },
    )
    assert ev.conclusion == "failure"
    assert len(ev.findings) == 1
    assert ev.findings[0].severity == "high"

    issue_body = f"## Acceptance criteria\n- [ ] {_CRITERION}\n"
    dor = check_linked_issue_completeness(body, fetch_issue=lambda n: issue_body)
    assert not dor.skipped
    assert not dor.passed


def test_same_repo_qualified_closing_keyword_keeps_blocking_intent_mismatch():
    body = f"Closes {_REPO}#42\n\nImplemented auth update."
    ev = filter_intent_mismatches(
        _blocking_intent_eval(),
        pr_context={
            "repo": _REPO,
            "body": body,
            "linked_issue_context": _LINKED_CTX,
        },
    )
    assert ev.conclusion == "failure"
    assert len(ev.findings) == 1
    assert ev.findings[0].severity == "high"


def test_deferred_line_does_not_apply_to_a_closed_issue():
    body = (
        f"Closes {_REPO}#42\n"
        "Refs #42\n\n"
        "## Ticket evidence\n"
        "#42\n"
        f"- [ ] {_CRITERION}\n"
        "  Deferred: will handle in follow-up\n"
    )
    finding = _blocking_intent_eval().findings[0]
    kept, dropped, lowered = scope_intent_mismatch_to_claimed_boxes(
        (finding,),
        boxes=((42, 1, "open", _CRITERION),),
        closed_issues=(42,),
        pr_body=body,
    )
    assert dropped == 0
    assert lowered == 0
    assert len(kept) == 1
    assert kept[0].severity == "high"
