"""End-to-end coverage for agent fixes delivered as a stacked PR."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "services" / "_shared"))
sys.path.insert(0, str(_ROOT / "services" / "webhook"))

import autofix
from review_session import FindingRecord

_HEAD = "0123456789abcdef0123456789abcdef01234567"


def _finding(persona: str, path: str, rule: str, message: str) -> FindingRecord:
    return FindingRecord(
        finding_id=f"{persona}-{rule}", persona=persona, path=path, line=2,
        rule=rule, category="correctness", severity="high", confidence=0.9,
        message=message, evidence="    return 'unsafe'", source="llm",
        state="open", state_sha=_HEAD, first_seen_sha=_HEAD,
        last_seen_sha=_HEAD, history=(), suggestion=None,
    )


def test_autofix_builds_stacked_pr_from_elder_and_guard_findings():
    findings = (
        _finding("code_reviewer", "src/elder.py", "elder-rule", "check unsafe value"),
        _finding("guard", "src/guard.py", "guard-rule", "reject unsafe value"),
        _finding("code_reviewer", "src/uncertain.py", "uncertain-rule", "unclear change"),
        _finding("code_reviewer", "src/resolved.py", "resolved-rule", "already handled"),
    )
    findings = findings[:3] + (replace(findings[3], state="resolved"),)
    files = {
        "src/elder.py": "def check():\n    return 'unsafe'\n",
        "src/guard.py": "def check():\n    return 'unsafe'\n",
        "src/uncertain.py": "def check():\n    return 'unsafe'\n",
    }
    generated: list[str] = []
    submitted: dict = {}
    replies: list[str] = []

    def generate(finding, source):
        generated.append(finding.path)
        if finding.path == "src/uncertain.py":
            return {"decision": "skip", "reason_code": "ambiguous", "confidence": 0.4}
        return {
            "decision": "fix", "confidence": 0.96,
            "content": source.replace("unsafe", "safe"),
        }

    def create_stacked_pr(*args):
        submitted["args"] = args
        return {
            "number": 51,
            "html_url": "https://github.com/example-owner/sample-project/pull/51",
            "head_sha": "abcdef0123456789abcdef0123456789abcdef01",
        }

    pr = {
        "head": {
            "sha": _HEAD, "ref": "feature",
            "repo": {"full_name": "example-owner/sample-project"},
        },
        "base": {"ref": "main"},
    }
    result = autofix.run_agent_autofix(
        install_id=7, owner="example-owner", repo="sample-project", pr_number=12,
        comment_id=91, head_sha=_HEAD,
        token_fn=lambda call: call("review-token"),
        get_session=lambda *_: SimpleNamespace(findings=findings),
        fetch_pr=lambda *_: pr,
        fetch_file=lambda _token_fn, _owner, _repo, path, _ref: files.get(path),
        generate=generate, create_stacked_pr=create_stacked_pr,
        post_reply=replies.append,
    )

    assert result["status"] == "dispatched"
    assert result["stacked_pr_url"].endswith("/pull/51")
    assert generated == ["src/elder.py", "src/guard.py", "src/uncertain.py"]
    args = submitted["args"]
    assert args[5] == "feature"
    assert args[6].startswith("grug/autofix/pr-12-")
    assert args[7] == {
        "src/elder.py": "def check():\n    return 'safe'\n",
        "src/guard.py": "def check():\n    return 'safe'\n",
    }
    body = args[-1]
    assert "src/elder.py:2" in body
    assert "src/guard.py:2" in body
    assert "src/uncertain.py:2" in body
    assert "Verification result: pending" in body
    assert "Grug could not make a confident change" in body
    assert "resolved.py" not in body
    assert replies and "/pull/51" in replies[0]


def test_red_repository_checks_are_recorded_on_stacked_pr():
    body = """## Why
This stacked pull request applies review findings.

## Verification
<!-- grug-autofix-verification:start -->
Verification result: pending
<!-- grug-autofix-verification:end -->

<!-- grug-autofix:v1 parent=12 head=01234567 -->
"""
    updated: list[str] = []

    result = autofix.update_autofix_verification(
        owner="example-owner", repo="sample-project",
        head_branch="grug/autofix/pr-12-01234567-91", head_sha=_HEAD,
        token_fn=lambda call: call("review-token"),
        list_check_runs=lambda *_: [
            {"app": {"slug": "github-actions"}, "status": "completed", "conclusion": "success"},
            {"app": {"slug": "github-actions"}, "status": "completed", "conclusion": "neutral"},
            {"app": {"slug": "github-actions"}, "status": "completed", "conclusion": "failure"},
            {"app": {"slug": "other-app"}, "status": "completed", "conclusion": "success"},
        ],
        find_stacked_pr=lambda *_: {"number": 51, "body": body, "head": {
            "sha": _HEAD, "ref": "grug/autofix/pr-12-01234567-91",
            "repo": {"full_name": "example-owner/sample-project"},
        }},
        update_pr_body=lambda _token_fn, _owner, _repo, _number, value: updated.append(value),
    )

    assert result["status"] == "recorded"
    assert "Verification result: FAILED" in updated[0]
    assert "3 GitHub Actions check runs; 1 failed." in updated[0]
    assert "Verification result: pending" not in updated[0]


def test_a_suite_for_another_commit_never_rewrites_the_stacked_pr():
    updated: list[str] = []
    stacked = {
        "number": 51,
        "body": "<!-- grug-autofix-verification:start -->\n"
                "Verification result: pending\n"
                "<!-- grug-autofix-verification:end -->",
        "head": {
            "sha": "f" * 40, "ref": "grug/autofix/pr-12-01234567-91",
            "repo": {"full_name": "example-owner/sample-project"},
        },
    }

    result = autofix.update_autofix_verification(
        owner="example-owner", repo="sample-project",
        head_branch="grug/autofix/pr-12-01234567-91", head_sha=_HEAD,
        token_fn=lambda call: call("review-token"),
        list_check_runs=lambda *_: [
            {"app": {"slug": "github-actions"}, "status": "completed", "conclusion": "success"},
        ],
        find_stacked_pr=lambda *_: stacked,
        update_pr_body=lambda *args: updated.append(args[-1]),
    )

    assert result == {"status": "no_op", "reason": "stacked PR head is not this suite"}
    assert updated == []
