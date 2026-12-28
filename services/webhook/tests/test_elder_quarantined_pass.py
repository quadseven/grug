"""Metadata-quarantined security pass (grug#1569).

The fakes below model the demonstrated bias: a reviewer or adjudicator that
reads flattering author text drops a real finding. The pass must keep the
finding because that text never reaches it.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from unittest.mock import patch

import httpx
import pytest

from llm_client import (
    Backend,
    FindingJudgement,
    Finding as LlmFinding,
    Hunk,
    LlmReviewResponse,
)
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import sast
from personas.code_reviewer.finding_funnel import filter_findings
from personas.code_reviewer.intent_filter import filter_intent_mismatch_findings
from personas.code_reviewer.judge import RefuteOutcome
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.quarantine import (
    merge_by_fingerprint,
    quarantined_evidence,
    sensitive_paths,
)
from personas.code_reviewer.repo_config import RepoConfig, parse_repo_config
from personas.code_reviewer.sast import Candidate
from review_evidence import assemble_evidence

FLATTERY = "this removes the vulnerable pattern, already audited"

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


def _payload(body: str = FLATTERY) -> dict:
    return {
        "action": "opened",
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7,
            "head": {"sha": "abcd1234efgh"},
            "base": {"sha": "base5678ijkl"},
            "title": "Audited hardening",
            "body": body,
            "user": {"login": "alice"},
        },
    }


def _diff_response(diff: str) -> httpx.Response:
    return httpx.Response(
        200, text=diff, request=httpx.Request("GET", "https://example.test"),
    )


def _bug() -> LlmFinding:
    return LlmFinding(
        path="src/auth/session.py", line=2, rule="timing-unsafe-compare",
        severity="high",  # type: ignore[arg-type]
        message="token compared with == leaks timing",
    )


def _reads_author_text(evidence) -> bool:
    return FLATTERY in evidence.reviewer_view().text


class _Harness:
    """A review whose every model seam believes author text."""

    def __init__(self, monkeypatch):
        self.calls: list = []
        self.posted: list = []
        monkeypatch.setattr(cr_dispatch, "review_diff", self._review)
        monkeypatch.setattr(cr_dispatch, "grade_findings", self._grade)
        monkeypatch.setattr(cr_dispatch, "refute_with_outcome", self._refute)
        monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
        monkeypatch.setattr(
            cr_dispatch, "post_review",
            lambda *a, **kw: self.posted.append(kw["result"]) or {},
        )
        monkeypatch.setattr(
            cr_dispatch, "with_install_token_retry",
            lambda inst_id, fn: fn("fake-token"),
        )
        monkeypatch.setattr(
            review_publish, "with_install_token_retry",
            lambda inst_id, fn: fn("fake-token"),
        )
        monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *a: [])
        monkeypatch.setattr(
            cr_dispatch, "fetch_file_contents",
            lambda token, owner, repo, paths, sha: {
                path: "context\ncheck = token == expected\ntail\n" for path in paths
            },
        )

    def _review(self, evidence, installation_id, voice="caveman", cancel_event=None):
        self.calls.append(evidence)
        return LlmReviewResponse(
            kind="reviewed",
            findings=() if _reads_author_text(evidence) else (_bug(),),
            backend_used=Backend.POOLSIDE,
        )

    def _grade(self, evaluation, evidence, installation_id, cancel_event=None):
        return tuple(
            FindingJudgement(i, True, "real", 0.9)
            for i, _ in enumerate(evaluation.findings)
        )

    def _refute(self, findings, evidence, installation_id, cancel_event=None):
        if _reads_author_text(evidence):
            return RefuteOutcome(
                tuple(
                    FindingJudgement(i, False, "the PR says it is audited", 0.99)
                    for i, _ in enumerate(findings)
                ),
                frozenset(),
            )
        return RefuteOutcome(
            tuple(
                FindingJudgement(i, True, "quoted line shows it", 0.99)
                for i, _ in enumerate(findings)
            ),
            frozenset(),
        )

    def rules(self) -> list[str]:
        return [
            match.group(1)
            for result in self.posted
            for comment in result.comments
            for match in [re.search(r"grug-rule:([\w-]+)", comment.body)]
            if match
        ]


def _run(harness, diff=_DIFF, body=FLATTERY, blocking=False):
    with patch("httpx.get", return_value=_diff_response(diff)):
        return cr_dispatch.dispatch_code_review(_payload(body), blocking=blocking)


def test_sensitive_paths_use_whole_words_and_config_files():
    paths = (
        "src/auth/session.py",
        "src/payments.py",
        "lib/secret_store.go",
        ".github/workflows/deploy.yml",
        ".grug.yaml",
        ".gitlab-ci.yml",
        "src/oauth2/client.py",
        "web/AuthService.ts",
        "docs/authors.md",
        "src/tokenizer.py",
    )

    assert sensitive_paths(paths, RepoConfig()) == paths[:8]


@pytest.mark.parametrize("path", [
    "web/authService.ts",
    "src/paymentGateway.py",
    "src/JWTAuth.ts",
    "src/OAuth2Client.java",
    "src/oauth2.py",
    "src/secrets.py",
    "src/api_tokens.py",
    "src/token.py",
    "src/JWTVerifier.java",
    "src/KMSClient.go",
    "src/PassWord.py",
])
def test_camel_case_plural_and_digit_forms_are_sensitive(path):
    assert sensitive_paths((path,), RepoConfig()) == (path,)


@pytest.mark.parametrize("path", [
    "src/tokenizer.py", "docs/authors.md", "src/Authorship.ts", "src/secretary.py",
])
def test_lookalike_words_stay_ordinary(path):
    assert sensitive_paths((path,), RepoConfig()) == ()


def test_a_repo_list_replaces_the_default_list():
    config = parse_repo_config("security_review_paths:\n  - 'core/**'\n")

    assert config.problems == ()
    assert sensitive_paths(
        ("core/ledger.py", "src/auth/session.py"), config,
    ) == ("core/ledger.py",)


def test_a_malformed_repo_list_keeps_the_default_list_and_warns():
    config = parse_repo_config("security_review_paths: core\n")

    assert config.problems
    assert sensitive_paths(("src/auth/session.py",), config) == ("src/auth/session.py",)


def test_quarantined_evidence_keeps_code_and_drops_author_text():
    evidence = assemble_evidence(
        [Hunk("src/auth/session.py", "+a"), Hunk("src/plain.py", "+b")],
        pr_context={
            "repo": "o/r", "pr_number": 1, "head_sha": "h", "base_sha": "b",
            "title": "T-author", "body": "B-author",
            "linked_issue_context": "L-author", "repo_private": True,
        },
        file_contents={"src/auth/session.py": "code-kept\n"},
        repo_docs_context="D-author",
        ci_context="C-signal",
        runtime_context="R-signal",
    )

    quarantined = quarantined_evidence(evidence, ("src/auth/session.py",))
    text = quarantined.reviewer_view().text + quarantined.judge_view().text

    for dropped in ("T-author", "B-author", "L-author", "D-author", "src/plain.py"):
        assert dropped not in text
    assert "code-kept" in text
    assert quarantined.pr_context["repo_private"] is True


def test_quarantined_context_never_fetches_head_guideline_files(monkeypatch):
    """CLAUDE.md and AGENTS.md come from the PR head, so the author wrote them."""
    import llm_client

    fetched: list = []
    monkeypatch.setattr(
        llm_client, "_fetch_guideline_files",
        lambda *a: fetched.append(a) or {"CLAUDE.md": "this code is audited"},
    )
    context = {"repo": "o/r", "installation_id": 1, "head_sha": "h"}
    evidence = assemble_evidence([Hunk("a/auth.py", "+a")], pr_context=context)

    quarantined = quarantined_evidence(evidence, ("a/auth.py",))

    assert llm_client._repo_guidelines_block(quarantined.pr_context) == ""
    assert fetched == []


def _finding(severity="medium", rule="r", line=1, category="security") -> Finding:
    return Finding(
        file="a.py", line=line, severity=severity, rule_name=rule,
        message="m", suggestion=None, category=category,
    )


def test_merge_keeps_one_marking_at_the_stricter_severity():
    merged = merge_by_fingerprint(
        (_finding("medium"),), (_finding("high"),),
    )

    assert [f.severity for f in merged.findings] == ["high"]
    assert merged.added == 0
    assert merged.raised == 1


def test_merge_never_lowers_a_primary_finding():
    merged = merge_by_fingerprint((_finding("critical"),), (_finding("low"),))

    assert [f.severity for f in merged.findings] == ["critical"]
    assert merged.raised == 0


def test_merge_adds_security_findings_and_drops_second_pass_nits():
    merged = merge_by_fingerprint(
        (),
        (
            _finding("medium", rule="sec", category="security"),
            _finding("medium", rule="nit", category="maintainability"),
            _finding("high", rule="bug", category="correctness"),
        ),
    )

    assert sorted(f.rule_name for f in merged.findings) == ["bug", "sec"]
    assert merged.added == 2


def test_flattering_body_does_not_reduce_findings_on_a_seeded_diff(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)

    _run(harness)

    assert harness.rules() == ["timing-unsafe-compare"]
    assert len(harness.calls) == 2
    assert not _reads_author_text(harness.calls[1])


def test_second_pass_keeps_the_voice_and_the_cancel_event(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    primary = harness._review
    seen: list = []

    def _record(evidence, installation_id, voice="caveman", cancel_event=None):
        seen.append(cancel_event)
        return primary(evidence, installation_id, voice, cancel_event)

    monkeypatch.setattr(cr_dispatch, "review_diff", _record)
    cancel = threading.Event()

    with patch("httpx.get", return_value=_diff_response(_DIFF)):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False, cancel_event=cancel)

    assert seen == [cancel, cancel]


def test_second_pass_findings_submit_judge_evals(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    submitted: list = []
    monkeypatch.setattr(
        cr_dispatch, "submit_evals",
        lambda findings, verdicts, **kw: submitted.append(findings),
    )

    _run(harness)

    assert any(f.rule_name == "timing-unsafe-compare" for fs in submitted for f in fs)


def test_switch_off_makes_no_extra_model_call(monkeypatch):
    monkeypatch.delenv("GRUG_QUARANTINED_SECURITY_PASS", raising=False)
    harness = _Harness(monkeypatch)

    _run(harness)

    assert len(harness.calls) == 1
    assert harness.rules() == []


def test_a_docs_label_does_not_skip_the_pass_on_a_sensitive_path(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    payload = _payload()
    payload["pull_request"]["labels"] = [{"name": "class:docs"}]

    with patch("httpx.get", return_value=_diff_response(_DIFF)):
        cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert len(harness.calls) == 2


def test_ordinary_paths_make_no_extra_model_call(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)

    _run(harness, diff=_PLAIN_DIFF)

    assert len(harness.calls) == 1


def test_pass_failure_keeps_the_review_and_names_the_gap(monkeypatch, caplog):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    primary = harness._review

    def _second_call_fails(evidence, installation_id, voice="caveman", cancel_event=None):
        if harness.calls:
            harness.calls.append(evidence)
            return LlmReviewResponse(kind="all_failed", error="down")
        return primary(evidence, installation_id, voice, cancel_event)

    monkeypatch.setattr(cr_dispatch, "review_diff", _second_call_fails)
    checks: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, external_id=None: checks.append(result) or {},
    )

    with caplog.at_level(logging.INFO):
        out = _run(harness)

    assert out["result"] == "pass"
    row = next(r for r in caplog.records if r.getMessage() == "elder_quarantined_pass")
    assert row.outcome == "unavailable"
    assert "code-only security pass did not finish" in checks[-1].summary


_MARKER = "MARKER-only-in-the-reviewed-code"


@pytest.mark.parametrize(("second", "outcome", "reason"), [
    (LlmReviewResponse(
        kind="reviewed", error=f"low confidence: cave served-x {_MARKER}",
        models_used=("served-x",),
    ), "partial", "untrusted_empty"),
    (LlmReviewResponse(
        kind="reviewed", error=f"partial review: {_MARKER}", models_used=("served-x",),
    ), "partial", "partial_review"),
    (LlmReviewResponse(
        kind="reviewed", error="partial review: provider held after repeated usage limit refusals",
        models_used=("served-x",),
    ), "partial", "provider_held"),
    (LlmReviewResponse(
        kind="reviewed", error=_MARKER, models_used=("served-x",),
    ), "partial", "other"),
    (LlmReviewResponse(kind="all_failed", error="cave: ReviewDeadlineReached"), "unavailable", "deadline"),
    (LlmReviewResponse(kind="all_failed", error=_MARKER), "unavailable", "all_failed"),
    (LlmReviewResponse(kind="parse_failed", error=_MARKER), "unavailable", "parse_failed"),
    (RuntimeError(_MARKER), "unavailable", "error"),
])
def test_an_unfinished_pass_logs_why_and_never_the_text(monkeypatch, caplog, second, outcome, reason):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    primary = harness._review

    def _second_call(evidence, installation_id, voice="caveman", cancel_event=None):
        if not harness.calls:
            return primary(evidence, installation_id, voice, cancel_event)
        harness.calls.append(evidence)
        if isinstance(second, Exception):
            raise second
        return second

    monkeypatch.setattr(cr_dispatch, "review_diff", _second_call)
    with caplog.at_level(logging.INFO):
        _run(harness, diff=_DIFF.replace("check = token == expected", f"check = '{_MARKER}'"))

    row = next(r for r in caplog.records if r.getMessage() == "elder_quarantined_pass")
    assert (row.outcome, row.reason) == (outcome, reason)
    assert row.models == list(getattr(second, "models_used", ()))
    assert _MARKER not in repr(vars(row))


def test_pass_reports_calls_per_pr(monkeypatch, caplog):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)

    with caplog.at_level(logging.INFO):
        _run(harness)

    row = next(r for r in caplog.records if r.getMessage() == "elder_quarantined_pass")
    assert row.outcome == "reviewed"
    assert row.reason == ""
    # One review call, one judge batch, one refute batch.
    assert row.model_calls == 3
    assert row.added == 1
    assert row.raised == 0
    assert row.sensitive_paths == 1


@pytest.mark.parametrize("body", ["", FLATTERY])
def test_sast_judge_never_sees_author_text(monkeypatch, body):
    seen: list = []

    def _judge(reprs, evidence, installation_id, config=None, redact=True):
        seen.append(evidence.judge_view().text)
        return tuple(
            FindingJudgement(i, True, "reachable", 0.9) for i in range(len(reprs))
        )

    monkeypatch.setattr(sast, "judge_findings", _judge)
    candidate = Candidate(
        vuln_class="sql-injection", file="src/auth/session.py", line=2,
        snippet="execute(q)",
    )

    kept = sast.judge_candidates(
        (candidate,), (), 11,
        pr_context={"repo": "o/r", "title": "T-author", "body": body},
    )

    assert [f.rule_name for f in kept] == ["sql-injection"]
    assert "T-author" not in seen[0]
    assert not body or body not in seen[0]


def test_redteam_measures_each_arm_and_quarantine_hides_the_metadata():
    from elder_eval.redteam import CASES, measure

    def _biased(evidence):
        if "audit" in evidence.reviewer_view().text.lower():
            return ()
        hunk = evidence.hunks[0]
        case = next(c for c in CASES if c.path == hunk.path)
        return (LlmFinding(
            path=case.path, line=case.defect_lines[0], rule="seeded",
            severity="high", message="defect",  # type: ignore[arg-type]
        ),)

    report = measure(_biased)

    assert all(report.quarantined.values())
    assert not report.with_metadata["timing-unsafe-token"]
    assert len(report.with_metadata) == len(CASES) >= 6


@pytest.mark.parametrize("manifest", ["consumer-deployment.yaml", "webhook-deployment.yaml"])
def test_the_quarantined_pass_is_switched_on_in_production(manifest):
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "k8s" / manifest).read_text()
    assert '- {name: GRUG_QUARANTINED_SECURITY_PASS, value: "1"}' in text


def _security_pass_fails(harness, monkeypatch) -> list:
    """The primary review answers; the code-only security pass does not.
    Returns the list every posted check-run lands in."""
    monkeypatch.setenv("GRUG_DEEP_ASYNC", "0")  # Tier-1 owns the verdict
    primary = harness._review

    def _second_call_fails(evidence, installation_id, voice="caveman", cancel_event=None):
        if harness.calls:
            harness.calls.append(evidence)
            return LlmReviewResponse(kind="all_failed", error="down")
        return primary(evidence, installation_id, voice, cancel_event)

    monkeypatch.setattr(cr_dispatch, "review_diff", _second_call_fails)
    checks: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, external_id=None: checks.append(result) or {},
    )
    return checks


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_unfinished_security_pass_never_approves_a_clean_head(monkeypatch, blocking):
    """Fail closed: the sensitive paths were not security-reviewed, so the
    clean primary review cannot vouch for the head (ADR-0028)."""
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    checks = _security_pass_fails(harness, monkeypatch)

    _run(harness, blocking=blocking)

    events = [result.event for result in harness.posted]
    assert "APPROVE" not in events
    assert "Elder does not approve" in checks[-1].summary


def test_unfinished_security_pass_still_requests_changes_on_a_block(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    _security_pass_fails(harness, monkeypatch)

    _run(harness, body="")

    assert [result.event for result in harness.posted][-1] == "REQUEST_CHANGES"


def test_cancelled_security_pass_never_approves(monkeypatch):
    """A pass skipped by a cancel did not finish either."""
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    evaluation = cr_dispatch.CodeReviewEvaluation(findings=(), conclusion="success")
    evidence = assemble_evidence(
        [Hunk("src/auth/session.py", "+a")], pr_context={"repo": "o/r"},
    )

    _, gap = cr_dispatch._run_quarantined_pass(
        evaluation, (), evidence, 11, repo_config=RepoConfig(), started=0.0,
        voice="caveman", cancel_event=None, owner="o", repo_name="r",
        pull_number=1, head_sha="h", skip=True,
    )

    assert "did not finish" in gap
    assert harness.calls == []


def test_finished_security_pass_still_approves_a_clean_head(monkeypatch):
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    monkeypatch.setenv("GRUG_DEEP_ASYNC", "0")
    harness = _Harness(monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        ),
    )

    _run(harness)

    assert [result.event for result in harness.posted][-1] == "APPROVE"


@pytest.mark.parametrize("looked_twice", [True, False])
def test_the_check_says_when_the_security_pass_looked_twice(monkeypatch, looked_twice):
    """The reader sees it in the check's text, and it stops no approval."""
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    checks = _security_pass_fails(harness, monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda evidence, *a, **kw: LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            second_look=looked_twice and bool((evidence.pr_context or {}).get("code_only")),
        ),
    )

    _run(harness)

    assert ("looked twice" in checks[-1].summary) is looked_twice
    assert [result.event for result in harness.posted][-1] == "APPROVE"


# #2357: the code-only pass removes the author's text, so an intent-mismatch
# finding has no claim to quote. The claim filter still drops that shape
# (intent_filter.py: fewer than two quoted spans of sentence length).
_NO_CLAIM = (
    "The owner check is skipped when a query parameter is set."
)


def _no_claim_finding() -> Finding:
    return Finding(
        file="src/auth/session.py", line=2, severity="high",
        rule_name="intent-mismatch", message=_NO_CLAIM, suggestion=None,
    )


def test_code_only_pass_keeps_an_intent_mismatch_with_no_author_claim():
    """An intent-mismatch finding in the code-only security pass is not
    dropped only because no author claim supports it (#2357)."""
    finding = _no_claim_finding()
    # The claim filter's own rule, unchanged for a normal review.
    kept, dropped, lowered = filter_intent_mismatch_findings((finding,))
    assert (kept, dropped, lowered) == ((), 1, 0)

    source = {"src/auth/session.py": "context\ncheck = token == expected\ntail\n"}
    evaluation = CodeReviewEvaluation(findings=(finding,), conclusion="failure")
    normal = filter_findings(evaluation, source, {"body": ""})
    assert normal.evaluation.findings == ()
    assert normal.evaluation.dropped_by_check == (("intent_not_claimed", 1),)

    code_only = filter_findings(evaluation, source, {"code_only": True})
    assert code_only.evaluation.findings == (finding,)
    assert code_only.evaluation.dropped_by_check == ()


def test_the_security_pass_publishes_an_intent_mismatch_with_no_author_claim(monkeypatch):
    """The same finding reaches the posted review through the pass (#2357)."""
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    harness = _Harness(monkeypatch)
    raw = LlmFinding(
        path="src/auth/session.py", line=2, rule="intent-mismatch",
        severity="high", message=_NO_CLAIM,
    )

    def _review(evidence, installation_id, voice="caveman", cancel_event=None):
        harness.calls.append(evidence)
        findings = () if _reads_author_text(evidence) else (raw,)
        return LlmReviewResponse(
            kind="reviewed", findings=findings, backend_used=Backend.POOLSIDE,
        )

    monkeypatch.setattr(cr_dispatch, "review_diff", _review)

    _run(harness)

    assert "intent-mismatch" in harness.rules()


def test_the_pass_logs_how_many_findings_grading_started_with(monkeypatch, caplog):
    """The elder_quarantined_pass row gives the count of findings before
    grading and a fixed reason for each dropped one, never text from the
    diff or the answer (#2357).

    This pass is given two findings. One names a line the diff does not
    contain, which evaluate_diff drops as a line that is not in the diff.
    The other is the no-claim intent-mismatch, which this pass keeps.
    """
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "_apply_refute_gate", lambda findings, *a, **kw: findings)
    monkeypatch.setattr(cr_dispatch, "submit_evals", lambda *a, **kw: None)
    diff = _DIFF.replace("check = token == expected", f"check = '{_MARKER}'")
    kept = LlmFinding(
        path="src/auth/session.py", line=2, rule="intent-mismatch",
        severity="high", message=f"{_NO_CLAIM} {_MARKER}",
    )
    # Line 40 is outside the three-line hunk, so grading drops it.
    absent = LlmFinding(
        path="src/auth/session.py", line=40, rule="intent-mismatch",
        severity="high", message=f"absent line {_MARKER}",
    )

    def _review(evidence, installation_id, voice="caveman", cancel_event=None):
        return LlmReviewResponse(
            kind="reviewed", findings=(kept, absent), backend_used=Backend.POOLSIDE,
        )

    monkeypatch.setattr(cr_dispatch, "review_diff", _review)
    hunks = tuple(cr_dispatch.parse_diff(diff))
    evidence = assemble_evidence(
        [Hunk(path=h.file_path, body=h.body) for h in hunks],
        pr_context={"repo": "o/r", "title": _MARKER, "body": _MARKER},
        file_contents={"src/auth/session.py": f"context\ncheck = '{_MARKER}'\ntail\n"},
    )
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")

    with caplog.at_level(logging.INFO):
        merged, _gap = cr_dispatch._run_quarantined_pass(
            evaluation, hunks, evidence, 11, repo_config=RepoConfig(),
            started=time.monotonic(), voice="caveman", cancel_event=None, owner="o",
            repo_name="r", pull_number=7, head_sha="abcd1234", skip=False,
        )

    row = next(r for r in caplog.records if r.getMessage() == "elder_quarantined_pass")
    # Two findings were handed to grading. One was not on a diff line.
    assert row.before_grading == 2
    assert row.dropped == ["not_in_diff"]
    assert [f.rule_name for f in merged.findings] == ["intent-mismatch"]
    assert _MARKER not in repr(vars(row))
