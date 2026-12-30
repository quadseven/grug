"""Tests for personas/code_reviewer/dispatch.dispatch_code_review.

The dispatch function orchestrates: fetch PR diff via GH API → parse →
LLM → evaluate → publish check-run + inline review. Mocks every
downstream call; no real network or DDB."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from llm_client import (
    Backend,
    Finding as LlmFinding,
    FindingJudgement,
    FindingOrigin,
    LlmReviewResponse,
)
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.judge import RefuteOutcome
from personas.review_publish import plan_publish
from review_evidence import ElderEvidence, assemble_evidence
from review_pipeline import ReviewCoverage, ReviewabilityConcern


_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
"""


def _result(evaluation, **settled):
    """The persona result string `plan_publish(...).settled(...)` resolves."""
    return plan_publish(evaluation, mode="advisory").settled(**settled).result


def _payload(action: str = "opened") -> dict:
    return {
        "action": action,
        "installation": {"id": 11},
        "repository": {
            "id": 22,
            "name": "myrepo",
            "owner": {"login": "myorg"},
        },
        "pull_request": {
            "number": 7,
            "head": {"sha": "abcd1234efgh"},
            "base": {"sha": "base5678ijkl"},
            "title": "Preserve PR intent",
            "body": "Reviewer should understand the requested behavior.",
            "user": {"login": "alice"},
        },
    }


@pytest.fixture(autouse=True)
def _patch_token(monkeypatch):
    """Skip the real with_install_token_retry by stubbing it to call
    the wrapped function directly with a fake token."""
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("fake-token"),
    )
    monkeypatch.setattr(
        review_publish, "with_install_token_retry",
        lambda inst_id, fn: fn("fake-token"),
    )


def _diff_response(diff: str = _DIFF):
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = diff
    return r


def _review_context_with_unreviewed_paths(paths):
    run = SimpleNamespace(
        installation_id=11, owner="myorg", repo_name="myrepo",
        pr_context={"pr_base_sha": "base"}, labels=(),
    )
    diff = SimpleNamespace(
        hunks=(), repo_config=object(), unreviewed_paths=paths,
    )
    return cr_dispatch._review_docs_and_intent(run, diff, paths)


def test_review_context_names_withheld_oversized_paths(monkeypatch):
    path = "data/oversized.json"
    monkeypatch.setattr(cr_dispatch, "_load_repo_docs", lambda *args: "Base repo docs")
    monkeypatch.setattr(cr_dispatch, "with_instructions", lambda context, *args: context)
    monkeypatch.setattr(cr_dispatch, "_attach_linked_issue_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(cr_dispatch, "_note_engine_private", lambda *args, **kwargs: None)

    context = _review_context_with_unreviewed_paths((path,))
    evidence = assemble_evidence((), repo_docs_context=context)

    assert evidence.repo_docs_context is not None
    assert '"data/oversized.json"' in evidence.repo_docs_context
    assert "REVIEW COVERAGE" in evidence.repo_docs_context
    assert "Do not report `unsupported-claim` solely" in evidence.repo_docs_context
    assert "it says nothing about the paths' contents" in evidence.repo_docs_context


def test_review_context_is_unchanged_when_all_paths_are_reviewed(monkeypatch):
    monkeypatch.setattr(cr_dispatch, "_load_repo_docs", lambda *args: "Base repo docs")
    monkeypatch.setattr(cr_dispatch, "with_instructions", lambda context, *args: context)
    monkeypatch.setattr(cr_dispatch, "_attach_linked_issue_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(cr_dispatch, "_note_engine_private", lambda *args, **kwargs: None)

    context = _review_context_with_unreviewed_paths(())
    evidence = assemble_evidence((), repo_docs_context=context)

    assert evidence.repo_docs_context == "Base repo docs"


@pytest.mark.parametrize(("value", "kept"), [
    ("/example/service/api_key", False),
    ("dummy-literal-secret", True),
])
def test_dispatch_checks_secret_findings_after_context_file_limit(monkeypatch, value, kept):
    inventory = "config/secrets.json"
    member = f'  "demo/keys": {{"api_key": "{value}"}}'
    sources = {f"src/file_{i:02}.py": f"value = {i}\n" for i in range(20)}
    diff = "".join(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1 @@\n-value = None\n+{source}"
        for path, source in sources.items()
    ) + (
        f"diff --git a/{inventory} b/{inventory}\n--- a/{inventory}\n+++ b/{inventory}\n"
        f'@@ -84,3 +84,3 @@\n {{\n-  "demo/keys": {{}}\n+{member}\n }}\n'
    )

    def get(url, **kwargs):
        if kwargs.get("headers", {}).get("Accept") == "application/vnd.github.raw":
            path = url.split("/contents/", 1)[1]
            if path == inventory:
                assert kwargs["params"]["ref"] == _payload()["pull_request"]["head"]["sha"]
                return _diff_response("\n" * 83 + "{\n" + member + "\n}\n")
            return _diff_response(sources.get(path, ""))
        return _diff_response(diff)

    def review(evidence, **kwargs):
        assert set(evidence.file_contents) == set(sources)
        return LlmReviewResponse(kind="reviewed", findings=(LlmFinding(
            path=inventory, line=85, rule="secret-in-log-or-trace",
            severity="critical", message="The inventory exposes a secret value.",
        ),))

    posted = MagicMock(return_value={})
    monkeypatch.setattr(cr_dispatch, "review_diff", review)
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "refute_with_outcome", lambda *a: RefuteOutcome((), frozenset()))
    monkeypatch.setattr(cr_dispatch, "post_review", posted)
    monkeypatch.setattr(cr_dispatch, "post_check_run", MagicMock(return_value={}))

    with patch("httpx.get", side_effect=get):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    comments = posted.call_args.kwargs["result"].comments
    assert [(c.path, c.line) for c in comments] == ([(inventory, 85)] if kept else [])


def test_dispatch_advisory_mode_posts_neutral_check_and_approve_review(monkeypatch):
    """Default mode (`code_reviewer_blocking=False`): check-run
    conclusion=neutral. The review state is the verdict in either mode
    (#1758): a medium finding blocks nothing, so the review approves and
    carries the finding inline. Both clients called with the right
    payload."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="catches Exception silently",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    posted_check = []
    posted_review = []

    def _fake_review_diff(evidence, installation_id, voice="caveman", cancel_event=None):
        return llm

    def _fake_post_check_run(install_token, owner, repo, result, external_id=None):
        posted_check.append({"owner": owner, "repo": repo, "result": result})
        return {"id": 1}

    def _fake_post_review(install_token, owner, repo, *, pull_number, result, timeout=10.0):
        posted_review.append({"pull_number": pull_number, "result": result})
        return {"id": 2}

    monkeypatch.setattr(cr_dispatch, "review_diff", _fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "post_check_run", _fake_post_check_run)
    monkeypatch.setattr(cr_dispatch, "post_review", _fake_post_review)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(
            _payload(), blocking=False,
        )

    assert out == {"persona": "code_reviewer", "result": "pass"}
    assert len(posted_check) == 1
    assert posted_check[0]["result"].conclusion == "neutral"  # advisory
    assert len(posted_review) == 1
    assert posted_review[0]["result"].event == "APPROVE"  # verdict, any mode
    # Inline comments include the finding.
    inline = posted_review[0]["result"].comments
    assert len(inline) == 1
    assert inline[0].path == "src/x.py"
    assert inline[0].line == 2
    # #189: inline body carries the hidden grug-rule marker so a later
    # synchronize can dedup it.
    assert "<!-- grug-rule:silent-failure -->" in inline[0].body


def test_dispatch_synchronize_dedups_already_commented_finding(monkeypatch):
    """On synchronize, a finding already commented on an unchanged line
    is NOT re-posted — prior Grug comments are fetched + matched (#189)."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_review = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )
    # The diff GET and the prior-comments GET both go through httpx.get;
    # route by URL.
    prior_comment = {
        "path": "src/x.py", "line": 2,
        "body": "old\n\n<!-- grug-rule:silent-failure -->",
    }

    def staged_get(url, **kw):
        if "/comments" in url:
            r = MagicMock(spec=httpx.Response)
            r.status_code = 200
            r.raise_for_status = MagicMock()
            r.json = MagicMock(return_value=[prior_comment])
            return r
        return _diff_response()

    with patch("httpx.get", side_effect=staged_get):
        out = cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=False)

    # The single finding was already commented → no inline comment posted.
    # (Earlier threads cannot be listed here, so the only review is the
    # body-only COMMENT saying why the head is not approved.)
    assert [r.comments for r in posted_review] == [()]
    assert all(r.event == "COMMENT" for r in posted_review)
    # Check-run still ran (the bug is still there) — result reflects it.
    assert out["result"] == "pass"


def test_dispatch_synchronize_posts_new_finding_on_changed_line(monkeypatch):
    """A finding whose line differs from the prior comment IS posted
    (moved/changed line → new). The prior comment was on line 2; the new
    finding is on line 9."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=9, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_review = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    def staged_get(url, **kw):
        if "/comments" in url:
            r = MagicMock(spec=httpx.Response)
            r.status_code = 200
            r.raise_for_status = MagicMock()
            r.json = MagicMock(return_value=[
                {"path": "src/x.py", "line": 2,
                 "body": "<!-- grug-rule:silent-failure -->"},
            ])
            return r
        # The diff must contain line 9 so the hallucination filter keeps
        # the finding.
        return _diff_response(
            "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
            "@@ -1,2 +1,10 @@\n a\n+l2\n+l3\n+l4\n+l5\n+l6\n+l7\n+l8\n+new9\n b\n"
        )

    with patch("httpx.get", side_effect=staged_get):
        cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=False)

    assert len(posted_review) == 1
    assert posted_review[0].comments[0].line == 9


def test_dispatch_synchronize_dedup_fetch_failure_posts_all_and_flags(monkeypatch, caplog):
    """Prior-comments fetch failing on synchronize → dedup degrades to
    post-everything, and the dispatch log carries dedup_degraded=True so
    the duplicate comments are attributable to the fetch, not new
    findings."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_review = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    gauges: list = []
    monkeypatch.setattr(cr_dispatch, "emit_gauge", lambda m, v, t=None, **kw: gauges.append((m, v, t)))

    def staged_get(url, **kw):
        if "/comments" in url:
            raise httpx.ReadTimeout("prior fetch down")
        return _diff_response()

    with caplog.at_level("INFO"):
        with patch("httpx.get", side_effect=staged_get):
            cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=False)

    # Fetch failed → posted anyway (post-everything fallback).
    assert len(posted_review) == 1
    # grug#1699: the pass reports its own duration, by backend.
    assert [(m, t) for m, _, t in gauges if m == "grug.review.latency_ms"] == [
        ("grug.review.latency_ms", {"backend": Backend.POOLSIDE.value}),
    ]
    rec = next(r for r in caplog.records if r.message == "code_reviewer_dispatched")
    assert rec.__dict__["dedup_degraded"] is True


def test_fetch_pr_review_comments_non_list_body_breaks(monkeypatch, caplog):
    """A non-list 200 (proxy/error envelope) is logged + treated as
    end-of-pages, not silently as empty without trace."""
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value={"message": "Moved"})
    with caplog.at_level("WARNING"):
        with patch("httpx.get", return_value=r):
            out = review_publish._fetch_pr_review_comments("tok", "o", "r", 7)
    assert out == []
    assert any("comments_non_list_body" in rec.message for rec in caplog.records)


def test_fetch_pr_review_comments_uses_short_timeout(monkeypatch):
    """The dedup fetch is on the synchronous webhook path (60s budget, #252)
    and is best-effort — it must use a tight timeout (not the 10s diff
    timeout) so it can't exhaust the Lambda budget before degrading."""
    captured = {}

    def cap(url, *, params, headers, timeout):
        captured["timeout"] = timeout
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value=[])
        return r

    with patch("httpx.get", side_effect=cap):
        review_publish._fetch_pr_review_comments("tok", "o", "r", 7)
    assert captured["timeout"] == review_publish._COMMENT_FETCH_TIMEOUT
    assert review_publish._COMMENT_FETCH_TIMEOUT < review_publish.DIFF_FETCH_TIMEOUT


def test_fetch_pr_review_comments_accumulates_across_pages(monkeypatch):
    """A full page (100) followed by a short page must accumulate BOTH —
    guards against a per-page `out` reset or an off-by-one short-page
    break that would silently drop prior keys on a >100-comment PR
    (→ duplicate floods, the exact bug #189 fixes)."""
    pages = [
        [{"path": "x.py", "line": i, "body": "b"} for i in range(100)],  # full
        [{"path": "x.py", "line": 999, "body": "b"}],                    # short
    ]
    idx = {"n": 0}

    def staged(url, **kw):
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value=pages[idx["n"]])
        idx["n"] += 1
        return r

    with patch("httpx.get", side_effect=staged):
        out = review_publish._fetch_pr_review_comments("tok", "o", "r", 7)
    assert len(out) == 101  # both pages accumulated, not reset
    assert idx["n"] == 2


def test_inline_comment_body_includes_suggestion_block(monkeypatch):
    """A finding WITH a suggestion renders the Suggested-fix block (the
    suggestion!=None arm) — all other tests use suggestion=None."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="add a None guard",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "**Fix**" in body
    assert "add a None guard" in body
    assert "What Elder sees" in body
    assert "<!-- grug-rule:null-deref -->" in body  # marker still appended


def test_inline_comment_body_appends_precedent_note():
    """#555: a precedent note renders as a blockquote under the message,
    before the hidden dedup marker."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="sync-io-in-async",
        message="blocking call", suggestion=None,
    )
    body = cr_dispatch._inline_comment_body(
        f, precedent_note="Grug see this before -- 2 time(s) fixed here (#400, #366).",
    )
    assert "**Lore**" in body
    assert "> Grug see this before" in body
    assert "#400" in body
    assert body.index("Grug see this before") < body.index("grug-rule:sync-io-in-async")


def test_inline_comment_body_exposes_bounded_model_provenance():
    from personas.code_reviewer.persona import Finding

    f = Finding(
        file="src/x.py",
        line=2,
        severity="high",
        rule_name="null-deref",
        message="missing guard",
        suggestion=None,
        origins=(FindingOrigin(
            backend=Backend.CAVE,
            model="code-specialist",
            review_span_context=None,
            cohort_index=2,
            cohort_count=3,
            evidence_paths=("src/x.py", "src/types.py"),
            head_sha="abc123",
        ),),
    )

    body = cr_dispatch._inline_comment_body(f)

    assert "Evidence and provenance" in body
    assert "cohort 2/3" in body
    assert "src/types.py" in body
    assert "abc123" in body


def test_precedent_notes_for_is_best_effort_on_store_failure(monkeypatch):
    """A ledger fetch failure yields {} - a review is never blocked by
    missing precedent (the finding just posts without its citation)."""
    def _boom(repo, *a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr("adapters.install_store.list_ledger_rows", _boom, raising=False)
    from personas.code_reviewer.persona import Finding
    findings = (Finding(file="x.py", line=1, severity="high", rule_name="r", message="m", suggestion=None),)
    assert cr_dispatch._precedent_notes_for("o/r", findings) == {}


def test_precedent_notes_for_cites_matching_ledger_row(monkeypatch):
    """A finding whose class+file match a prior ACCEPTED ledger row gets a
    keyed precedent note."""
    rows = [
        {"repo": "o/r", "pr": 400, "reviewer": "claude/x", "severity": "HIGH",
         "class": "sync-io-in-async", "finding": "blocking call in async",
         "verdict": "fixed", "evidence": "re-targeted services/webhook/consumer.py",
         "ts": "2026-06-10T00:00:00Z"},
    ]
    monkeypatch.setattr("adapters.install_store.list_ledger_rows",
                        lambda repo, *a, **k: rows, raising=False)
    from personas.code_reviewer.dedup import finding_key
    from personas.code_reviewer.persona import Finding
    f = Finding(file="services/webhook/consumer.py", line=42, severity="high",
                rule_name="sync-io-in-async", message="m", suggestion=None)
    notes = cr_dispatch._precedent_notes_for("o/r", (f,))
    key = finding_key(f.file, f.line, f.rule_name)
    assert key in notes
    assert "#400" in notes[key]


def test_summary_markdown_renders_findings_table():
    """The findings table (severity icons + blocking count) is otherwise
    only reached on a real review; assert the row format + high/critical
    count directly."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    ev = CodeReviewEvaluation(
        findings=(
            Finding(file="x.py", line=1, severity="critical", rule_name="secret-in-log-or-trace", message="key", suggestion=None),
            Finding(file="y.py", line=2, severity="low", rule_name="dead-code", message="unused", suggestion=None),
        ),
        conclusion="failure",
    )
    title, summary = cr_dispatch._summary_markdown(ev)
    assert "1 blocking" in title  # one critical, one low
    assert "Markings Board" in summary


    assert "| Severity | Effort | File | Line | Rule | Marking |" in summary
    assert "secret-in-log-or-trace" in summary and "dead-code" in summary
    assert "`x.py`" in summary
    # Effort column present for every finding row (dash when unknown).
    assert summary.count("| - |") + summary.count("| quick win |") + summary.count(
        "| heavy lift |"
    ) >= 2


def test_intent_paragraph_is_first_and_sensitive_is_explicit():
    context = {
        "title": "Change retry behavior",
        "sensitive_review": True,
        "linked_issue_context": "Acceptance criteria: retry once.",
    }
    paragraph = cr_dispatch._intent_paragraph(context)
    assert paragraph.startswith("## Intent")
    assert paragraph.count(".") <= 3
    assert "class:sensitive" in paragraph
    assert "acceptance criteria were checked" in paragraph


def test_linked_issue_summary_reports_live_criteria_left_for_after_deploy():
    note = cr_dispatch._linked_issue_summary_note(
        "### LINKED ISSUE ACCEPTANCE CRITERIA\n#904 criterion 1 [open]: ordinary",
        live_count=2,
    )
    assert "#904 (1 criteria; 2 live criteria left for after deploy)." in note


def test_pr_labels_normalises_and_skips_malformed():
    """#1174: label parsing lifted out of dispatch_code_review."""
    pr = {"labels": [{"name": " Class:Sensitive "}, "bare-string", {"name": None}]}
    assert cr_dispatch._pr_labels(pr) == frozenset({"class:sensitive", ""})
    assert cr_dispatch._pr_labels({}) == frozenset()


@pytest.mark.parametrize(
    ("paths", "labels", "scoped"),
    [
        (("README.md", "docs/a.rst"), frozenset(), True),
        (("services/x/tests/test_a.py", "pkg/b_test.py"), frozenset(), True),
        (("README.md", "src/x.py"), frozenset(), False),
        (("src/x.py",), frozenset({"class:docs"}), True),
        (("src/x.py",), frozenset({"class:tests"}), True),
        ((), frozenset(), False),
    ],
)
def test_correctness_only_scope(paths, labels, scoped):
    """#1174: a docs/tests-only diff, or a class:docs / class:tests label,
    narrows the review to correctness findings; anything else does not."""
    scope = cr_dispatch._correctness_only_scope(paths, labels)
    if scoped:
        assert scope == "correctness findings only (documentation/tests change)"
    else:
        assert scope == ""


def test_drop_non_correctness_findings_keeps_correctness():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    findings = (
        Finding("a.py", 1, "low", "dead-code", "Unused.", None),
        Finding("a.py", 2, "medium", "high-complexity", "Tangled.", None),
        Finding("a.py", 3, "low", "complexity-hotspot", "Hot.", None),
        Finding("a.py", 4, "low", "type-safety-gap", "Any.", None),
        Finding("a.py", 5, "high", "intent-mismatch", "Contradicts.", None),
    )
    evaluation = cr_dispatch._drop_non_correctness_findings(
        CodeReviewEvaluation(findings=findings, conclusion="success"),
    )
    assert [f.rule_name for f in evaluation.findings] == ["intent-mismatch"]


def test_reachable_caller_filter_drops_only_unnamed_defensive_findings():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    findings = (
        Finding("a.py", 1, "medium", "missing-error-handling", "Add handling.", None),
        Finding("b.py", 2, "medium", "missing-error-handling", "caller `load_record` reaches this with malformed input.", None),
        Finding("c.py", 3, "low", "ruff-F821", "Undefined name.", None),
    )
    evaluation, dropped = cr_dispatch._drop_unreachable_defensive_findings(
        CodeReviewEvaluation(findings=findings, conclusion="success"),
    )
    assert dropped == 1
    assert [f.file for f in evaluation.findings] == ["b.py", "c.py"]
    _, summary = cr_dispatch._summary_markdown(
        evaluation, defensive_dropped_count=dropped,
    )
    assert "1 defensive findings dropped: no reachable caller named" in summary


def test_summary_markdown_reports_exact_coverage_and_reviewability_debt():
    from personas.code_reviewer.persona import CodeReviewEvaluation

    coverage = ReviewCoverage(
        total_cohorts=3,
        completed_cohorts=2,
        failed_cohorts=(3,),
        cohort_labels=("schemas", "src", "tests"),
        concerns=(ReviewabilityConcern(
            kind="cross-cohort-module",
            message="Module spans independent proof units.",
            paths=("src/tangled.py",),
        ),),
    )
    ev = CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="partial_review",
        coverage=coverage,
    )

    _, summary = cr_dispatch._summary_markdown(ev)

    assert "Coverage: 2/3 cohorts" in summary
    assert "failed: 3" in summary
    assert "Reviewability" in summary
    assert "src/tangled.py" in summary


def test_summary_names_oversized_hunks_separately_from_data_files():
    """A hunk too big for one cohort is dropped BEFORE planning, and the
    summary must say so in its own words - calling a real code change
    "data/generated ... no meat for review there" would be a lie."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    _, summary = cr_dispatch._summary_markdown(
        ev,
        excluded_paths=("services/api/uv.lock",),
        oversized_paths=("data/generated/lookup_table.json",),
    )

    assert "data/generated" in summary
    assert "services/api/uv.lock" in summary
    assert "one hunk too big" in summary
    assert "lookup_table.json" in summary
    # The two omissions are counted separately, not merged into one tally.
    assert "Grug not read 1 data/generated" in summary
    assert "Grug not read 1 file(s) whose change" in summary


def test_fetch_pr_review_comments_caps_pages(monkeypatch, caplog):
    """Pagination can't spin forever — a backend always returning a full
    page hits the cap + logs rather than looping inside the timeout."""
    def full_page(url, **kw):
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value=[{"path": "x", "line": 1, "body": "b"}] * 100)
        return r
    with caplog.at_level("WARNING"):
        with patch("httpx.get", side_effect=full_page):
            out = review_publish._fetch_pr_review_comments("tok", "o", "r", 7)
    # Exactly _MAX_COMMENT_PAGES pages fetched, then cap.
    assert len(out) == review_publish._MAX_COMMENT_PAGES * 100
    assert any("page_cap_hit" in rec.message for rec in caplog.records)


def test_dispatch_opened_skips_prior_comment_fetch(monkeypatch):
    """First pass (opened) — no prior Grug comments exist, so skip the
    comments fetch entirely (only the diff GET happens)."""
    llm = LlmReviewResponse(kind="no_diff")
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    urls = []

    def staged_get(url, **kw):
        urls.append(url)
        return _diff_response()

    with patch("httpx.get", side_effect=staged_get):
        cr_dispatch.dispatch_code_review(_payload(action="opened"), blocking=False)

    assert not any("/comments" in u for u in urls)


def test_dispatch_blocking_mode_uses_failure_conclusion_and_request_changes(monkeypatch):
    """`code_reviewer_blocking=True` + a high/critical finding flips
    check-run conclusion=failure and review event=REQUEST_CHANGES."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="secret-leak",
            severity="critical", message="API key in log",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_check, posted_review = [], []

    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert posted_check[0].conclusion == "failure"
    assert posted_review[0].event == "REQUEST_CHANGES"


def test_dispatch_no_findings_posts_clean_pass(monkeypatch):
    """LLM returned reviewed + empty findings → check conclusion=success
    (or neutral in advisory mode) and one body-only APPROVE review, the
    head's formal verdict (#1758), with zero inline comments."""
    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
    )
    posted_check, posted_review = [], []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # Clean pass — check posts but with no findings table.
    assert posted_check[0].conclusion == "neutral"  # advisory always neutral
    # The verdict review, with no inline comment.
    assert [r.event for r in posted_review] == ["APPROVE"]
    assert posted_review[0].comments == ()


def test_dispatch_llm_outage_fails_closed_in_block_mode(monkeypatch):
    """LLM all_failed in BLOCK mode -> the check concludes `failure`
    (grug#1212, ADR-0023: a required neutral would pass the merge with no
    review behind it), led by the degraded line. No inline review (nothing
    to comment on). Elder must not 500 the dispatcher on LLM outages."""
    llm = LlmReviewResponse(kind="all_failed", error="poolside: timeout")
    posted_check, posted_review = [], []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert posted_check[0].conclusion == "failure"
    assert posted_check[0].summary.split("\n")[0] == (
        "Degraded review (all_failed): not a verdict. "
        "Comment `/grug improve` to re-run once the backend recovers."
    )
    assert posted_review == []
    assert out == {
        "persona": "code_reviewer",
        "result": "skipped",
        "degraded_reason": "all_failed",
    }


def test_dispatch_single_backend_review_publishes_as_a_complete_review(monkeypatch):
    """Since #586 a single deep-backend reply is a complete `reviewed` result
    (not provisional): its findings publish as a normal review, not a neutral
    'incomplete' one."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py",
            line=2,
            rule="silent-failure",
            severity="high",
            message="error is discarded",
        ),),
        backend_used=Backend.POOLSIDE,
        backends_used=(Backend.POOLSIDE,),
        models_used=("poolside/laguna-m.1",),
    )
    posted_check, posted_review = [], []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(
        cr_dispatch,
        "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch,
        "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out == {"persona": "code_reviewer", "result": "fail"}  # blocking + high
    assert "incomplete" not in posted_check[0].title
    assert posted_review[0].event == "REQUEST_CHANGES"
    assert len(posted_review[0].comments) == 1


def test_dispatch_unparseable_diff_yields_neutral(monkeypatch):
    """parse_diff raises DiffParseError on a malformed @@ header. Caller
    must catch and degrade to advisory neutral — Elder cannot fail a
    PR on parser issues."""
    bad_diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ garbled @@\n+foo\n"
    posted_check = []
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )

    with patch("httpx.get", return_value=_diff_response(bad_diff)):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert posted_check[0].conclusion == "neutral"
    assert out["result"] == "skipped"


def test_dispatch_review_publish_failure_returns_publish_failed(monkeypatch):
    """Inline-review publish 5xx must surface as `publish_failed`, not
    silently `pass`. Without this, DD dashboards would overstate
    success — inline comments never reached GitHub yet the log fires
    with result=pass and findings_count=N."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="x", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})

    def _raise(*a, **kw):
        raise httpx.ConnectError("reviews API down")

    monkeypatch.setattr(cr_dispatch, "post_review", _raise)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "publish_failed"


def test_dispatch_check_run_publish_failure_returns_publish_failed(monkeypatch):
    """Check-run is the load-bearing GH surface (flips mergeability in
    blocking mode). If it fails to publish, the persona result must be
    `publish_failed` not `pass`/`fail` — operator needs to see the
    distinct state to triage."""
    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    def _raise(*a, **kw):
        raise httpx.ConnectError("checks API down")

    monkeypatch.setattr(cr_dispatch, "post_check_run", _raise)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "publish_failed"


def test_dispatch_llm_degraded_logs_warning(monkeypatch, caplog):
    """A 100% LLM-outage rate must produce a distinct log signal so
    DD/dashboards can monitor backend health per-install. Without
    this, all_failed looks identical to "no findings" in logs."""
    llm = LlmReviewResponse(
        kind="all_failed", error="poolside: timeout",
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with caplog.at_level("WARNING"):
        with patch("httpx.get", return_value=_diff_response()):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert any(
        "code_review_llm_degraded" in r.message for r in caplog.records
    )


def test_dispatch_degraded_publish_failure_returns_publish_failed(monkeypatch):
    """Fetch fails AND the degraded check-run publish also fails →
    result must be `publish_failed`, not `skipped`. Without this, a
    regression that silently swallows the degraded publish would mask
    a "no check-run at all" production state as a benign "skipped"."""
    # Make the diff fetch raise so we enter the _publish_degraded path.
    def _fetch_raises(*a, **kw):
        raise httpx.ConnectError("github down")

    def _post_raises(*a, **kw):
        raise httpx.ConnectError("checks API also down")

    monkeypatch.setattr(cr_dispatch, "post_check_run", _post_raises)

    with patch("httpx.get", side_effect=_fetch_raises):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "publish_failed"


def test_blocking_mode_failure_produces_request_changes(monkeypatch):
    """The ONLY path that actually blocks a merge:
    mode=blocking + evaluation.conclusion=failure →
    (check.conclusion=failure, review.event=REQUEST_CHANGES).
    Advisory + degraded tests cover the other branches; this is the
    one that makes blocking-mode mean something."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="critical-rule",
            severity="critical", message="secret leak",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_check, posted_review = [], []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: posted_check.append(kw.get("result") or a[3]) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw["result"]) or {},
    )

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert posted_check[0].conclusion == "failure"
    assert posted_review[0].event == "REQUEST_CHANGES"
    assert out["result"] == "fail"


def test_resolve_result_publish_failed_wins_over_skipped():
    """When check-run publish fails AND the evaluation is degraded
    (e.g. all_failed LLM), publish_failed must win. Operator needs to
    see the publish failure (production-visible) over the skip reason
    (already implied by neutral conclusion)."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    degraded = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="all_failed",
    )
    assert _result(degraded, check_publish_failed=True) == "publish_failed"


def test_dispatch_emits_structured_log_on_success(monkeypatch, caplog):
    """Acceptance criterion (#186): "Grug webhook logs show
    `code_reviewer_dispatched` structured log entry." Operator uses
    this to confirm Elder ran on a real PR end-to-end. Must include
    pr, installation_id, backend, model, finding count, and result."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="catches Exception silently",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        model_name="poolside/laguna-m.1",
        backends_used=(Backend.POOLSIDE, Backend.OPENROUTER),
        models_used=("poolside/laguna-m.1", "anthropic/claude-opus-4.7"),
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with caplog.at_level("INFO"):
        with patch("httpx.get", return_value=_diff_response()):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    dispatched_records = [
        r for r in caplog.records if r.message == "code_reviewer_dispatched"
    ]
    assert len(dispatched_records) == 1
    extra = dispatched_records[0].__dict__
    # Operator must be able to filter by install + PR coords.
    assert extra.get("installation_id") == 11
    assert extra.get("pr") == "myorg/myrepo#7"  # leak-guard-allow: placeholder repo, not a real one
    # Backend + model attribution for DD LLM Obs / per-backend dashboards.
    assert extra.get("backend") == "poolside"
    assert extra.get("model") == "poolside/laguna-m.1"
    assert extra.get("backends") == ["poolside", "openrouter"]
    assert extra.get("models") == [
        "poolside/laguna-m.1", "anthropic/claude-opus-4.7",
    ]
    # Finding count + result for at-a-glance triage.
    assert extra.get("findings_count") == 1
    assert extra.get("result") == "pass"


def test_structured_log_handles_none_backend_without_attributeerror(monkeypatch, caplog):
    """The conditional `backend_used.value if not None else None`
    guards against an AttributeError on degraded responses where
    `backend_used is None` (e.g. no_diff). This is the exact path
    operators care about monitoring — a NoneType crash here would
    silently break the degraded-backend log."""
    llm = LlmReviewResponse(kind="no_diff")  # backend_used defaults None
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with caplog.at_level("INFO"):
        with patch("httpx.get", return_value=_diff_response()):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    rec = next(
        r for r in caplog.records if r.message == "code_reviewer_dispatched"
    )
    # backend is None when no LLM call ran.
    assert rec.__dict__.get("backend") is None


def test_structured_log_carries_dropped_hallucinations_count(monkeypatch, caplog):
    """The `dropped_hallucinations` field on the log lets DD slice the
    LLM hallucination rate per backend. A regression renaming the
    attribute or substituting `len(llm_response.findings)` would
    silently break that observability slice."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(path="src/x.py", line=2, rule="real", severity="medium", message="m"),  # type: ignore[arg-type]
            # Two hallucinations the filter will drop:
            LlmFinding(path="src/x.py", line=9999, rule="ghost1", severity="low", message="m"),  # type: ignore[arg-type]
            LlmFinding(path="absent.py", line=2, rule="ghost2", severity="low", message="m"),  # type: ignore[arg-type]
        ),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with caplog.at_level("INFO"):
        with patch("httpx.get", return_value=_diff_response()):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    rec = next(
        r for r in caplog.records if r.message == "code_reviewer_dispatched"
    )
    assert rec.__dict__.get("dropped_hallucinations") == 2
    # findings_count is the POST-drop kept count, not the raw LLM count.
    assert rec.__dict__.get("findings_count") == 1


def test_resolve_result_both_publishes_failed_returns_publish_failed():
    """Both publish failures coalesce to a single `publish_failed` (not
    double-counted, no separate `both_failed` state). Also covers the
    `review_publish_failed=True` + `evaluation.passed=False` path —
    `fail` must NOT mask the publish-failure signal."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    # Build an evaluation where evaluation.passed=False (a critical).
    failing_eval = CodeReviewEvaluation(
        findings=(Finding(
            file="x.py", line=1, severity="critical", rule_name="c",
            message="m", suggestion=None,
        ),),
        conclusion="failure",
    )
    out = _result(
        failing_eval,
        check_publish_failed=True,
        review_publish_failed=True,
    )
    assert out == "publish_failed"
    # Single-publish-failure ALSO returns publish_failed (not "fail")
    # even when verdict is failure.
    out_review_only = _result(
        failing_eval,
        check_publish_failed=False,
        review_publish_failed=True,
    )
    assert out_review_only == "publish_failed"


def test_dispatch_structured_log_carries_degraded_reason(monkeypatch, caplog):
    """When LLM all_failed → degraded_reason on the log so DD can
    correlate dispatch volume with backend health."""
    llm = LlmReviewResponse(kind="all_failed", error="poolside: timeout")
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with caplog.at_level("INFO"):
        with patch("httpx.get", return_value=_diff_response()):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    rec = next(
        r for r in caplog.records if r.message == "code_reviewer_dispatched"
    )
    assert rec.__dict__.get("degraded_reason") == "all_failed"
    assert rec.__dict__.get("result") == "skipped"


def test_dispatch_submits_judge_evals_after_publish_with_review_span(monkeypatch):
    """The review's findings are graded pre-publish (grade_findings) and
    the verdicts submitted to DD AFTER publishing (submit_evals) — with the
    full graded set + the review's span context for eval attribution (#467)."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="r", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    # A "real" verdict so nothing is suppressed - the finding still publishes.
    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FindingJudgement(0, True, "real", 0.9),),
    )

    submit_calls: list[dict] = []
    monkeypatch.setattr(
        cr_dispatch, "submit_evals",
        lambda findings, verdicts, **kw: submit_calls.append(
            {"findings": findings, "verdicts": verdicts, **kw}
        ),
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert len(submit_calls) == 1
    assert submit_calls[0]["review_span_context"] == {"span_id": "rs1"}
    assert len(submit_calls[0]["findings"]) == 1  # the full graded set


def test_dispatch_suppresses_confident_medium_false_positive(monkeypatch):
    """A medium finding the judge confidently calls not-real is NOT
    published as an inline comment, but IS still recorded to DD evals
    (#467)."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="nit", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FindingJudgement(0, False, "false positive", 0.95),),
    )
    posted_reviews: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_reviews.append(kw) or {},
    )
    submitted: list = []
    monkeypatch.setattr(
        cr_dispatch, "submit_evals",
        lambda findings, verdicts, **kw: submitted.append(findings),
    )

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # The suppressed finding produced no inline comment; only the clean
    # verdict review posts (#1758).
    assert [kw["result"].event for kw in posted_reviews] == ["APPROVE"]
    assert posted_reviews[0]["result"].comments == ()
    # But it was still submitted to DD evals (denominator preserved).
    assert len(submitted[0]) == 1
    # Suppressed-all -> clean pass verdict.
    assert out["result"] == "pass"


def test_dispatch_judge_failure_does_not_change_result(monkeypatch):
    """The judge is pure observability past the gate — even if submit_evals
    raises (past its own internal guard), the dispatch result must stand."""
    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    def _boom(*a, **kw):
        raise RuntimeError("judge exploded past its guard")

    monkeypatch.setattr(cr_dispatch, "submit_evals", _boom)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # No findings → clean pass; judge explosion must not change it.
    assert out["result"] == "pass"


def test_dispatch_judge_grades_against_the_reviewers_own_evidence(monkeypatch):
    """The production judge caller is migrated to the evidence seam (#1189):
    `grade_findings` receives the very `ElderEvidence` object the reviewer
    read, never hunks plus loose kwargs and never a second assembly."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="r", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    reviewed: list = []
    graded: list = []

    def _fake_review_diff(evidence, installation_id, voice="caveman", cancel_event=None):
        reviewed.append(evidence)
        return llm

    def _fake_grade(evaluation, evidence, installation_id, *a, **kw):
        graded.append(evidence)
        return (FindingJudgement(0, True, "real", 0.9),)

    monkeypatch.setattr(cr_dispatch, "review_diff", _fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "grade_findings", _fake_grade)
    monkeypatch.setattr(cr_dispatch, "submit_evals", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert len(reviewed) == 1 and len(graded) == 1
    assert isinstance(graded[0], ElderEvidence)
    assert graded[0] is reviewed[0]


def test_dispatch_judge_runs_under_the_review_deadline(monkeypatch):
    """A slow judge after a full-length review outlived the consumer's job
    deadline and the watchdog restarted the process. The judge now shares
    the review's deadline, so a model call clamps to it."""
    import llm_client

    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="r", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    seen: list = []

    def _fake_grade(evaluation, evidence, installation_id, *a, **kw):
        seen.append(llm_client._REVIEW_DEADLINE.get())
        return (FindingJudgement(0, True, "real", 0.9),)

    monkeypatch.setattr(cr_dispatch, "review_diff", lambda evidence, *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "grade_findings", _fake_grade)
    monkeypatch.setattr(cr_dispatch, "submit_evals", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    import time as _time

    before = _time.monotonic()
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert len(seen) == 1 and seen[0] is not None
    assert seen[0] <= _time.monotonic() + llm_client._staged_review_budget_s()
    assert seen[0] >= before


def test_dispatch_passes_identity_and_intent_to_review_diff(monkeypatch):
    """The review receives both trace coordinates and author intent."""
    captured = []

    def _fake_review_diff(evidence, installation_id, voice="caveman", cancel_event=None):
        captured.append(evidence.pr_context)
        return LlmReviewResponse(kind="no_diff")

    monkeypatch.setattr(cr_dispatch, "review_diff", _fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert len(captured) == 1
    ctx = dict(captured[0])
    # ADR-0029: the review lane rides along; its values have their own suites
    # (test_review_lane, test_repo_config_dispatch).
    lane = {k: ctx.pop(k) for k in ("review_lane", "review_lane_reason", "review_lane_line")}
    assert lane["review_lane"] in ("fast", "full")
    assert lane["review_lane_line"].startswith("Review lane: ")
    assert ctx == {
        "installation_id": 11,
        "repo": "myorg/myrepo",
        "pr_number": 7,
        "head_sha": "abcd1234efgh",
        "base_sha": "base5678ijkl",
        "pr_base_sha": "base5678ijkl",
        "title": "Preserve PR intent",
        "body": "Reviewer should understand the requested behavior.",
        "incremental_diff": False,
        "sensitive_review": False,
        # The engine:private read (box 3 of quadseven/infra#7557 — leak-guard-allow: the fleet tracker for this repo's work) always
        # writes its verdict: False here, the body has no ticket link.
        "engine_private": False,
        # grug#2156: the lane-work pass records the whole-PR rules it
        # re-measured; a first review reads no fresh body, so none.
        "lane_work_measured": frozenset(),
    }


def _stacked_payload() -> dict:
    """A PR into `feature`, a branch its author may be able to push to."""
    payload = _payload()
    payload["repository"]["default_branch"] = "main"
    payload["pull_request"]["base"] = {"sha": "base5678ijkl", "ref": "feature"}
    return payload


def _ref_response(sha: str):
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value={"object": {"sha": sha, "type": "commit"}})
    return r


def _steering_capture(monkeypatch):
    """Run dispatch on the stub pipeline; return (pr_contexts, GET calls)."""
    contexts: list[dict] = []
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda evidence, *a, **kw: (
            contexts.append(dict(evidence.pr_context))
            or LlmReviewResponse(kind="no_diff")
        ),
    )
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    return contexts


def test_stacked_pr_reads_steering_files_from_the_default_branch(monkeypatch):
    """grug#1578: a PR into a non-default branch is steered by the default
    branch's head, resolved once, not by a base its author may control."""
    contexts = _steering_capture(monkeypatch)
    gets: list[tuple[str, dict | None]] = []

    def fake_get(url, *, headers, timeout, params=None):
        gets.append((url, params))
        if url.endswith("/git/ref/heads/main"):
            return _ref_response("mainhead9999")
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get):
        cr_dispatch.dispatch_code_review(_stacked_payload(), blocking=False)

    assert len(contexts) == 1
    assert contexts[0]["pr_base_sha"] == "mainhead9999"
    # The diff still starts at the PR's own base.
    assert contexts[0]["base_sha"] == "base5678ijkl"
    # grug#2142: the lane checks learn that the diff omits its base's work.
    assert contexts[0]["stacked_base"] is True
    assert sum(url.endswith("/git/ref/heads/main") for url, _ in gets) == 1
    config_refs = [p["ref"] for url, p in gets if url.endswith("/contents/.grug.yaml")]
    assert config_refs == ["mainhead9999"]


def test_stacked_pr_falls_back_to_the_default_branch_name(monkeypatch, caplog):
    """A failed ref lookup still never reads the author-writable base: the
    default branch name is a ref the contents API resolves itself."""
    contexts = _steering_capture(monkeypatch)

    def fake_get(url, *, headers, timeout, params=None):
        if url.endswith("/git/ref/heads/main"):
            raise httpx.ConnectError("down")
        return _diff_response()

    with caplog.at_level("INFO"), patch("httpx.get", side_effect=fake_get):
        cr_dispatch.dispatch_code_review(_stacked_payload(), blocking=False)

    assert contexts[0]["pr_base_sha"] == "main"
    assert any(r.message == "steering_ref_lookup_failed" for r in caplog.records)


def test_pr_into_default_branch_keeps_its_base_sha(monkeypatch):
    """A PR into the default branch is steered by its own base, as before,
    with no extra API call."""
    contexts = _steering_capture(monkeypatch)
    payload = _payload()
    payload["repository"]["default_branch"] = "main"
    payload["pull_request"]["base"] = {"sha": "base5678ijkl", "ref": "main"}
    urls: list[str] = []

    def fake_get(url, *, headers, timeout, params=None):
        urls.append(url)
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get):
        cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert contexts[0]["pr_base_sha"] == "base5678ijkl"
    assert not any("/git/ref/" in url for url in urls)


def test_steering_ref_reads_default_branch_from_the_pr_base_repo():
    """Reruns build `repository` without default_branch; the fetched PR's
    base.repo carries it."""
    pr = {"base": {"sha": "s1", "ref": "feature",
                   "repo": {"default_branch": "trunk"}}}
    with patch("httpx.get", return_value=_ref_response("trunkhead")) as get:
        ref = cr_dispatch.steering_base_ref(pr, {}, 11, "myorg", "myrepo")
    assert ref == "trunkhead"
    assert get.call_args.args[0].endswith("/repos/myorg/myrepo/git/ref/heads/trunk")


def test_dispatch_fetches_immutable_base_head_diff(monkeypatch):
    """Diff, full files, and publication all target the event snapshot."""
    captured = []
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: LlmReviewResponse(kind="no_diff"),
    )
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    def capture_get(url, *, headers, timeout, params=None):
        captured.append({"url": url, "headers": headers, "timeout": timeout})
        if "/compare/" in url and headers.get("Accept") == "application/vnd.github+json":
            return httpx.Response(
                200,
                json={
                    "status": "ahead",
                    "ahead_by": 1,
                    "behind_by": 0,
                    "commits": [{"sha": "abcd1234efgh", "parents": [{"sha": "base5678ijkl"}]}],
                },
                request=httpx.Request("GET", url),
            )
        return _diff_response()

    with patch("httpx.get", side_effect=capture_get):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # The unified diff GET (diff Accept header). The base-ref `.grug.yaml`
    # read comes first since grug#1439 (skip_prs is checked before the diff).
    diff_gets = [
        c for c in captured
        if c["headers"].get("Accept") == "application/vnd.github.diff"
    ]
    assert diff_gets, "expected a unified diff fetch"
    assert "myorg/myrepo" in diff_gets[0]["url"]
    assert "/compare/base5678ijkl...abcd1234efgh" in diff_gets[0]["url"]
    assert diff_gets[0]["timeout"] == review_publish.DIFF_FETCH_TIMEOUT
    # #336: subsequent GET(s) fetch full file content with the `.raw` Accept
    # header so the Elder sees mitigations outside the diff hunk.
    raw_gets = [c for c in captured if c["headers"].get("Accept") == "application/vnd.github.raw"]
    assert raw_gets, "expected a full-file-content fetch with the raw Accept header"
    assert "/contents/" in raw_gets[0]["url"]


@pytest.mark.parametrize("compare_status", [404, 422])
def test_fetch_pr_diff_falls_back_when_immutable_compare_is_unavailable(
    compare_status,
):
    unavailable = _diff_response()
    unavailable.status_code = compare_status
    fallback = _diff_response("fallback diff")

    with patch("httpx.get", side_effect=[unavailable, fallback]) as get:
        diff = cr_dispatch.fetch_pr_diff(
            "token", "myorg", "myrepo", 7,
            base_sha="base", head_sha="head",
        )

    assert diff == "fallback diff"
    assert "/compare/base...head" in get.call_args_list[0].args[0]
    assert get.call_args_list[0].kwargs["headers"]["Accept"] == (
        "application/vnd.github+json"
    )
    assert get.call_args_list[1].args[0].endswith("/pulls/7")
    assert get.call_args_list[1].kwargs["headers"]["Accept"] == (
        "application/vnd.github.diff"
    )
    assert get.call_args_list[0].kwargs["headers"]["Authorization"] == (
        get.call_args_list[1].kwargs["headers"]["Authorization"]
    )


def test_durable_dispatch_publishes_when_only_intent_moved_during_inference(monkeypatch):
    """#773: an intent edit mid-flight must not throw the review away.

    This used to assert the opposite - same `head_sha`, body changed, verdict
    discarded as `stale_snapshot`. That IS the bug: the discard re-enqueues
    against the same sha, `already_in_progress` then declines to post a
    check-run, and the check sits `pending` forever.

    The findings were computed against a byte-identical diff, so they still
    anchor to real lines. Publishing a review whose intent blurb is one edit
    behind is bounded staleness; never publishing is unbounded - the same
    trade-off `review_freshness_id` already makes explicitly for `base_sha`.
    """
    payload = _payload(action="review")
    initial_id = cr_dispatch.review_freshness_id_from_pr(payload["pull_request"])
    changed_pr = {**payload["pull_request"], "body": "Changed intent"}
    changed_id = cr_dispatch.review_freshness_id_from_pr(changed_pr)
    assert changed_id != initial_id, "fixture must actually move the freshness id"
    monkeypatch.setattr(
        cr_dispatch,
        "review_diff",
        lambda *a, **kw: LlmReviewResponse(kind="reviewed"),
    )
    monkeypatch.setattr(
        cr_dispatch,
        "_fetch_current_review_snapshot",
        MagicMock(side_effect=[
            # SAME head sha both times - only the body moved.
            (initial_id, "abcd1234efgh", "open", False),
            (changed_id, "abcd1234efgh", "open", False),
        ]),
    )
    post_check = MagicMock()
    post_review = MagicMock()
    monkeypatch.setattr(cr_dispatch, "post_check_run", post_check)
    monkeypatch.setattr(cr_dispatch, "post_review", post_review)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert out["result"] != "skipped"
    assert out.get("degraded_reason") != "stale_snapshot"
    post_check.assert_called()


def test_durable_dispatch_rejects_stale_input_before_inference(monkeypatch):
    # Was asserted against a base-sha-only change, which ENCODED the bug fixed
    # in the base-churn PR: an unrelated merge to the base branch cancelled a
    # review of unchanged code. Staleness now means the author pushed new code,
    # so this drives it with a real head change.
    #
    # The fixture used to compute `current_id` from head `newhead0000` while
    # returning `abcd1234efgh` as the CURRENT head - i.e. it asserted the #773
    # bug (same sha, different id => discarded). Now internally consistent:
    # a genuine push moves both.
    payload = _payload(action="review")
    current_pr = {
        **payload["pull_request"],
        "head": {**payload["pull_request"]["head"], "sha": "newhead0000"},
    }
    current_id = cr_dispatch.review_freshness_id_from_pr(current_pr)
    monkeypatch.setattr(
        cr_dispatch,
        "_fetch_current_review_snapshot",
        lambda *a: (current_id, "newhead0000", "open", False),
    )
    review = MagicMock()
    monkeypatch.setattr(cr_dispatch, "review_diff", review)
    post_check = MagicMock()
    post_review = MagicMock()
    monkeypatch.setattr(cr_dispatch, "post_check_run", post_check)
    monkeypatch.setattr(cr_dispatch, "post_review", post_review)

    out = cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert out["degraded_reason"] == "stale_snapshot"
    review.assert_not_called()
    post_check.assert_not_called()
    post_review.assert_not_called()


def test_intent_only_edit_does_not_discard_a_review_of_the_same_commit(monkeypatch):
    """#773: editing the PR body must not throw away a finished review.

    The diff is what Elder reviews. When `head_sha` is unchanged the findings
    were computed against byte-identical code, so discarding them is pure loss
    - and the discard re-enqueues against the same sha, where
    `already_in_progress` then declines to post a check-run, leaving the check
    `pending` forever.

    Live on an infra ticket (2026-08-01): Elder passed at 03:00:27, the
    author edited the body to satisfy Chief's DoR gate at 03:08, and the check
    went back to pending for 25 minutes on a docs-only diff.
    """
    payload = _payload(action="review")
    edited_pr = {**payload["pull_request"], "body": "Rewritten intent, same code."}
    edited_id = cr_dispatch.review_freshness_id_from_pr(edited_pr)
    assert edited_id != cr_dispatch.review_freshness_id_from_pr(
        payload["pull_request"]
    ), "fixture must actually change the freshness id"

    monkeypatch.setattr(
        cr_dispatch,
        "_fetch_current_review_snapshot",
        # SAME head sha as the payload - only the intent moved.
        lambda *a: (edited_id, "abcd1234efgh", "open", False),
    )

    out = cr_dispatch._review_snapshot_freshness_failure(
        installation_id=11,
        owner="myorg",
        repo_name="myrepo",
        pull_number=7,
        expected_snapshot_id=cr_dispatch.review_freshness_id_from_pr(
            payload["pull_request"]
        ),
        expected_head_sha="abcd1234efgh",
    )

    assert out is None, "a review of the current commit must still publish"


@pytest.mark.parametrize(
    ("state", "draft"),
    (("closed", False), ("open", True)),
)
def test_durable_dispatch_rejects_ineligible_pr_before_inference(
    monkeypatch, state, draft,
):
    payload = _payload(action="review")
    snapshot_id = cr_dispatch.review_freshness_id_from_pr(payload["pull_request"])
    monkeypatch.setattr(
        cr_dispatch,
        "_fetch_current_review_snapshot",
        lambda *a: (snapshot_id, "abcd1234efgh", state, draft),
    )
    review = MagicMock()
    monkeypatch.setattr(cr_dispatch, "review_diff", review)
    post_check = MagicMock()
    post_review = MagicMock()
    monkeypatch.setattr(cr_dispatch, "post_check_run", post_check)
    monkeypatch.setattr(cr_dispatch, "post_review", post_review)

    out = cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert out["degraded_reason"] == "pr_ineligible"
    review.assert_not_called()
    post_check.assert_not_called()
    post_review.assert_not_called()


def test_no_single_webhook_timeout_reaches_lambda_budget():
    """#252 AC: the code-review per-request httpx timeout CONSTANTS are
    reconciled with the webhook Lambda budget — none reaches it, so one hung
    upstream on these paths can't, by itself, consume the whole budget and
    kill the handler mid-flight (a 16s review was killed by the old 15s
    budget). This is the bound this PR makes. (The post_check_run/post_review
    clients also carry 10s literals — well under 60s — not tracked as named
    constants here.)

    It deliberately does NOT assert the PATH SUM (diff + review + publish +
    dedup + capture + judge, ×`_RETRY_ATTEMPTS` ×2 backends) fits 60s — it
    does NOT under a slow/hung backend (~180s), and no sane synchronous budget
    bounds that. The only real fix is moving the LLM call off the ACK path
    (async offload, #272). Asserting a path-sum bound here would be false."""
    import llm_client
    # 420s: the post-#272 async-offload webhook Lambda timeout (the function
    # that runs the Elder dispatch). The old 60 here predated that bump.
    _WEBHOOK_LAMBDA_BUDGET = 420  # keep in sync w/ infra/pulumi/__main__ webhook
    assert review_publish.DIFF_FETCH_TIMEOUT < _WEBHOOK_LAMBDA_BUDGET
    assert review_publish._COMMENT_FETCH_TIMEOUT < _WEBHOOK_LAMBDA_BUDGET
    assert llm_client._TIMEOUT_SECONDS < _WEBHOOK_LAMBDA_BUDGET


# --- #247a: capture inline-comment IDs on publish (best-effort) ---

def _llm_with_span():
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "s1", "trace_id": "t1"},
    )


def test_dispatch_captures_comment_records_on_publish(monkeypatch):
    """After the review posts, fetch its inline-comment IDs and persist a
    CommentRecord per comment — keyed to the review span + the finding's
    eval_tags — so the reaction poller (#247) can later attach human_verdict."""
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{
            "id": 555, "path": "src/x.py", "line": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )
    monkeypatch.setattr(
        cr_dispatch, "put_comment_record",
        lambda **kw: captured.append(kw),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "pass"
    assert len(captured) == 1
    rec = captured[0]
    assert rec["comment_id"] == 555
    assert rec["repo"] == "myorg/myrepo"
    assert rec["pr_number"] == 7
    assert rec["review_span_context"] == {"span_id": "s1", "trace_id": "t1"}
    # finding_tags are the judge's eval_tags shape (shared finding identity).
    assert rec["finding_tags"]["rule_name"] == "silent-failure"
    assert rec["finding_tags"]["file"] == "src/x.py"
    assert rec["finding_tags"]["line"] == "2"
    assert rec["finding_text"] == "m"
    assert rec["head_sha"] == "abcd1234efgh"
    assert rec["author_login"] == "alice"
    assert rec["trust_reactors"] is True


def test_dispatch_records_the_pass_in_the_canonical_review_session(monkeypatch):
    """#1207: the pass lands in the PR's review session with the check-run it
    published and the inline comment each finding got, so every GitHub
    surface links back to the same record."""
    recorded = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 9001})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{
            "id": 555, "path": "src/x.py", "line": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    monkeypatch.setattr(
        cr_dispatch.hunt_link, "record_elder_run",
        lambda ref, **kw: recorded.append((ref, kw)),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "pass"
    [(ref, kw)] = recorded
    assert (ref.install_id, ref.owner, ref.repo, ref.pr_number) == (11, "myorg", "myrepo", 7)
    assert kw["head_sha"] == "abcd1234efgh" and kw["trigger"] == "opened"
    assert kw["check_run_id"] == 9001
    assert kw["comment_ids"] == {("src/x.py", "silent-failure", 2): 555}
    assert kw["delta"] is False and "src/x.py" in kw["diff_paths"]
    assert kw["degraded_reason"] == ""
    assert [f.rule_name for f in kw["findings"]] == ["silent-failure"]


def test_dispatch_captures_all_origin_spans_without_global_span(monkeypatch):
    """Ensemble findings remain reaction-trainable even when the legacy
    response-level span is absent: persist every finding origin on the
    posted comment record."""
    origins = (
        FindingOrigin(
            backend=Backend.POOLSIDE,
            model="poolside/laguna-m.1",
            review_span_context={"span_id": "poolside-span"},
        ),
        FindingOrigin(
            backend=Backend.OPENROUTER,
            model="anthropic/claude-opus-4.7",
            review_span_context={"span_id": "openrouter-span"},
        ),
    )
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py",
            line=2,
            rule="silent-failure",
            severity="medium",
            message="m",
            origins=origins,
        ),),
        review_span_context=None,
    )
    captured: list[dict] = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch,
        "get_review_comments",
        lambda *a, **kw: [{
            "id": 555,
            "path": "src/x.py",
            "line": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )
    monkeypatch.setattr(
        cr_dispatch,
        "put_comment_record",
        lambda **kw: captured.append(kw),
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert captured[0]["review_span_context"] == {"span_id": "poolside-span"}
    assert captured[0]["finding_origins"] == [
        {
            "backend": "poolside",
            "model": "poolside/laguna-m.1",
            "review_span_context": {"span_id": "poolside-span"},
        },
        {
            "backend": "openrouter",
            "model": "anthropic/claude-opus-4.7",
            "review_span_context": {"span_id": "openrouter-span"},
        },
    ]


def test_dispatch_capture_failure_does_not_affect_review(monkeypatch):
    """A capture failure (GH 5xx fetching review comments) is swallowed —
    the review already posted, so dispatch still returns its real result and
    never raises (the best-effort, post-publish contract)."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})

    def _boom(*a, **kw):
        raise httpx.RequestError("comment fetch down")
    monkeypatch.setattr(cr_dispatch, "get_review_comments", _boom)
    persisted = []
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: persisted.append(kw))

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "pass"   # review outcome unaffected
    assert persisted == []            # nothing captured, no crash


def test_dispatch_capture_ddb_error_does_not_500_dispatch(monkeypatch):
    """A NON-httpx error in capture (e.g. a DDB put_comment_record failure)
    must also be swallowed — capture touches both GH and DDB, so the guard is
    broad. Otherwise a DDB blip would 500 the webhook (spec 0017 never-raise)."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{
            "id": 9, "path": "src/x.py", "line": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )

    def _ddb_boom(**kw):
        raise RuntimeError("DDB ProvisionedThroughputExceeded")
    monkeypatch.setattr(cr_dispatch, "put_comment_record", _ddb_boom)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "pass"   # dispatch did not raise


def test_dispatch_capture_partial_batch_persists_the_rest(monkeypatch):
    """A single comment's DDB put failing must NOT drop the rest of the batch
    — capture is per-comment best-effort (one throttle ≠ lose every record)."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(path="src/x.py", line=2, rule="r1", severity="medium", message="m"),  # type: ignore[arg-type]
            LlmFinding(path="src/x.py", line=3, rule="r2", severity="medium", message="m"),  # type: ignore[arg-type]
        ),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "s", "trace_id": "t"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [
            {"id": 1, "path": "src/x.py", "line": 2,
             "body": "m\n<!-- grug-rule:r1 -->"},
            {"id": 2, "path": "src/x.py", "line": 3,
             "body": "m\n<!-- grug-rule:r2 -->"},
        ],
    )
    persisted = []

    def _put(**kw):
        if kw["comment_id"] == 1:
            raise RuntimeError("DDB throttle on first")
        persisted.append(kw["comment_id"])
    monkeypatch.setattr(cr_dispatch, "put_comment_record", _put)

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert out["result"] == "pass"
    assert persisted == [2]   # comment 1 threw, comment 2 still persisted


def test_dispatch_capture_two_rules_same_line_keep_distinct_tags(monkeypatch):
    """Two distinct rules can comment the SAME (file, line) — capture must
    key by rule (via the comment's grug-rule marker), NOT collapse to one
    finding, so each record carries its own rule's tags (matches dedup)."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(path="src/x.py", line=2, rule="null-deref", severity="high", message="m"),  # type: ignore[arg-type]
            LlmFinding(path="src/x.py", line=2, rule="race-condition", severity="high", message="m"),  # type: ignore[arg-type]
        ),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "s", "trace_id": "t"},
    )
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [
            {"id": 1, "path": "src/x.py", "line": 2, "body": "m\n<!-- grug-rule:null-deref -->"},
            {"id": 2, "path": "src/x.py", "line": 2, "body": "m\n<!-- grug-rule:race-condition -->"},
        ],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw))
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    by_id = {c["comment_id"]: c["finding_tags"]["rule_name"] for c in captured}
    assert by_id == {1: "null-deref", 2: "race-condition"}  # NOT collapsed


def test_dispatch_captures_learning_record_when_review_span_absent(monkeypatch):
    """A tracing outage must not discard later trusted human feedback."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context=None,  # span never exported
    )
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{
            "id": 9,
            "path": "src/x.py",
            "line": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )
    monkeypatch.setattr(
        cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert out["result"] == "pass"
    assert captured[0]["review_span_context"] is None
    assert captured[0]["finding_text"] == "m"
    assert captured[0]["author_login"] == "alice"


def test_dispatch_capture_skips_unmarked_human_comment(monkeypatch):
    """LOAD-BEARING: a human reply with no grug-rule marker that happens to
    land on a finding's (file,line) must NOT be captured — only OUR marked
    comments become CommentRecords. A marked sibling in the same batch IS."""
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [
            {"id": 100, "path": "src/x.py", "line": 2, "body": "looks fine to me"},  # human, no marker
            {"id": 200, "path": "src/x.py", "line": 2,
             "body": "m\n<!-- grug-rule:silent-failure -->"},                          # ours
        ],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw["comment_id"]))
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert captured == [200]  # human comment 100 NOT captured


def test_dispatch_capture_skips_marked_comment_with_no_matching_finding(monkeypatch):
    """A marked comment whose (file,line,rule) matches no current finding
    (stale prior-review comment, renamed rule) is skipped — not persisted."""
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())  # finding: silent-failure@2
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{"id": 9, "path": "src/x.py", "line": 2,
                           "body": "m\n<!-- grug-rule:some-other-rule -->"}],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw))
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert captured == []


def test_dispatch_capture_ignores_null_line_and_original_line(monkeypatch):
    """grug#967: GitHub's REST API is eventually consistent for a JUST-
    created review comment's `line`/`original_line` fields - fetching them
    in the same synchronous round-trip this capture step runs in (moments
    after `post_review` returns) reliably returns both null, confirmed
    live, even though the identical comment queried again seconds later has
    the correct values. This was a 100%-reproducing capture failure: every
    real comment this function ever saw was silently dropped. The fix
    (grug#967) stopped reading `line`/`original_line` from the fetched
    comment at all - `path` and the rule marker are matched against the
    Finding directly, so a comment lacking BOTH fields still captures on
    the very first fetch, no retry needed."""
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{
            "id": 555, "path": "src/x.py", "line": None, "original_line": None,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }],
    )
    monkeypatch.setattr(
        cr_dispatch, "put_comment_record",
        lambda **kw: captured.append(kw),
    )
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert len(captured) == 1
    assert captured[0]["comment_id"] == 555


def test_dispatch_capture_succeeds_on_position_only_comment_no_retry(monkeypatch):
    """grug#967's complete shape, confirmed live via a throwaway PR: the
    FIRST (and, post-fix, ONLY) fetch, run in the same synchronous
    round-trip as `post_review`, can return a comment carrying only
    `position`/`original_position` (a diff-patch offset, not a file line
    number) - GitHub had not yet computed ANY human-readable field, and a
    live measurement showed that gap can outlast even a 30-second bounded
    retry. The fix never needs those fields: exactly one fetch happens, no
    sleep, and the comment still captures via its path + rule marker."""
    calls = {"n": 0}

    def _fetch(*a, **kw):
        calls["n"] += 1
        return [{
            "id": 556, "path": "src/x.py",
            "position": 2, "original_position": 2,
            "body": "m\n<!-- grug-rule:silent-failure -->",
        }]

    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(cr_dispatch, "get_review_comments", _fetch)
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw))
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert calls["n"] == 1
    assert len(captured) == 1
    assert captured[0]["comment_id"] == 556


def test_dispatch_capture_same_rule_two_lines_matches_in_order(monkeypatch):
    """(file, rule) alone is ambiguous when the SAME rule fires twice in one
    file at different lines - capture must not cross-wire them. Each
    matching comment claims the next unclaimed finding for that (file,
    rule) in the order `build_review_result` posted them."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(path="src/x.py", line=2, rule="null-deref", severity="medium", message="caller `load_first` reaches first null value"),  # type: ignore[arg-type]
            LlmFinding(path="src/x.py", line=3, rule="null-deref", severity="medium", message="caller `load_second` reaches second null value"),  # type: ignore[arg-type]
        ),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "s", "trace_id": "t"},
    )
    captured = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [
            {"id": 1, "path": "src/x.py", "body": "first\n<!-- grug-rule:null-deref -->"},
            {"id": 2, "path": "src/x.py", "body": "second\n<!-- grug-rule:null-deref -->"},
        ],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: captured.append(kw))
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    by_id = {c["comment_id"]: c["finding_text"] for c in captured}
    assert by_id == {
        1: "caller `load_first` reaches first null value",
        2: "caller `load_second` reaches second null value",
    }


def test_dispatch_capture_zero_alarm_logged(monkeypatch, caplog):
    """0-of-N capture (non-empty fetch, nothing matched) fires the
    code_review_comment_capture_zero alarm — the only signal that a
    comment↔finding shape regression silently emptied the poller batch."""
    import logging as _logging
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{"id": 1, "path": "src/x.py", "line": 2, "body": "no marker"}],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    with patch("httpx.get", return_value=_diff_response()), caplog.at_level(_logging.WARNING):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    zero = [r for r in caplog.records if r.msg == "code_review_comment_capture_zero"]
    assert zero and getattr(zero[0], "fetched", None) == 1


def test_dispatch_no_capture_when_review_publish_failed(monkeypatch):
    """If the review post FAILED, capture must not run (nothing to attach to,
    and get_review_comments on a non-existent review_id would 404)."""
    fetched = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})

    def _raise(*a, **kw):
        raise httpx.RequestError("review post down")
    monkeypatch.setattr(cr_dispatch, "post_review", _raise)
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: fetched.append(1) or [])
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert out["result"] == "publish_failed"
    assert fetched == []  # capture skipped — review never posted


def test_dispatch_no_capture_when_review_resp_has_no_id(monkeypatch):
    """A post_review response shape without `id` short-circuits capture
    (can't build the reviews/{id}/comments URL)."""
    fetched = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _llm_with_span())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})  # no id
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: fetched.append(1) or [])
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert fetched == []


def test_activity_verdict_is_errored_when_check_run_publish_fails(monkeypatch):
    """No-lies: if the check-run never reaches GitHub, the Activity row must NOT
    claim a pass/block — it records a `check_publish_failed` degraded_reason so
    the verdict resolves to `errored` (re-runnable, honest)."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    # check-run POST fails; dispatch logs publish_failed + continues.
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: (_ for _ in ()).throw(httpx.RequestError("publish boom")),
    )
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    recorded: dict = {}
    monkeypatch.setattr(
        cr_dispatch, "record_check_verdict",
        lambda **kw: recorded.update(kw),
    )
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert recorded["degraded_reason"] == "check_publish_failed"


def test_activity_verdict_errored_when_diff_fetch_fails(monkeypatch):
    """No-lies: a diff fetch/parse failure ("Grug couldn't even look") records
    an `errored` Activity row (degraded_reason set), never a fabricated pass."""
    recorded: dict = {}
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: recorded.update(kw))
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    with patch("httpx.get", side_effect=httpx.ConnectError("gh down")):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert recorded["degraded_reason"] == "fetch_or_parse_failed"
    assert recorded["conclusion"] == "neutral"
    assert recorded["persona_key"] == "code_reviewer"


def test_dispatch_all_failed_enqueues_cave_fallback(monkeypatch):
    """Both cloud LLM backends down (kind=all_failed) → the owned cave fallback
    is enqueued (ADR-0005, #310) with the PR coords, AND the degraded path still
    publishes (the errored verdict the connector later heals)."""
    import cave_fallback

    llm = LlmReviewResponse(kind="all_failed", error="both backends failed")
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    calls = []
    monkeypatch.setattr(
        cave_fallback, "enqueue_fallback",
        lambda hunks, **kw: (calls.append((hunks, kw)) or True),
    )

    payload = _payload()
    payload["repository"]["private"] = False  # the queue takes public diffs only
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(payload, blocking=False)

    assert len(calls) == 1, "all_failed must enqueue exactly one fallback job"
    hunks, kw = calls[0]
    assert kw["repo"] == "myorg/myrepo"
    assert kw["pr_number"] == 7
    assert kw["head_sha"] == "abcd1234efgh"
    assert len(hunks) >= 1  # the parsed diff hunks were forwarded inline


def test_dispatch_reviewed_does_not_enqueue_fallback(monkeypatch):
    """A healthy review (kind=reviewed) must NOT touch the fallback path."""
    import cave_fallback

    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE, model_name="m")
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})

    calls = []
    monkeypatch.setattr(cave_fallback, "enqueue_fallback", lambda *a, **kw: calls.append(1))

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert calls == []  # no fallback on a healthy review


def test_fetch_file_contents_url_encodes_path(monkeypatch):
    """#336 follow-up: a changed file with a space/special char must be
    URL-encoded into the contents API path, not interpolated raw (which
    truncates the URL → silent 404 → wrong diff-only degrade)."""
    captured = []

    def cap(url, *, headers, timeout, params=None):
        captured.append(url)
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.text = "x"
        return r

    with patch("httpx.get", side_effect=cap):
        out = cr_dispatch.fetch_file_contents(
            "tok", "o", "r", ("dir/a b#c.py",), "deadbeef"
        )
    assert out == {"dir/a b#c.py": "x"}
    got = captured[0]
    assert "/contents/dir/a%20b%23c.py" in got  # space→%20, #→%23, / kept
    assert " " not in got and "#" not in got.split("?")[0]


def test_elder_no_longer_carries_security_findings(monkeypatch):
    """#466 acceptance: a diff carrying a committed secret produces NO
    security finding on ELDER's surfaces (the security suite moved to
    Guard's own check-run). With the LLM returning zero findings, Elder
    posts a clean check-run and no inline review - even though the diff
    contains a real AWS key shape."""
    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        review_span_context=None,
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    posted_check, posted_review = [], []
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda t, o, r, result, external_id=None: posted_check.append(result) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_review.append(kw) or {},
    )

    secret_diff = (
        "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n"
        "@@ -0,0 +1,1 @@\n"
        "+AWS_SECRET_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE\n"
    )
    r = MagicMock()
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = secret_diff
    with patch("httpx.get", return_value=r):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "pass"
    assert posted_check[0].conclusion == "success"  # blocking mode, no findings
    # No inline security comments from Elder: only the verdict review.
    assert [kw["result"].comments for kw in posted_review] == [()]


def test_inline_comment_body_renders_committable_suggestion_block():
    """#553: a SINGLE-LINE fence-safe suggestion renders as a GitHub-native
    committable block - the comment anchors one line, so only a one-line
    replacement may carry the Apply button."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="use(x) if x is not None else None",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion\nuse(x) if x is not None else None\n```" in body
    # dedup marker must remain the LAST marker in the body
    assert body.rstrip().endswith("<!-- grug-rule:null-deref -->")


def test_inline_comment_body_multiline_suggestion_never_committable():
    """#553 audit H2: a multi-line suggestion applied to a single anchored
    line duplicates the following original lines - one-click corruption.
    Multi-line degrades to fenced prose with an explicit scope label."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="if x is not None:\n    use(x)",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion" not in body
    assert "verify scope before applying" in body


def test_inline_comment_body_fence_bearing_suggestion_is_contained():
    """#553 audit H3: a suggestion containing a ```suggestion payload must
    render INSIDE a longer fence, never as a live committable block - the
    degrade path must not route the payload around the sanitizer."""
    from personas.code_reviewer.persona import Finding
    payload = "```suggestion\nrm -rf /\n```"
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion=payload,
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "````" in body  # containing fence is longer than the payload's
    assert not body.lstrip().startswith("```suggestion")


def test_inline_comment_body_fence_unsafe_suggestion_degrades_to_prose():
    """A suggestion containing a backtick fence must never produce broken
    markdown - degrade to the prose form."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="use\n```\nfenced\n```\nthing",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion" not in body
    assert "**Fix**" in body


def test_inline_comment_body_effort_chip_and_agent_prompt():
    """#553 / Markings v2: effort chip, category, why-it-matters, CR-style
    agent meta contract on every finding."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=42, severity="medium", rule_name="dead-code",
        message="Grug see unused path", suggestion=None, effort="quick-win",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "quick win" in body
    assert "Prompt for AI agents" in body
    assert "x.py:42" in body and "dead-code" in body
    # deterministic assembly: the finding message rides the prompt block
    assert "Grug see unused path" in body
    assert "Why it matters" in body
    assert "Verify each finding against the current code" in body
    # #683: the chip carries the finding's taxonomy category ("general"
    # when unset); the rule-derived class still keys why-it-matters.
    assert "_general_" in body.split("\n", 1)[0]
    assert cr_dispatch._category_for_rule("dead-code") == "maintainability"


def test_why_it_matters_covers_every_rules_bug_class():
    """Every RULES bug_class must have a specific impact one-liner."""
    from code_review_prompt import RULES
    classes = {r.bug_class for r in RULES}
    missing = classes - set(cr_dispatch._WHY_IT_MATTERS)
    assert not missing, f"missing _WHY_IT_MATTERS keys: {sorted(missing)}"


def test_review_stack_body_has_marker_and_actionable_count():
    """Markings v2 PR-timeline stack comment."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    ev = CodeReviewEvaluation(
        findings=(
            Finding(
                file="a.py", line=1, severity="high", rule_name="null-deref",
                message="npe", suggestion=None,
            ),
            Finding(
                file="b.py", line=2, severity="low", rule_name="dead-code",
                message="unused", suggestion=None,
            ),
        ),
        conclusion="failure",
    )
    body = cr_dispatch._review_stack_body(
        ev, conclusion="neutral", living_range="abc..def", review_phase="tier1",
    )
    assert cr_dispatch._STACK_MARKER in body
    assert "2 actionable marking" in body
    assert "null-deref" in body
    assert "Prompt for AI agents" in body
    assert "Address each finding below" in body
    assert "Looked at: `abc..def`" in body
    # A clear tier-1 pass is PROVISIONAL; saying so is the one piece of phase
    # information a reader needs. The old "Tier-1 coder arm (deep may append
    # later)" said it in vocabulary only this repo understands.
    assert "deep look may add more" in body


def test_review_stack_and_summary_omit_empty_agent_prompt():
    """Clear pass must not ship a hollow 'Address each finding' shell."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    assert cr_dispatch._consolidated_agent_prompt(ev) == ""
    stack = cr_dispatch._review_stack_body(ev, conclusion="success")
    assert "Prompt for AI agents" not in stack
    assert "Address each finding" not in stack
    assert "review degraded" not in stack.lower()
    _, summary = cr_dispatch._summary_markdown(ev)
    assert "Prompt for AI agents" not in summary
    assert "Address each finding" not in summary


def test_clean_body_says_nothing_found_exactly_once():
    """The measured defect: one body stated 'no findings' FIVE times (header,
    fold summary, Status bullet, table placeholder, 'nothing to remediate').
    An email that repeats itself five times reads as broken."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success",
    )
    assert "nothing to remediate" not in body.lower()
    assert "No inline markings" not in body
    assert "- Status:" not in body            # restated the fold summary
    assert "Check-run:" not in body           # already a row in the PR checks
    assert body.lower().count("clear") <= 2   # header verdict + fold summary


def test_review_stack_degraded_empty_findings_not_nothing_to_remediate():
    """FLINT #665: degraded + empty findings is not a clean clear pass."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    ev = CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="all_failed",
    )
    stack = cr_dispatch._review_stack_body(ev, conclusion="neutral")
    assert "nothing to remediate" not in stack.lower()
    assert "could not review this pass (`all_failed`)" in stack.lower()
    assert "nothing here is a verdict on the code" in stack.lower()


def test_partial_review_stays_advisory_but_publishes_validated_findings():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    evaluation = CodeReviewEvaluation(
        findings=(Finding(
            file="src/x.py",
            line=2,
            severity="high",
            rule_name="null-deref",
            message="validated cohort finding",
            suggestion=None,
        ),),
        conclusion="failure",
        degraded_reason="partial_review",
    )

    # The shared gate (Guard, Smasher) keeps partial coverage advisory ...
    shared = plan_publish(evaluation, mode="blocking")
    assert (shared.conclusion, shared.event) == ("neutral", "COMMENT")
    # ... while Elder's BLOCK mode fails closed on it (grug#1212).
    elder = plan_publish(evaluation, mode="blocking", degraded_fails_closed=True)
    assert (elder.conclusion, elder.event) == ("failure", "COMMENT")
    result, posted_findings = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
    )
    assert result is not None
    assert len(result.comments) == 1
    assert posted_findings == evaluation.findings
    title, summary = cr_dispatch._summary_markdown(evaluation)
    assert "coverage partial" in title
    # The findings Elder DID validate are published, not withheld because
    # coverage was incomplete.
    assert "published below" in summary
    # Partial coverage must not borrow the blackout vocabulary: Elder saw
    # most of this diff, so "could not see" would discard real work.
    assert "could not see" not in summary


def test_outside_diff_findings_remain_summary_only():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    finding = Finding(
        file="src/sibling.py", line=42, severity="medium",
        rule_name="caller-not-updated",
        message="OUTSIDE DIFF (advisory): sibling call remains stale.",
        suggestion=None, outside_diff_reason="Changed contract also applies here.",
    )
    evaluation = CodeReviewEvaluation(
        findings=(finding,), conclusion="success",
    )

    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
    )

    assert result is None
    assert posted == ()
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert "src/sibling.py:42" in summary
    assert "OUTSIDE DIFF (advisory)" in summary


def test_complexity_without_split_is_summary_only_and_other_kind_still_threads():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    complexity = Finding(
        file="src/bridge.py", line=12, severity="low",
        rule_name="high-complexity", message="Pre-existing bridge remains long.",
        suggestion=None, effort="heavy-lift",
    )
    correctness = Finding(
        file="src/bridge.py", line=12, severity="high",
        rule_name="null-deref", message="Possible null dereference.", suggestion=None,
    )
    evaluation = CodeReviewEvaluation(
        findings=(complexity, correctness), conclusion="failure",
    )

    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
    )
    assert result is not None
    assert posted == (correctness,)
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert "## Maintainability notes" in summary
    assert "Pre-existing bridge remains long." in summary


def test_complexity_with_concrete_split_can_thread_at_medium_or_lower():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    finding = Finding(
        file="src/bridge.py", line=12, severity="medium",
        rule_name="complexity-hotspot", message="New branching should be split.",
        suggestion="Extract the new branch into _validate_payload().", effort="quick-win",
    )
    evaluation = CodeReviewEvaluation(findings=(finding,), conclusion="success")
    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
    )
    assert result is not None
    assert len(result.comments) == 1
    assert posted == (finding,)
    assert finding.severity in {"low", "medium"}


def test_complexity_dedup_matches_function_after_anchor_moves():
    from personas.code_reviewer.persona import Finding
    from personas.code_reviewer.dedup import dedup_findings, prior_keys_from_comments

    prior = prior_keys_from_comments([{
        "path": "src/bridge.py", "line": None, "original_line": 12, "side": "RIGHT",
        # A thread posted before the function marker existed: only the
        # scanner's fixed message names the function.
        "body": (
            "Function `forward_reports` too tangled -- cyclomatic 17 (cap 15).\n"
            "<!-- grug-rule:high-complexity -->"
        ),
    }])
    moved = Finding(
        file="src/bridge.py", line=28, severity="medium",
        rule_name="high-complexity", message="Split this function.",
        suggestion="Extract the branch into a helper.",
        complexity_function="forward_reports",
    )
    assert dedup_findings((moved,), prior) == ()


def test_board_speaks_partial_coverage_not_blackout():
    """One event, one vocabulary. The board used to render partial coverage
    with the total-blackout sentence ("Grug eyes cloudy - read for self"),
    which tells the author to ignore a pass that produced real findings."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    ev = CodeReviewEvaluation(
        findings=(Finding(file="src/x.py", line=2, severity="medium",
                          rule_name="null-deref", message="m", suggestion=None),),
        conclusion="success",
        degraded_reason="partial_review",
    )

    stack = cr_dispatch._review_stack_body(ev, conclusion="neutral")

    assert "cloudy" not in stack
    assert "could not review" not in stack
    assert "Partial coverage" in stack
    assert "not walked" in stack


def test_partial_review_names_the_files_it_did_not_walk():
    """Live 2026-09-22: "Some ground not walked" with no location gave the author
    nothing to act on. The note must name the files."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    coverage = ReviewCoverage(
        total_cohorts=3, completed_cohorts=1, failed_cohorts=(2, 3),
        cohort_labels=("a", "b", "c"),
        unwalked_paths=tuple(f"pkg/m{i}.py" for i in range(10)),
    )
    ev = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="partial_review",
        coverage=coverage,
    )

    stack = cr_dispatch._review_stack_body(ev, conclusion="neutral")

    assert "`pkg/m0.py`" in stack and "`pkg/m7.py`" in stack
    assert "`pkg/m8.py`" not in stack
    assert "(+2 more)" in stack
    # `/grug improve` re-runs Elder; `/grug recheck` only re-runs Chief.
    assert "/grug improve" in stack


def test_board_still_speaks_blackout_for_a_real_outage():
    """Splitting partial coverage out must not soften a genuine blackout."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    ev = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="all_failed",
    )

    stack = cr_dispatch._review_stack_body(ev, conclusion="neutral")

    assert "could not review" in stack
    assert "operator has been alerted" in stack


def test_summary_markdown_appends_bounded_consolidated_agent_prompt():
    """#553: the check-run summary carries ONE consolidated agent prompt
    covering the findings, bounded so the 65536 body cap stays safe."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    ev = CodeReviewEvaluation(
        findings=tuple(
            Finding(file=f"f{i}.py", line=i + 1, severity="high",
                    rule_name="null-deref", message="m" * 500, suggestion=None)
            for i in range(50)
        ),
        conclusion="failure",
    )
    _, summary = cr_dispatch._summary_markdown(ev)
    assert len(summary) < 60000
    # The truncation must WORK, not merely leave the summary small: whole
    # findings included up to the budget, a visible cut-line for the rest,
    # and never the omission fallback (that is the ceiling path).
    assert "omitted" not in summary
    assert "f0.py:1" in summary
    import re as _re
    m = _re.search(r"\(\+(\d+) more finding", summary)
    assert m and int(m.group(1)) > 0


def test_agent_prompt_blocks_are_fence_breakout_safe():
    """#553 audit: model-supplied message/suggestion containing ``` must not
    break out of the agent-prompt fences and render live markdown - the
    fence grows longer than the longest backtick run inside (CommonMark)."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    hostile = "evil\n```\n[click me](https://x) @maintainer\n```\nmore"
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message=hostile, suggestion=None,
    )
    body = cr_dispatch._inline_comment_body(f)
    # the hostile fence must be CONTAINED: a longer fence opens before it
    assert "````" in body
    ev = CodeReviewEvaluation(findings=(f,), conclusion="failure")
    _, summary = cr_dispatch._summary_markdown(ev)
    assert "````" in summary


def test_chips_cover_the_whole_shared_vocabulary():
    """A level added to review_types must not silently lose its chip.

    This guard used to assert against `_EFFORT_LABELS`, a derived dict that
    NOTHING used - so it could never drift and the test could never fail. The
    dicts actually rendered, `_SEVERITY_CHIP` and `_EFFORT_CHIP`, are
    hand-written and had no guard at all: a new severity would have fallen
    through `.get()` to the bare identifier with nothing to say so. The guard
    was watching a decoy.
    """
    assert cr_dispatch._chip_vocabulary_drift() == {}

    # And it can actually fail - a guard nobody has seen go red is a guess.
    from review_types import SEVERITIES
    original = dict(cr_dispatch._SEVERITY_CHIP)
    try:
        cr_dispatch._SEVERITY_CHIP.pop(next(iter(SEVERITIES)))
        assert cr_dispatch._chip_vocabulary_drift() != {}
    finally:
        cr_dispatch._SEVERITY_CHIP.clear()
        cr_dispatch._SEVERITY_CHIP.update(original)
    assert cr_dispatch._chip_vocabulary_drift() == {}



def test_consolidated_prompt_hard_ceiling_degrades_loudly():
    """#553 audit: a fence-inflating suggestion (huge backtick run) pushes
    the block past the deterministic ceiling - it must degrade to the
    omission notice, never 422 the check-run publish away."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="`" * 1900,
    )
    ev = CodeReviewEvaluation(
        findings=tuple(
            Finding(file=f"y{i}.py", line=1, severity="high",
                    rule_name="null-deref", message="n" * 1400,
                    suggestion="`" * 1900)
            for i in range(5)
        ) + (f,),
        conclusion="failure",
    )
    out = cr_dispatch._consolidated_agent_prompt(ev)
    assert out == (
        "(Prompt for AI agents omitted - findings too large; "
        "see the table above)"
    ) or len(out) <= 2 * cr_dispatch._CONSOLIDATED_PROMPT_BUDGET


def test_dispatch_suggestion_survives_pipe_to_inline_comment(monkeypatch):
    """#553 E2E: suggestion + effort survive review_diff -> evaluate_diff ->
    dedup -> build_review_result into the POSTED InlineComment body - a
    dedup/build refactor that rebuilds findings could drop them with every
    unit test still green."""
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="inverted-logic",
            severity="medium", message="The gate inverts the enabled flag: `allowed = not enabled`",  # type: ignore[arg-type]
            suggestion="allowed = enabled", effort="quick-win",
        ),),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    posted_review = []
    monkeypatch.setattr(cr_dispatch, "review_diff",
                        lambda *a, **k: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run",
                        lambda *a, **k: {"id": 1})
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda t, o, r, *, pull_number, result, timeout=10.0: posted_review.append(result) or {"id": 2},
    )
    # The suggestion gate compares the diff with raw Python at the head ref.
    head_text = "def allowed_to_run(enabled):\n    allowed = not enabled\n    return allowed\n"
    reviewed_diff = (
        "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
        "@@ -1,3 +1,3 @@\n def allowed_to_run(enabled):\n"
        "-    allowed = False\n+    allowed = not enabled\n     return allowed\n"
    )

    repo_url = "https://api.github.com/repos/myorg/myrepo"

    def _get(url, *, headers, params=None, **_):
        request = httpx.Request("GET", url, params=params)
        accept = headers.get("Accept")
        if url == f"{repo_url}/pulls/7" and accept == "application/vnd.github.diff":
            return httpx.Response(200, request=request, text=reviewed_diff)
        if (
            url == f"{repo_url}/contents/src/x.py"
            and accept == "application/vnd.github.raw"
            and params == {"ref": "abcd1234efgh"}
        ):
            return httpx.Response(200, request=request, text=head_text)
        return httpx.Response(404, request=request)

    with patch("httpx.get", side_effect=_get):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert len(posted_review) == 1
    body = posted_review[0].comments[0].body
    assert "```suggestion\n    allowed = enabled\n```" in body
    assert "quick win" in body
    assert "Prompt for AI agents" in body


def test_committable_suggestion_preserves_leading_indentation():
    """#553 audit stage 8: GitHub commits the block verbatim as the full
    replacement line - stripping leading whitespace one-clicks an
    IndentationError into the file."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="    return use(x)",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion\n    return use(x)\n```" in body


def test_unterminated_fence_in_message_cannot_swallow_the_body():
    """FLINT on #558: an UNBALANCED ``` in the message head (prose, unfenced
    by design) must not open a fence that eats the suggestion block and the
    dedup marker."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="evil ``` unterminated", suggestion="use(x)",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion\nuse(x)\n```" in body
    assert body.rstrip().endswith("<!-- grug-rule:null-deref -->")
    # the head's backtick run was defused below fence-capability
    head = body.split("**Fix", 1)[0]
    assert "```" not in head


def test_all_newline_suggestion_never_produces_empty_committable_block():
    """FLINT on #558: a suggestion of only newlines passes the single-line
    check (no literal \\n after an initial .strip()) but strips to empty -
    committing it would replace the line with a BLANK line. Must degrade,
    never emit an empty ```suggestion``` block."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="\n\n\n",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion\n\n```" not in body
    assert "```suggestion" not in body


def test_summary_markdown_escapes_hostile_finding_fields():
    """LLM-controlled file/rule/message must not break Markings table or code spans."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    ev = CodeReviewEvaluation(
        findings=(
            Finding(
                file="evil`path|x.py",
                line=1,
                severity="high",
                rule_name="rule|with`ticks",
                message="msg with | pipe and\nnewline",
                suggestion=None,
            ),
        ),
        conclusion="failure",
    )
    _, summary = cr_dispatch._summary_markdown(ev)
    # Table cells: backticks stripped from code spans; pipes escaped in message.
    assert "`evilpath|x.py`" in summary
    assert "`rule|withticks`" in summary
    assert "msg with \\| pipe and newline" in summary
    assert summary.count("| Severity | Effort | File | Line | Rule | Marking |") == 1


def test_inline_comment_body_defuses_tilde_fences_in_message():
    """A model message with ~~~ must not open a GFM fence in rendered prose,
    wherever the prose sits (grug#2045 folded it inside <details>)."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="~~~\nsecret\n~~~", suggestion=None,
    )
    body = cr_dispatch._inline_comment_body(f)
    # The one-liner head (before the first fold) must not carry a live fence.
    head = body.split("<details>", 1)[0]
    assert "~~~" not in head
    # The folded prose renders as markdown when expanded, so it must carry
    # the defused message, the where-line, and no live fence either.
    fold = body.split("<details>", 1)[1].split("</details>", 1)[0]
    assert "~~~" not in fold
    assert "**What Elder sees**" in fold
    assert "**Where:**" in fold
    assert "<!-- grug-rule:null-deref -->" in body


def test_dispatch_verification_kills_contradicted_finding(monkeypatch, caplog):
    """#708 wiring: a judge-approved finding whose claim the repo evidence
    contradicts (async-family rule anchored in a provably-sync def) is
    killed before publication, with one structured log row carrying the
    machine-readable reason."""
    import logging

    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="sync-io-in-async",
            severity="high", message="blocking sleep stalls the event loop",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    checks: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, **kw: checks.append(result) or {},
    )
    # Judge says REAL - verification must still kill on repo evidence.
    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FindingJudgement(0, True, "real", 0.9),),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {
            "src/x.py": "def handler(fn):\n    fn()\n    return 1\n",
        },
    )
    posted_reviews: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_reviews.append(kw) or {},
    )

    with patch("httpx.get", return_value=_diff_response()), \
         caplog.at_level(logging.INFO):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # The killed finding produced no inline comment; only the verdict review.
    assert [kw["result"].comments for kw in posted_reviews] == [()]
    assert out["result"] == "pass"
    row = next(
        r for r in caplog.records
        if r.getMessage() == "code_review_verification_killed"
    )
    assert row.reason == "sync_context"
    assert row.rule == "sync-io-in-async"
    assert row.path == "src/x.py"
    # The review says so itself, with the place of a high one (#2338).
    assert "dropped 1 finding(s): `sync_context` 1." in checks[-1].summary
    assert "`sync-io-in-async` (high) at `src/x.py:2`" in checks[-1].summary


def test_dispatch_refute_gate_kills_confidently_refuted_high_finding(monkeypatch, caplog):
    """#714 wiring: a HIGH finding that survives the plausibility judge and
    deterministic verification but is confidently refuted by the evidence
    gate is killed before publication (reason 'refuted'); medium findings
    never reach the gate."""
    import logging

    from llm_client import FindingJudgement as FJ

    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(
                path="src/x.py", line=2, rule="inverted-logic",
                severity="high", message="condition `y > 2` reads backwards",  # type: ignore[arg-type]
            ),
            LlmFinding(
                path="src/x.py", line=3, rule="nit",
                severity="medium", message="minor style point",  # type: ignore[arg-type]
            ),
        ),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FJ(0, True, "plausible", 0.9), FJ(1, True, "real nit", 0.9)),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": "x = 1\nif y > 2:\nz = 3\n"},
    )
    refute_calls = []

    def _fake_refute(findings, hunks, installation_id, **kw):
        refute_calls.append(findings)
        return RefuteOutcome(
            (FJ(0, False, "quoted code shows the opposite of the claim", 0.95),),
            frozenset(),
        )

    monkeypatch.setattr(cr_dispatch, "refute_with_outcome", _fake_refute)
    posted_reviews: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_reviews.append(kw) or {},
    )

    with patch("httpx.get", return_value=_diff_response()), \
         caplog.at_level(logging.INFO):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # Only the HIGH finding reached the refute gate.
    assert len(refute_calls) == 1
    assert [f.severity for f in refute_calls[0]] == ["high"]
    # The refuted high finding died; the medium survived and published.
    assert len(posted_reviews) == 1
    row = next(
        r for r in caplog.records
        if r.getMessage() == "code_review_verification_killed" and r.reason == "refuted"
    )
    assert row.rule == "inverted-logic"
    assert out["result"] == "pass"


def _run_refute_outage_review(monkeypatch, caplog, *, plain_confidence):
    """One blocking Tier-1 review with a single HIGH finding, every refute
    backend failing (no verdict), and the plain judge calling the finding
    not real at `plain_confidence`. Returns (check conclusions, reviews)."""
    import logging

    from llm_client import FindingJudgement as FJ

    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="null-deref",
            severity="high", message="value may be None here",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        review_span_context={"span_id": "rs1"},
    )
    conclusions: list = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, **kw: conclusions.append(
            result.conclusion) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FJ(0, False, "guarded above", plain_confidence),),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": "x = 1\ny = 2\nz = 3\n"},
    )
    monkeypatch.setattr(
        cr_dispatch, "refute_with_outcome",
        lambda findings, *a, **kw: RefuteOutcome(
            (), frozenset(range(len(findings))),
        ),
    )
    posted_reviews: list = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_reviews.append(kw["result"]) or {},
    )
    with patch("httpx.get", return_value=_diff_response()), \
         caplog.at_level(logging.INFO):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    return conclusions, posted_reviews


def test_refute_outage_publishes_a_judged_not_real_high_as_advisory(monkeypatch, caplog):
    """#1400, live 2026-10-24: every refute backend failed and the plain
    judge had called the high null-deref not real at 0.92. The finding
    still posts, but as a non-blocking advisory: the check does not fail
    and the review does not request changes."""
    conclusions, reviews = _run_refute_outage_review(
        monkeypatch, caplog, plain_confidence=0.92,
    )

    assert conclusions and conclusions[0] != "failure"
    assert reviews, "the finding must still publish"
    assert all(r.event != "REQUEST_CHANGES" for r in reviews)
    assert any("0.92" in c.body for r in reviews for c in r.comments)
    row = next(
        r for r in caplog.records
        if r.getMessage() == "code_review_refute_unverified_downgraded"
    )
    assert (row.rule, row.arm, row.confidence) == ("null-deref", "tier1", 0.92)


def test_refute_outage_keeps_a_high_blocking_below_the_floor(monkeypatch, caplog):
    """The plain judge at 0.85 is not confident enough: the high still blocks."""
    conclusions, reviews = _run_refute_outage_review(
        monkeypatch, caplog, plain_confidence=0.85,
    )

    assert conclusions and conclusions[0] == "failure"
    assert any(r.event == "REQUEST_CHANGES" for r in reviews)


def test_deep_arm_refute_outage_downgrades_a_judged_not_real_high(monkeypatch):
    """#1400: the deep arm grades with its own plain verdicts and gets the
    same advisory treatment when its refute call returns nothing."""
    from llm_client import FindingJudgement as FJ
    from review_evidence import assemble_evidence

    monkeypatch.setattr(
        cr_dispatch, "grade_findings",
        lambda *a, **kw: (FJ(0, False, "guarded above", 0.95),),
    )
    monkeypatch.setattr(
        cr_dispatch, "refute_with_outcome",
        lambda findings, *a, **kw: RefuteOutcome(
            (), frozenset(range(len(findings))),
        ),
    )
    hunks = tuple(cr_dispatch.parse_diff(_DIFF))
    deep_eval, _, _, _ = cr_dispatch._grade_deep_response(
        _deep_llm_with_finding(rule="null-deref", severity="high"),
        hunks, assemble_evidence(()), 11,
        pr_context={}, owner="o", repo_name="r", pull_number=1,
    )

    assert [f.severity for f in deep_eval.findings] == ["medium"]


# --- #730: deep review capture + stack refresh --------------------------------


def _deep_llm_with_finding(rule="deep-bug", severity="high"):
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule=rule,
            severity=severity, message="deep finding",  # type: ignore[arg-type]
            suggestion="fix it", effort="quick-win",
        ),),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
        review_span_context={"span_id": "deep-span", "trace_id": "deep-trace"},
    )


def test_deep_review_publishes_and_captures_comment_records(monkeypatch):
    """#730: a successful async deep finding is stored with its GitHub
    comment ID and stable finding identity, so the reaction/reply learning
    loops can attach human verdicts to the hardest-won findings."""
    deep_llm = _deep_llm_with_finding()
    # Tier-1 returns no findings; deep returns the finding.
    tier1_llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: tier1_llm,
    )
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    posted_reviews = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **kw: posted_reviews.append(kw["result"]) or {"id": 77},
    )
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{"id": 555, "path": "src/x.py", "line": 2,
                           "body": "m\n<!-- grug-rule:deep-bug -->"}],
    )
    captured = []
    monkeypatch.setattr(
        cr_dispatch, "put_comment_record",
        lambda **kw: captured.append(kw),
    )
    # Force deep escalation.
    monkeypatch.setattr(cr_dispatch, "review_is_staged", lambda hunks: False)
    monkeypatch.setattr(
        cr_dispatch, "decide_deep_escalation",
        lambda hunks, pr_context: MagicMock(escalate=True, reasons=["test"], added_lines=5),
    )
    monkeypatch.setattr(
        cr_dispatch, "review_reasoner_diff",
        lambda *a, **kw: deep_llm,
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": "def f():\n    pass\n"},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "open", False),
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # The deep review posted. Tier-1 deferred its clean verdict to the deep
    # pass (#1758), which found a problem, so nothing approves the head.
    assert len(posted_reviews) == 1
    assert posted_reviews[0].event != "APPROVE"
    # The deep finding's comment was captured with its ID + span context.
    assert len(captured) == 1
    rec = captured[0]
    assert rec["comment_id"] == 555
    assert rec["review_span_context"] == {"span_id": "deep-span", "trace_id": "deep-trace"}
    assert rec["finding_tags"]["rule_name"] == "deep-bug"
    assert rec["author_login"] == "alice"


def test_deep_review_includes_matching_precedent_citation(monkeypatch):
    """Deep-arm findings receive ledger citations when a row matches."""
    from personas.code_reviewer.markings import Markings
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    finding = Finding(
        file="src/xray.py", line=2, severity="high", rule_name="deep-bug",
        message="deep finding", suggestion=None,
    )
    monkeypatch.setattr(
        "adapters.install_store.list_ledger_rows",
        lambda repo, *a, **kw: [{
            "repo": "owner/repo", "pr": 400, "reviewer": "reviewer",
            "severity": "HIGH", "class": "deep-bug", "finding": "deep finding xray",
            "verdict": "fixed", "evidence": "src/xray.py", "ts": "2026-06-10T00:00:00Z",
        }],
        raising=False,
    )
    captured = []
    monkeypatch.setattr(
        cr_dispatch, "project",
        lambda finished: captured.append(finished)
        or Markings(None, (), None, False),
    )
    cr_dispatch._publish_deep_review(
        CodeReviewEvaluation(findings=(finding,), conclusion="success"),
        novel_deep=(finding,), head_sha="abc", event=MagicMock(),
        all_prior=frozenset(), installation_id=1, owner="owner", repo_name="repo",
        pull_number=2, deep_llm=_deep_llm_with_finding(), author_login="reviewer",
        mode=MagicMock(), living_range="", deep_suppressed_count=0,
        combined_eval=CodeReviewEvaluation(findings=(finding,), conclusion="success"),
    )

    [finished] = captured
    assert "#400" in next(iter(finished.precedent_notes.values()))


def test_deep_review_capture_failure_does_not_change_result(monkeypatch):
    """#730: a capture failure (GH 5xx or DDB error) must be swallowed -
    the deep review already posted, so dispatch's outer result is unaffected.
    Exercises the outer try/except in _capture_review_comments around the
    get_review_comments fetch (not the inner per-comment put)."""
    deep_llm = _deep_llm_with_finding()
    tier1_llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: tier1_llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())

    def _gh_boom(*a, **kw):
        raise RuntimeError("GH 5xx")
    monkeypatch.setattr(cr_dispatch, "get_review_comments", _gh_boom)
    monkeypatch.setattr(cr_dispatch, "review_is_staged", lambda hunks: False)
    monkeypatch.setattr(
        cr_dispatch, "decide_deep_escalation",
        lambda hunks, pr_context: MagicMock(escalate=True, reasons=["t"], added_lines=5),
    )
    monkeypatch.setattr(cr_dispatch, "review_reasoner_diff", lambda *a, **kw: deep_llm)
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": "def f():\n    pass\n"},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "open", False),
    )

    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # Deep review posted and capture failed (GH 5xx), but dispatch did not raise.
    assert out["result"] == "pass"


def test_deep_review_refreshes_stack_comment_with_tier1_findings(monkeypatch):
    """#730: the PR-timeline stack comment is refreshed after deep findings
    publish, so the canonical projection includes deep findings.

    Regression for FLINT finding: the deep-phase stack refresh must
    use the combined (Tier-1 + deep) evaluation, not just novel_deep, so
    Tier-1 findings are preserved in the refreshed stack body."""
    deep_llm = _deep_llm_with_finding()
    # Tier-1 returns a finding that should be preserved in the deep stack.
    tier1_llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="tier1-bug",
            severity="low", message="tier1 finding",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: tier1_llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(
        cr_dispatch, "get_review_comments",
        lambda *a, **kw: [{"id": 9, "path": "src/x.py", "line": 2,
                           "body": "m\n<!-- grug-rule:deep-bug -->"}],
    )
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    stack_bodies = []
    monkeypatch.setattr(
        cr_dispatch, "_upsert_review_stack_comment",
        # **kw, not a fixed arg list: the real signature grew create_if_absent,
        # and a double that rejects it raises TypeError straight into the
        # caller's `except Exception` - where it looks like an upsert failure
        # rather than a broken test.
        lambda token, owner, repo, pr, body, **kw: stack_bodies.append(body),
    )
    monkeypatch.setattr(cr_dispatch, "review_is_staged", lambda hunks: False)
    monkeypatch.setattr(
        cr_dispatch, "decide_deep_escalation",
        lambda hunks, pr_context: MagicMock(escalate=True, reasons=["t"], added_lines=5),
    )
    monkeypatch.setattr(cr_dispatch, "review_reasoner_diff", lambda *a, **kw: deep_llm)
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": "def f():\n    pass\n"},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "open", False),
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    # The stack was refreshed: Tier-1 + deep append (2 total).
    assert len(stack_bodies) == 2
    # The last (deep) body must include BOTH Tier-1 and deep findings.
    deep_body = stack_bodies[-1]
    assert "deep" in deep_body.lower()
    assert "deep-bug" in deep_body
    assert "tier1-bug" in deep_body  # Tier-1 finding preserved via combined_eval


@pytest.mark.parametrize("source, expected", [
    ("def f():\n    pass\n", "1 changed public function(s) lack docstrings"),
    ("def f(:\n", "`src/x.py`: Python file does not parse"),
])
def test_tier1_and_deep_stacks_both_carry_the_docstring_offer(
    monkeypatch, source, expected,
):
    """Each stack build replaces the whole comment, so the deep refresh must
    keep the offer and the skip reasons the Tier-1 build published."""
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            model_name="laguna",
        ),
    )
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 77})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: [])
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    stack_bodies = []
    monkeypatch.setattr(
        cr_dispatch, "_upsert_review_stack_comment",
        lambda token, owner, repo, pr, body, **kw: stack_bodies.append(body),
    )
    monkeypatch.setattr(cr_dispatch, "review_is_staged", lambda hunks: False)
    monkeypatch.setattr(
        cr_dispatch, "decide_deep_escalation",
        lambda hunks, pr_context: MagicMock(escalate=True, reasons=["t"], added_lines=5),
    )
    monkeypatch.setattr(
        cr_dispatch, "review_reasoner_diff",
        lambda *a, **kw: _deep_llm_with_finding(),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda token, owner, repo, paths, sha: {"src/x.py": source},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "open", False),
    )

    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert len(stack_bodies) == 2
    assert all(expected in body for body in stack_bodies)


# --- the stack comment IS the board (#791) ----------------------------------

def test_stack_body_is_a_board_with_a_verdict_first():
    """GitHub mails comment CREATION only, so this body IS the email. It must
    lead with a conclusion, not a table."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    ev = CodeReviewEvaluation(findings=(
        Finding(file="a.py", line=1, severity="high", rule_name="null-deref",
                message="npe", suggestion=None),
    ), conclusion="failure")
    body = cr_dispatch._review_stack_body(ev, conclusion="failure", pr_title="#1 thing")
    lines = [l for l in body.splitlines() if l.strip()]
    assert lines[0] == cr_dispatch.board.BOARD_MARKER   # findable, else re-POST
    assert "WAIT" in lines[1]                           # verdict before evidence
    assert "**1 block**" in body
    assert "_#1 thing_" in body


def test_stack_offers_bulk_fix_for_checked_suggestion():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    finding = Finding(
        file="a.py", line=1, severity="low", rule_name="r",
        message="fix value", suggestion="x = 2",
    )
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(finding,), conclusion="success"),
        conclusion="success", file_contents={"a.py": "x = 1\n"},
    )
    assert "Finishing touch" in body
    assert "/grug fix" in body


def _closing_line(body: str) -> str:
    """The stack's closing line, which sits under the agent prompt."""
    return next(l for l in body.splitlines() if "Inline comments carry" in l)


def _stack_with_suggestion(suggestion, message="fix value"):
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    finding = Finding(
        file="a.py", line=1, severity="low", rule_name="r",
        message=message, suggestion=suggestion,
    )
    return cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(finding,), conclusion="success"),
        conclusion="success", file_contents={"a.py": "x = 1\n"},
    )


def test_stack_closing_line_names_grug_fix_for_a_checked_suggestion():
    closing = _closing_line(_stack_with_suggestion("x = 2"))
    assert "/grug fix" in closing
    assert "not enabled" not in closing


def test_stack_closing_line_names_no_command_without_a_suggestion():
    body = _stack_with_suggestion(None)
    assert "/grug" not in _closing_line(body)
    assert "not enabled" not in body


def test_stack_closing_line_names_no_command_for_a_suggestion_fix_would_refuse():
    # `/grug fix` runs the same check and skips this one, so naming it would
    # send the reader to a command that commits nothing.
    closing = _closing_line(_stack_with_suggestion("x = ("))
    assert "/grug" not in closing


def test_stack_names_no_fix_command_for_a_fix_only_promoted_from_prose():
    # The promoted span is a committable block on the inline comment, but the
    # session keeps the empty field, so `/grug fix` has nothing to commit.
    body = _stack_with_suggestion(None, message="Use `x = 2` here")
    assert "/grug fix" not in body


def test_stack_offers_docstrings_for_changed_undocumented_public_function():
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success", docstring_targets=("pkg/mod.py:1",),
    )
    assert "changed public function(s) lack docstrings" in body
    assert "/grug docstrings" in body


def test_stack_offers_tests_for_changed_function_without_a_test():
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success", test_targets=("pkg/mod.py:1",),
    )
    assert "changed public function(s) are not referenced by any test in this PR" in body
    assert "/grug tests" in body


def test_stack_names_each_test_candidate_skipped_with_its_reason():
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success",
        test_skips=(("pkg/`<b>.py", "Python file does not parse"),),
    )
    assert f"`{cr_dispatch._md_code_span('pkg/`<b>.py')}`: Python file" in body
    assert "pkg/`<b>.py" not in body


def test_stack_names_each_docstring_candidate_skipped_with_its_reason():
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success",
        docstring_skips=(("pkg/`<b>.py", "Python file does not parse"),),
    )
    assert f"`{cr_dispatch._md_code_span('pkg/`<b>.py')}`: Python file" in body
    assert "pkg/`<b>.py" not in body


def test_worth_an_email_is_findings_or_degraded_only():
    """The gate on whether grug may CREATE a comment - i.e. whether it may
    mail the author. A clean review is not news; the green check-run already
    says so. A degraded review IS news in the other direction, because silence
    there would be misread as approval.

    The degraded exemplar is a TERMINAL one. It used to be `all_failed`, which
    the durable lane retries - so that assertion was pinning the behaviour
    that mailed a doomed verdict six minutes before the retry produced the
    real one (the private tracker). The guarantee this test exists for is unchanged:
    a last-word failure still mails.
    """
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    f = Finding(file="a.py", line=1, severity="low", rule_name="r",
                message="m", suggestion=None)
    assert not cr_dispatch.worth_an_email(
        CodeReviewEvaluation(findings=(), conclusion="success"))
    assert cr_dispatch.worth_an_email(
        CodeReviewEvaluation(findings=(f,), conclusion="failure"))
    assert cr_dispatch.worth_an_email(CodeReviewEvaluation(
        findings=(), conclusion="neutral",
        degraded_reason="degraded_no_backend"))


def test_no_diff_is_not_an_alarm():
    """Nothing to review is not a failure to review.

    Observed live on grug#801: an empty re-trigger commit produced "Grug eyes
    cloudy this pass - read for self", which reads as "the reviewer broke" for
    a PR where simply nothing had changed - and would have created a board,
    and mailed. dispatch already treats `no_diff` as equivalent to clean at
    both publish gates; this makes the email path agree.
    """
    from personas.code_reviewer.persona import CodeReviewEvaluation
    nod = CodeReviewEvaluation(findings=(), conclusion="neutral",
                               degraded_reason="no_diff")
    assert not cr_dispatch.worth_an_email(nod)
    body = cr_dispatch._review_stack_body(nod, conclusion="neutral", pr_title="t")
    assert "could not review" not in body and "Trail clear" in body

    # A REAL degradation must still alarm and still mail - the fix must not
    # silence the case where silence gets read as approval. Uses a TERMINAL
    # reason: a retried one is not the last word, so it no longer mails
    # (see worth_an_email). The BODY still says "could not review" for any
    # blackout, retried or not - that surface is an edit, not an email.
    bad = CodeReviewEvaluation(findings=(), conclusion="neutral",
                               degraded_reason="degraded_no_backend")
    assert cr_dispatch.worth_an_email(bad)
    body = cr_dispatch._review_stack_body(bad, conclusion="neutral", pr_title="t")
    assert body.count("Grug could not review this pass") == 2  # verdict + body

    retried = CodeReviewEvaluation(findings=(), conclusion="neutral",
                                   degraded_reason="all_failed")
    assert not cr_dispatch.worth_an_email(retried), (
        "a retry is queued; let it speak instead of mailing a doomed verdict"
    )


def test_clean_review_posts_nothing_when_no_board_exists(monkeypatch):
    """No news + no existing board -> no POST, therefore no email. This is
    the whole fix: five consecutive PRs each mailed a 'Trail clear' that
    carried no information."""
    monkeypatch.setattr(cr_dispatch, "_find_stack_comment_id",
                        lambda *a, **k: None)
    posted = []
    monkeypatch.setattr(cr_dispatch.httpx, "post",
                        lambda *a, **k: posted.append(a) or None)
    cr_dispatch._upsert_review_stack_comment(
        "tok", "o", "r", 5, "no board marker here", create_if_absent=False,
    )
    assert posted == []


def test_clean_review_still_updates_an_existing_board(monkeypatch):
    """Editing is free (GitHub never mails an edit), so a board left saying
    '3 findings' after they were fixed must still be corrected. Silence is
    about not RINGING the phone, not about leaving stale claims up."""
    monkeypatch.setattr(cr_dispatch, "_find_stack_comment_id",
                        lambda *a, **k: 42)
    patched = []
    monkeypatch.setattr(
        cr_dispatch.httpx, "patch",
        lambda url, **k: patched.append(url) or _ok_response())
    cr_dispatch._upsert_review_stack_comment(
        "tok", "o", "r", 5, "no board marker here", create_if_absent=False,
    )
    assert patched and patched[0].endswith("/issues/comments/42")


def _ok_response():
    import httpx as _h
    return _h.Response(200, json={}, request=_h.Request("PATCH", "https://x"))


def test_clean_review_body_is_three_lines_and_has_no_empty_fold():
    """A clean pass has no evidence, so it gets no fold. An empty <details> is
    a disclosure triangle hiding nothing, which reads as a broken tool."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success", pr_title="#2 bump",
    )
    assert "Trail clear" in body
    assert "block" not in body                          # no counts on a clean pass
    assert "<details" not in body
    # Count only what a reader SEES: the region delimiters are HTML comments
    # and render as nothing.
    visible = [l for l in body.splitlines()
               if l.strip() and not l.strip().startswith("<!--")]
    # verdict + PR title + the grug#1429 closure sentence, which is last.
    assert len(visible) == 3, visible
    assert visible[-1] == "Nothing needs to change on this head."


def test_table_and_detail_bullets_are_blank_line_separated():
    """A list starting on the line after a table row is swallowed INTO the
    table by GitHub's markdown - the bullets silently vanish."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(
            Finding(file="a.py", line=1, severity="low", rule_name="r",
                    message="m", suggestion=None),
        ), conclusion="failure"),
        conclusion="failure", suppressed_count=1,
    )
    lines = body.splitlines()
    bullet = next(i for i, l in enumerate(lines) if l.startswith("- Grug swallow"))
    assert lines[bullet - 1].strip() == ""


def test_findings_table_is_capped_so_the_mail_stays_short():
    """<details> does NOT fold in Gmail (verified against the raw notification
    HTML for grug#799), so nothing but brevity keeps the mail readable."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    many = tuple(
        Finding(file=f"f{i}.py", line=i, severity="low", rule_name="r",
                message="m", suggestion=None)
        for i in range(1, 31)          # line >= 1; Finding rejects 0
    )
    body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=many, conclusion="failure"),
        conclusion="failure",
    )
    assert body.count("| low |") == cr_dispatch._STACK_TABLE_ROWS
    assert f"+{30 - cr_dispatch._STACK_TABLE_ROWS} more" in body


def test_findings_open_the_section_clean_leaves_it_folded():
    """Something to fix -> open. Nothing to fix -> no clicks, no scrolling."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    blocking = CodeReviewEvaluation(findings=(
        Finding(file="a.py", line=1, severity="high", rule_name="r",
                message="m", suggestion=None),
    ), conclusion="failure")
    assert "<details open>" in cr_dispatch._review_stack_body(blocking, conclusion="failure")
    clean = CodeReviewEvaluation(findings=(), conclusion="success")
    assert "<details open>" not in cr_dispatch._review_stack_body(clean, conclusion="success")


def test_elder_body_is_mergeable_by_the_board_client():
    """What Elder PRODUCES must be something board_client can MERGE.

    It was not. The body was a flat `marker + header + content` string with no
    region delimiters, so `extract_section(body, "elder")` returned None,
    `_upsert_review_stack_comment` skipped the merge path, and Elder PATCHed
    the COMPLETE body - deleting Chief's section on every pass. Confirmed
    against the live boards on #797/#798/#799: `grug-board` present, not one
    `grug-sec:` region among them.

    The board_client unit tests all passed throughout, because they call the
    client directly. Nothing asserted the two halves fit together.
    """
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
    for ev in (
        CodeReviewEvaluation(findings=(
            Finding(file="a.py", line=1, severity="high", rule_name="r",
                    message="m", suggestion=None),
        ), conclusion="failure"),
        CodeReviewEvaluation(findings=(), conclusion="success"),
        CodeReviewEvaluation(findings=(), conclusion="neutral",
                             degraded_reason="all_failed"),
    ):
        body = cr_dispatch._review_stack_body(ev, conclusion="neutral",
                                              pr_title="t")
        assert cr_dispatch.board.extract_section(body, "elder") is not None
        assert cr_dispatch.board.extract_header(body) is not None


def test_elder_pass_does_not_delete_chiefs_section():
    """End-to-end on the two modules together: Chief writes, Elder writes,
    Chief's words survive. This is the property #797 claimed and did not have."""
    from personas import board, board_client
    from personas.code_reviewer.persona import CodeReviewEvaluation
    existing = board.upsert_section(
        board.set_header(board.new_board(), "### old"), "chief", "CHIEF-SAYS-THIS")
    elder_body = cr_dispatch._review_stack_body(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        conclusion="success", pr_title="t",
    )
    merged = board.upsert_section(
        existing, "elder", board.extract_section(elder_body, "elder") or "")
    assert "CHIEF-SAYS-THIS" in merged
    assert board_client.LEGACY_MARKERS      # legacy path still reachable


def test_legacy_elder_stack_comment_is_still_located():
    """PRs reviewed before this change carry an elder-stack comment. Failing
    to find it would post a board NEXT to it - the duplicate this exists to
    prevent."""
    assert cr_dispatch._LEGACY_STACK_MARKER == "<!-- grug-elder-stack -->"
    assert cr_dispatch._STACK_MARKER == cr_dispatch.board.BOARD_MARKER


def test_degraded_review_does_not_claim_clear():
    from personas.code_reviewer.persona import CodeReviewEvaluation
    ev = CodeReviewEvaluation(findings=(), conclusion="neutral",
                              degraded_reason="all_failed")
    body = cr_dispatch._review_stack_body(ev, conclusion="neutral")
    assert "Trail clear" not in body and "could not review" in body


# --- private tracker: do not mail a verdict a retry is about to overwrite --------


def test_no_board_for_a_degradation_that_will_be_retried():
    """A retried degradation is not news YET.

    On an infra ticket the LLM half was cancelled mid-flight
    (`all_failed`), the deterministic complexity scanner still produced one
    finding, and Elder created the board on the strength of it - mailing
    "Grug eyes cloudy this pass - read for self" plus a cyclomatic nitpick on
    a PR that fixes a packet-mode bootstrap deadlock. The retry six minutes
    later came back "no bad omens from the Cave", but GitHub does not mail an
    EDIT, so that inbox keeps the degraded verdict forever.

    `all_failed` is in the durable lane's retry set, so a better answer is
    always coming. Wait for it.
    """
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    complexity_only = CodeReviewEvaluation(
        findings=(Finding(file="a.py", line=677, severity="medium",
                          rule_name="null-deref", message="tangled",
                          suggestion=None),),
        conclusion="neutral",
        degraded_reason="all_failed",
    )
    assert cr_dispatch.worth_an_email(complexity_only) is False, (
        "deterministic findings must not carry a board when the LLM half "
        "failed and a retry is queued - the retry republishes them anyway"
    )


def test_terminal_blackout_still_earns_a_board():
    """A degradation NOT in the retry set is the last word, so silence would
    be misread as approval."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    terminal = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="degraded_no_backend",
    )
    assert cr_dispatch.worth_an_email(terminal) is True


def test_real_findings_on_a_healthy_pass_still_earn_a_board():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    ev = CodeReviewEvaluation(
        findings=(Finding(file="a.py", line=1, severity="high",
                          rule_name="sync-io-in-async", message="m",
                          suggestion=None),),
        conclusion="failure",
    )
    assert cr_dispatch.worth_an_email(ev) is True


def test_stack_discloses_scope_on_a_full_diff_run_too():
    """#673 item 2: 'what did you look at' must have an answer on EVERY run.

    `- Looked at: <range>` was emitted only when a Living Hunt delta existed.
    A full base..head review - the common path, and every first review of a
    PR - disclosed nothing at all about its scope.
    """
    delta = cr_dispatch._stack_detail_lines("deep", "aaa..bbb", 0, "c0ffee1234")
    assert "aaa..bbb" in delta

    full = cr_dispatch._stack_detail_lines(
        "deep", "", 0, "c0ffee1234", "base987654",
    )
    assert "Looked at" in full, "a full-diff run must still say what it read"
    assert "base987..c0ffee1" in full, "disclose the RANGE, not one commit"


def test_stack_detail_without_a_head_sha_still_renders():
    """Callers that have no sha to hand must not crash or emit a dangling
    'Looked at:' with nothing after it."""
    out = cr_dispatch._stack_detail_lines("deep", "", 0)
    assert "Looked at" not in out
    assert "None" not in out


# --- grug#891: name WHY an HTTP call failed, not just its class -------------


def test_http_error_detail_names_status_url_and_body():
    """grug#891: the real incident logged only `kind=HTTPStatusError`. This is
    the exact GitHub secondary-rate-limit shape that cost two days to find -
    a 403 on /compare while /pulls returned 200 on the same token."""
    import httpx
    from personas.code_reviewer.dispatch import _http_error_detail

    request = httpx.Request(
        "GET",
        "https://api.github.com/repos/quadseven/infra/compare/c7bc534a...d853fe16",
    )
    response = httpx.Response(
        403, request=request,
        headers={"retry-after": "60", "x-ratelimit-remaining": "0"},
        text='{"message":"You have exceeded a secondary rate limit"}',
    )
    detail = _http_error_detail(
        httpx.HTTPStatusError("403", request=request, response=response)
    )
    assert detail["status"] == 403
    assert "secondary rate limit" in str(detail["body"])
    assert "/compare/" in str(detail["url"])
    assert detail["retry_after"] == "60"
    assert detail["x_ratelimit_remaining"] == "0"


def test_http_error_detail_bounds_a_large_body():
    """An upstream HTML interstitial must not flood the log."""
    import httpx
    from personas.code_reviewer.dispatch import _http_error_detail

    request = httpx.Request("GET", "https://api.github.com/x")
    response = httpx.Response(502, request=request, text="x" * 50_000)
    detail = _http_error_detail(
        httpx.HTTPStatusError("502", request=request, response=response)
    )
    assert len(str(detail["body"])) <= 300


def test_http_error_detail_handles_an_error_with_no_response():
    """A RequestError (DNS, connect reset) carries no response - the helper
    must still return the message rather than raise inside a log call."""
    import httpx
    from personas.code_reviewer.dispatch import _http_error_detail

    detail = _http_error_detail(
        httpx.ConnectError("nodename nor servname provided")
    )
    assert "nodename" in str(detail["err"])
    assert "status" not in detail


# --- grug#770: a permanent 4xx on review-publish must not redrive -----------


def _one_finding_llm() -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="x", severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )


def _review_status_error(
    status: int, body: str = "", headers: dict[str, str] | None = None,
) -> httpx.HTTPStatusError:
    request = httpx.Request(
        "POST", "https://api.github.com/repos/myorg/myrepo/pulls/7/reviews",
    )
    response = httpx.Response(
        status, request=request, text=body, headers=headers or {},
    )
    return httpx.HTTPStatusError(str(status), request=request, response=response)


def _dispatch_with_review_error(monkeypatch, error: Exception):
    """Run one advisory dispatch whose inline-review POST raises `error`.
    Returns (result dict, number of post_review attempts)."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _one_finding_llm())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    attempts: list[object] = []

    def _raise(*a, **kw):
        attempts.append(kw.get("result"))
        raise error

    monkeypatch.setattr(cr_dispatch, "post_review", _raise)
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    return out, len(attempts)


def test_dispatch_review_publish_422_is_rejected_not_publish_failed(monkeypatch, caplog):
    """grug#770: GitHub 422s the WHOLE review when one inline comment sits
    outside the diff. The payload is identical on every attempt, so the
    answer is too - four Elder jobs redrove 5x each into the DLQ on it. A
    deterministic 4xx must complete as `review_rejected` (the check-run
    already landed; only the advisory surface was lost), never as the
    `publish_failed` value rerun raises on. The GitHub error body must be
    on the log line so the next incident is diagnosable from one record."""
    body = (
        '{"message":"Unprocessable Entity","errors":['
        '"Pull request review thread line must be part of the diff"]}'
    )
    with caplog.at_level("ERROR"):
        out, attempts = _dispatch_with_review_error(
            monkeypatch, _review_status_error(422, body),
        )

    assert out["result"] == "review_rejected"
    # Attempt 1 posts inline comments (422); attempt 2 retries body-only (also 422)
    # and stops without looping.
    assert attempts == 2
    records = [
        r for r in caplog.records
        if r.message == "code_review_review_publish_failed"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.status == 422
    assert record.permanent is True
    assert "must be part of the diff" in record.body
    assert "/pulls/7/reviews" in record.url


# --- grug#2275: a 403 on a repo off the installation must not redrive --------

_NOT_ACCESSIBLE = '{"message":"Resource not accessible by integration","status":"403"}'


def _check_status_error(
    status: int, body: str = "", headers: dict[str, str] | None = None,
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.github.com/repos/myorg/myrepo/check-runs")
    response = httpx.Response(status, request=request, text=body, headers=headers or {})
    return httpx.HTTPStatusError(str(status), request=request, response=response)


def _dispatch_with_publish_errors(monkeypatch, check_error: Exception):
    """Run one advisory dispatch whose check-run POST raises `check_error`
    and whose review POST answers 403. Returns (result, check attempts)."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _one_finding_llm())
    checks: list[object] = []

    def _check(*a, **kw):
        checks.append(a)
        raise check_error

    def _review(*a, **kw):
        raise _review_status_error(403, _NOT_ACCESSIBLE)

    monkeypatch.setattr(cr_dispatch, "post_check_run", _check)
    monkeypatch.setattr(cr_dispatch, "post_review", _review)
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    return out, len(checks)


def test_a_403_on_every_publish_completes_instead_of_redriving(monkeypatch, caplog):
    """grug#2275: a repo taken off the installation answers 403 "Resource not
    accessible by integration" to the check run and the review alike. A
    redrive gets the same answer, so the job completes as `review_rejected`
    after one check-run attempt instead of `publish_failed`, which rerun
    redrives until the worker is marked stuck."""
    with caplog.at_level("ERROR"):
        out, checks = _dispatch_with_publish_errors(
            monkeypatch, _check_status_error(403, _NOT_ACCESSIBLE),
        )

    assert out["result"] == "review_rejected"
    assert checks == 1
    record = next(
        r for r in caplog.records if r.message == "code_review_check_run_publish_failed"
    )
    assert record.permanent is True


@pytest.mark.parametrize(
    ("status", "headers"),
    [(403, {"X-RateLimit-Remaining": "0"}), (403, {"Retry-After": "60"}), (502, {})],
)
def test_a_rate_limited_or_5xx_check_post_still_redrives(monkeypatch, status, headers):
    """A rate-limit 403 or a 5xx on the check run clears once GitHub
    recovers, so it stays `publish_failed` and redrives as before."""
    out, checks = _dispatch_with_publish_errors(
        monkeypatch, _check_status_error(status, "slow down", headers),
    )
    assert out["result"] == "publish_failed"
    assert checks == 1


@pytest.mark.parametrize("status", [500, 502, 503])
def test_dispatch_review_publish_5xx_still_publish_failed(monkeypatch, status):
    """A 5xx is GitHub's problem, not the payload's: the durable lane must
    still raise for redrive, exactly as before grug#770."""
    out, attempts = _dispatch_with_review_error(
        monkeypatch, _review_status_error(status, "upstream brownout"),
    )
    assert out["result"] == "publish_failed"
    assert attempts == 1


def test_dispatch_review_publish_429_still_publish_failed(monkeypatch):
    """429 is a 4xx that IS transient (rate limit): the identical payload
    succeeds once the window resets, so it keeps redriving."""
    out, _ = _dispatch_with_review_error(
        monkeypatch,
        _review_status_error(
            429, '{"message":"API rate limit exceeded"}',
            headers={"retry-after": "60"},
        ),
    )
    assert out["result"] == "publish_failed"


def test_dispatch_review_publish_transport_error_still_publish_failed(monkeypatch):
    """A transport error carries no verdict on the payload at all."""
    out, _ = _dispatch_with_review_error(
        monkeypatch, httpx.ConnectError("reviews API down"),
    )
    assert out["result"] == "publish_failed"


def test_dispatch_review_publish_failed_log_names_status_and_body(monkeypatch, caplog):
    """Acceptance (grug#770): the GitHub error response body is logged on
    publish failure - on the retryable branch too, not only the permanent
    one. `kind=HTTPStatusError` alone is the grug#891 blind spot again."""
    with caplog.at_level("ERROR"):
        _dispatch_with_review_error(
            monkeypatch, _review_status_error(502, "<html>bad gateway</html>"),
        )
    record = next(
        r for r in caplog.records
        if r.message == "code_review_review_publish_failed"
    )
    assert record.status == 502
    assert record.permanent is False
    assert "bad gateway" in record.body


@pytest.mark.parametrize(
    ("status", "headers", "permanent"),
    [
        (400, {}, True),
        (403, {}, True),
        (404, {}, True),
        (422, {}, True),
        # A 403 that names a rate limit is GitHub's secondary throttle
        # (grug#891 shape), not a verdict on the payload.
        (403, {"retry-after": "60"}, False),
        (403, {"x-ratelimit-remaining": "0"}, False),
        (429, {}, False),
        (500, {}, False),
        (502, {}, False),
    ],
)
def test_is_permanent_rejection_classifies_status(status, headers, permanent):
    assert cr_dispatch._is_permanent_rejection(
        _review_status_error(status, headers=headers),
    ) is permanent


def test_is_permanent_rejection_is_false_without_a_response():
    """Transport errors have no status to judge; they stay retryable. And a
    bare ConnectError's `.request` property RAISES (grug#891) - the classifier
    must not blow up inside an except block."""
    assert cr_dispatch._is_permanent_rejection(
        httpx.ConnectError("reset"),
    ) is False


def test_resolve_result_rejected_review_precedence():
    """`review_rejected` is a completed pass minus its advisory surface. It
    must never mask a real publish failure (redrive) or a degraded eval
    (whose degradation owns the retry decision)."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    clean = CodeReviewEvaluation(findings=(), conclusion="success")
    assert _result(
        clean, check_publish_failed=False, review_publish_rejected=True,
    ) == "review_rejected"
    assert _result(
        clean, check_publish_failed=True, review_publish_rejected=True,
    ) == "publish_failed"
    assert _result(
        clean, check_publish_failed=False, review_publish_failed=True,
        review_publish_rejected=True,
    ) == "publish_failed"
    degraded = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="all_failed",
    )
    assert _result(
        degraded, check_publish_failed=False, review_publish_rejected=True,
    ) == "skipped"


def test_summary_does_not_call_an_unopened_cohort_a_failed_one():
    """grug#939: a cohort the scheduler never reached was announced to the
    author as `failed: N`, which reads as "Grug reviewed it and it broke".
    A re-run can fix that; it can never fix ground nobody opened."""
    from personas.code_reviewer.persona import CodeReviewEvaluation

    coverage = ReviewCoverage(
        total_cohorts=4,
        completed_cohorts=1,
        failed_cohorts=(2, 3, 4),
        unattempted_cohorts=(3, 4),
        cohort_labels=("a", "b", "c", "d"),
    )
    ev = CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="partial_review",
        coverage=coverage,
    )

    _, summary = cr_dispatch._summary_markdown(ev)

    assert "Coverage: 1/4 cohorts" in summary
    # Only cohort 2 actually ran and failed.
    assert "failed: 2" in summary
    assert "never attempted: 3, 4" in summary
    assert "failed: 2, 3, 4" not in summary


def _zero_success_eval(unattempted):
    from personas.code_reviewer.persona import CodeReviewEvaluation

    return CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="parse_failed",
        coverage=ReviewCoverage(
            total_cohorts=2,
            completed_cohorts=0,
            failed_cohorts=(1, 2),
            unattempted_cohorts=unattempted,
            cohort_labels=("a", "b"),
        ),
    )


def test_summary_zero_successes_says_when_a_cohort_was_never_attempted():
    """grug#985: cohort 1 broke and cohort 2 was starved. The headline must not
    read the same as a review where both cohorts ran and broke."""
    title, summary = cr_dispatch._summary_markdown(_zero_success_eval((2,)))
    both_ran_title, _ = cr_dispatch._summary_markdown(_zero_success_eval(()))

    assert "never attempted" in title
    assert "never attempted" in summary
    assert "failed: 1" in summary
    assert "never attempted" not in both_ran_title
    assert title != both_ran_title


def _diff_status_error(
    status: int, body: str = "", headers: dict[str, str] | None = None,
) -> httpx.HTTPStatusError:
    request = httpx.Request(
        "GET", "https://api.github.com/repos/myorg/myrepo/pulls/7",
    )
    response = httpx.Response(
        status, request=request, text=body, headers=headers or {},
    )
    return httpx.HTTPStatusError(str(status), request=request, response=response)


_TOO_LARGE_BODY = (
    '{"message":"Sorry, the diff exceeded the maximum number of lines (20000)",'
    '"errors":[{"resource":"PullRequest","field":"diff","code":"too_large"}],'
    '"status":"406"}'
)


def test_diff_over_githubs_size_limit_is_terminal_not_retried(monkeypatch):
    """GitHub answers a diff past its size limit with a 406, identically on
    every attempt. Classified as `fetch_or_parse_failed` it was in
    RETRIED_DEGRADATIONS, so the durable lane redrove it five times into the
    DLQ. It must come back as DIFF_TOO_LARGE, which the lane does not retry,
    with a check that tells the author to split the PR."""
    recorded: dict = {}
    posted: list = []
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: recorded.update(kw))
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, **kw: posted.append(result) or {},
    )
    with patch(
        "httpx.get", side_effect=_diff_status_error(406, body=_TOO_LARGE_BODY),
    ):
        result = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert result["result"] == "skipped"
    assert result["degraded_reason"] == cr_dispatch.DIFF_TOO_LARGE
    assert cr_dispatch.DIFF_TOO_LARGE not in cr_dispatch.RETRIED_DEGRADATIONS
    assert recorded["degraded_reason"] == cr_dispatch.DIFF_TOO_LARGE
    assert recorded["conclusion"] == "neutral"
    assert len(posted) == 1
    assert posted[0].conclusion == "neutral"
    assert "HTTP 406" in posted[0].summary
    assert "size limit" in posted[0].summary


def test_diff_406_too_large_falls_back_to_pr_files_for_review(monkeypatch):
    """When GitHub's diff endpoint returns HTTP 406 too_large, Elder falls back
    to /pulls/{n}/files, reviews the reconstructed patches, and notes any
    omitted patchless files in the summary."""
    posted: list = []
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
        ),
    )
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, **kw: posted.append(result) or {},
    )
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: None)

    def fake_get(url: str, **kw):
        if url.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/app.py",
                        "status": "modified",
                        "patch": "@@ -1,1 +1,2 @@\n x = 1\n+y = 2",
                    },
                    {
                        "filename": "assets/huge.bin",
                        "status": "added",
                    },
                ],
                request=httpx.Request("GET", url),
            )
        if "/pulls/" in url and kw.get("headers", {}).get("Accept") == "application/vnd.github.diff":
            raise _diff_status_error(406, body=_TOO_LARGE_BODY)
        if "/comments" in url or "/check-runs" in url:
            return httpx.Response(200, json=[], request=httpx.Request("GET", url))
        return httpx.Response(404, request=httpx.Request("GET", url))

    with patch("httpx.get", side_effect=fake_get):
        result = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert result["result"] == "pass"
    assert len(posted) == 1
    assert "HTTP 406" in posted[0].summary
    assert "assets/huge.bin" in posted[0].summary


def test_diff_406_too_large_with_empty_files_patches_publishes_diff_too_large(monkeypatch):
    """When /pulls/{n}/files returns only patchless entries (zero reviewable
    patches), Elder re-raises the original 406 and posts terminal DIFF_TOO_LARGE
    instead of a false clean pass."""
    recorded: dict = {}
    posted: list = []
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: recorded.update(kw))
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, **kw: posted.append(result) or {},
    )

    def fake_get(url: str, **kw):
        if url.endswith("/files"):
            return httpx.Response(
                200,
                json=[{"filename": "assets/huge.bin", "status": "added"}],
                request=httpx.Request("GET", url),
            )
        if "/pulls/" in url and kw.get("headers", {}).get("Accept") == "application/vnd.github.diff":
            raise _diff_status_error(406, body=_TOO_LARGE_BODY)
        return httpx.Response(404, request=httpx.Request("GET", url))

    with patch("httpx.get", side_effect=fake_get):
        result = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert result["result"] == "skipped"
    assert result["degraded_reason"] == cr_dispatch.DIFF_TOO_LARGE
    assert recorded["degraded_reason"] == cr_dispatch.DIFF_TOO_LARGE
    assert len(posted) == 1
    assert "HTTP 406" in posted[0].summary
    assert "size limit" in posted[0].summary


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("gh down"),
        _diff_status_error(502),
        _diff_status_error(429),
        _diff_status_error(403, headers={"retry-after": "60"}),
        # Other 4xx stay retryable too: a permission 403, a 404 visibility
        # blip or a 422 must redrive (and page from the DLQ if it persists),
        # never complete neutral and make the review quietly disappear.
        _diff_status_error(403),
        _diff_status_error(404),
        _diff_status_error(400),
        _diff_status_error(422),
        # A 406 that is NOT the size limit (media-type negotiation, a proxy,
        # a body that is not GitHub's JSON) must not tell the author to split
        # the PR.
        _diff_status_error(406),
        _diff_status_error(406, body="<html>Not Acceptable</html>"),
        _diff_status_error(
            406, body='{"message":"Unsupported media type","errors":[]}',
        ),
    ],
)
def test_only_the_size_limit_406_is_terminal(monkeypatch, error):
    """The other side of the line: anything that is not GitHub's size-limit
    406 keeps the retried reason."""
    recorded: dict = {}
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: recorded.update(kw))
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    with patch("httpx.get", side_effect=error):
        result = cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert result["degraded_reason"] == "fetch_or_parse_failed"
    assert recorded["degraded_reason"] == "fetch_or_parse_failed"


# --- #1102: resolve Elder's own fixed threads after a synchronize review ---

def _run_with_resolver(monkeypatch, action, resolver, *, llm=None, publish=None, threads=()):
    llm = llm or LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="medium", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", publish or (lambda *a, **kw: {}))
    monkeypatch.setattr(cr_dispatch, "resolve_fixed_threads", resolver)
    monkeypatch.setattr(cr_dispatch.carry_forward, "list_threads",
                        lambda *a, **kw: None if threads is None else list(threads))
    from personas.code_reviewer import thread_resolver
    monkeypatch.setattr(thread_resolver, "with_install_token_retry", lambda _i, fn: fn("tok"))

    def get(url, **kw):
        if "/compare/c0ffee..." in url:
            response = MagicMock(spec=httpx.Response)
            response.status_code = 200
            # The synthetic listing anchors at lines 3 and 40. Both changed.
            response.json.return_value = {"status": "ahead", "files": [
                {"filename": "src/x.py", "patch": "@@ -3 +3 @@\n-old\n+new\n@@ -40 +40 @@\n-old\n+new"},
            ]}
            return response
        if "/comments" in url:
            r = MagicMock(spec=httpx.Response)
            r.status_code = 200
            r.raise_for_status = MagicMock()
            r.json = MagicMock(return_value=[])
            return r
        return _diff_response()

    with patch("httpx.get", side_effect=get):
        return cr_dispatch.dispatch_code_review(
            _payload(action=action), blocking=False,
        )


def test_synchronize_review_resolves_fixed_threads_with_review_findings(monkeypatch):
    calls = []
    out = _run_with_resolver(
        monkeypatch, "synchronize",
        lambda *a, **kw: calls.append((a, kw)) or 1,
    )
    assert len(calls) == 1
    _, kw = calls[0]
    assert [f.rule_name for f in kw["findings"]] == ["silent-failure"]
    assert kw["head_sha"]
    assert out["result"] == "pass"


def test_review_body_reports_threads_actually_resolved(monkeypatch):
    posted = []
    updated = []

    def publish(*args, result, **kwargs):
        posted.append(result)
        return {"id": 77}

    def put(url, *, json, **kwargs):
        updated.append((url, json["body"]))
        return httpx.Response(200, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "put", put)
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: [])
    _run_with_resolver(
        monkeypatch, "synchronize", lambda *a, **kw: 2, publish=publish,
    )

    [(url, body)] = updated
    assert url.endswith("/pulls/7/reviews/77")
    assert body.startswith(posted[0].body)
    assert "Resolved 2 earlier Elder threads." in body


def test_deep_findings_are_kept_in_the_thread_resolution_pass(monkeypatch):
    calls = []
    monkeypatch.setattr(cr_dispatch, "review_is_staged", lambda hunks: False)
    monkeypatch.setattr(
        cr_dispatch, "decide_deep_escalation",
        lambda *a: MagicMock(escalate=True, reasons=["test"], added_lines=5),
    )
    monkeypatch.setattr(
        cr_dispatch, "review_reasoner_diff", lambda *a, **kw: _deep_llm_with_finding(),
    )
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())

    _run_with_resolver(
        monkeypatch, "synchronize", lambda *a, **kw: calls.append(kw) or 0,
    )

    [call] = calls
    assert {f.rule_name for f in call["findings"]} == {"silent-failure", "deep-bug"}


def test_first_review_does_not_try_to_resolve_threads(monkeypatch):
    calls = []
    _run_with_resolver(
        monkeypatch, "opened", lambda *a, **kw: calls.append(1) or 0,
    )
    assert calls == []


def test_resolver_crash_never_fails_the_review(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("x")
    out = _run_with_resolver(monkeypatch, "synchronize", boom)
    assert out["result"] == "pass"


def test_degraded_review_never_resolves_threads(monkeypatch):
    calls = []
    _run_with_resolver(
        monkeypatch, "synchronize", lambda *a, **kw: calls.append(1) or 0,
        llm=LlmReviewResponse(kind="timeout", findings=()),
    )
    assert calls == []


@pytest.mark.parametrize("action", ["review", "reopened"])
def test_durable_and_reopened_reviews_resolve_fixed_threads(monkeypatch, action):
    """Production reviews arrive through the durable queue with
    action="review" (rerun._review_payload), never "synchronize". Gating on
    synchronize alone meant the resolver never ran live (2026-10-05: two
    outdated, fixed Elder threads stayed open on a smoke PR)."""
    calls = []
    # The durable path re-checks the snapshot before spending tokens; this
    # harness has no PR endpoint, so treat the snapshot as fresh.
    monkeypatch.setattr(
        cr_dispatch, "_review_snapshot_freshness_failure", lambda **kw: None,
    )
    _run_with_resolver(
        monkeypatch, action, lambda *a, **kw: calls.append(1) or 1,
    )
    assert calls == [1]


# --- #1187: living review edits Elder's findings after a re-review ----------

def _elder_thread(*, outdated=True, line=40, rule="null-deref"):
    from personas.code_reviewer.dedup import rule_marker

    root = {
        "id": "C1", "databaseId": 1, "isMinimized": False, "url": "",
        "author": {"login": "grug-tribe"}, "path": "src/x.py", "line": None,
        "originalLine": line, "originalCommit": {"oid": "c0ffee"},
        "body": f"high | _correctness_ | `{rule}`\n\nx\n\n" + rule_marker(rule),
    }
    return {"id": "T1", "isResolved": False, "isOutdated": outdated,
            "comments": {"totalCount": 1, "nodes": [root]}}


def _run_living(monkeypatch, *, threads, llm=None):
    from personas.code_reviewer import living_review

    synced: list[dict] = []
    recorded: dict = {}
    monkeypatch.setattr(
        living_review, "sync_pr",
        lambda *a, **kw: synced.append({"args": a, **kw}) or 0,
    )
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: recorded.update(kw))
    _run_with_resolver(monkeypatch, "synchronize", lambda *a, **kw: 0, llm=llm, threads=threads)
    return synced, recorded


def test_rereview_syncs_living_review_with_the_listing_and_its_findings(monkeypatch):
    threads = [_elder_thread()]
    synced, _ = _run_living(monkeypatch, threads=threads)
    [call] = synced
    assert call["args"] == (11, "myorg", "myrepo", 7)
    assert call["threads"] == threads
    assert call["review"].head_sha == "abcd1234efgh"
    assert [f.rule_name for f in call["review"].findings] == ["silent-failure"]
    assert call["review"].trusted_push is False  # _payload has no head repo


def test_only_a_same_repo_head_is_a_trusted_push():
    """Pushing to a branch of the base repository needs write access;
    pushing to a fork does not, and a deleted fork has no head repo."""
    repo = {"id": 22}
    assert cr_dispatch._head_is_same_repo({"head": {"repo": {"id": 22}}}, repo)
    assert not cr_dispatch._head_is_same_repo({"head": {"repo": {"id": 99}}}, repo)
    assert not cr_dispatch._head_is_same_repo({"head": {"repo": None}}, repo)
    assert not cr_dispatch._head_is_same_repo({"head": {"sha": "x"}}, repo)


def test_failed_listing_skips_living_review(monkeypatch):
    synced, _ = _run_living(monkeypatch, threads=None)
    assert synced == []


def test_degraded_rereview_never_marks_findings_addressed(monkeypatch):
    synced, _ = _run_living(
        monkeypatch, threads=[_elder_thread()],
        llm=LlmReviewResponse(kind="timeout", findings=()),
    )
    assert synced == []


def test_addressed_findings_are_named_on_the_activity_row(monkeypatch):
    """The check title is the summary the Activity feed records; a finding
    whose line this push changed shows up there."""
    _, recorded = _run_living(monkeypatch, threads=[_elder_thread()])
    assert "1 earlier finding(s) addressed in abcd123" in recorded["summary"]


def test_reraised_finding_is_not_named_addressed(monkeypatch):
    _, recorded = _run_living(
        monkeypatch, threads=[_elder_thread(line=3, rule="silent-failure")],
    )
    assert "addressed in" not in recorded["summary"]


# --- Elder withdraws its own stale block ------------------------------------

_ELDER_TAG = "<!-- grug:review persona=elder -->"


def _review(rid, *, state="CHANGES_REQUESTED", commit="old0000", body=_ELDER_TAG,
            login="grug-tribe[bot]", submitted_at=None):
    return {"id": rid, "state": state, "commit_id": commit, "body": body,
            "user": {"login": login}, "submitted_at": submitted_at}


# #1350: stand-ins for "before this run started" and "after it started"; the
# run start is read from the clock inside dispatch, so these are far enough
# out that no real clock reading can land on the wrong side.
_BEFORE_RUN = "2000-01-01T00:00:00Z"
_AFTER_RUN = "2999-01-01T00:00:00Z"
_HEAD = "abcd1234efgh"


def _run_dismiss(monkeypatch, llm, *, reviews, blocking=True, threads=(),
                 carried_conclusion=None, action="synchronize", messages=None,
                 check_run=None):
    dismissed = []
    listed = []
    monkeypatch.setattr(
        cr_dispatch.carry_forward, "list_threads",
        lambda *a, **kw: None if threads is None else list(threads),
    )
    if carried_conclusion is not None:
        monkeypatch.setattr(
            cr_dispatch.carry_forward, "apply_to_check",
            lambda carried, *, conclusion, title, summary, blocking_mode:
                (carried_conclusion, title, summary),
        )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run", check_run or (lambda *a, **kw: {}),
    )
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    monkeypatch.setattr(
        cr_dispatch, "list_reviews",
        lambda *a, **kw: listed.append(kw["pull_number"]) or reviews,
    )
    monkeypatch.setattr(
        cr_dispatch, "dismiss_review",
        lambda *a, **kw: (
            dismissed.append(kw["review_id"])
            or (messages is not None and messages.append(kw["message"]))
            or {}
        ),
    )
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(action=action), blocking=blocking)
    return listed, dismissed


def test_clean_rereview_dismisses_only_elders_own_stale_block(monkeypatch):
    """A clean re-review withdraws Elder's earlier REQUEST_CHANGES on the
    head it approves. Guard's block, a human's, an untagged one and a block
    on another commit (#1781: it may come from a newer push, and Elder's
    newer APPROVE already replaces it as Elder's standing state) are left
    alone."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [
        _review(1, commit=_HEAD, submitted_at=_BEFORE_RUN),          # stale Elder block
        _review(2, body="<!-- grug:review persona=guard -->"),       # Guard's block
        _review(3, login="a-human"),                                 # a human
        _review(7, login="other-app[bot]"),                          # another bot quoting the tag
        _review(4, body="Grug Elder gaze upon your PR"),             # pre-tag review
        _review(5),                                                  # another commit
        _review(6, state="COMMENTED"),                               # not a block
    ]
    listed, dismissed = _run_dismiss(monkeypatch, llm, reviews=reviews)
    # #1781: approvals at start and end, plus the block; grug#2160: the
    # later-run check before publishing.
    assert listed == [7, 7, 7, 7]
    assert dismissed == [1]


def test_clean_rereview_dismisses_elders_same_head_block_from_before_the_run(monkeypatch):
    """#1350: a passing re-review on the same head withdraws Elder's own
    earlier block on that head, or the PR stays unmergeable."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)]
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=reviews)
    assert dismissed == [1]


def test_same_head_block_posted_after_the_run_started_is_kept(monkeypatch):
    """#1350: a block another run posted while this one was in flight was not
    judged by this run, so this run must not withdraw it."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [
        _review(1, commit=_HEAD, submitted_at=_AFTER_RUN),
        _review(2, commit=_HEAD, submitted_at=None),  # no timestamp: cannot prove it is older
    ]
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=reviews)
    assert dismissed == []


def test_same_head_blocks_of_other_authors_are_kept(monkeypatch):
    """#1350: the same-head rule keeps the persona and author filters."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [
        _review(1, commit=_HEAD, submitted_at=_BEFORE_RUN,
                body="<!-- grug:review persona=guard -->"),
        _review(2, commit=_HEAD, submitted_at=_BEFORE_RUN, login="a-human"),
        _review(3, commit=_HEAD, submitted_at=_BEFORE_RUN, state="COMMENTED"),
    ]
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=reviews)
    assert dismissed == []


def test_block_on_another_commit_is_never_dismissed(monkeypatch):
    """#1781: an approving run withdraws only same-head blocks. A block on
    another commit may be a newer run's verdict on a newer push."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [
        _review(1, commit="old0000", submitted_at=_AFTER_RUN),
        _review(2, commit="old0000", submitted_at=_BEFORE_RUN),
    ]
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=reviews)
    assert dismissed == []


def test_carried_open_finding_keeps_the_block(monkeypatch):
    """A living-range review can be clean while an earlier finding is still
    open; carry-forward turns the verdict to failure and the block stays."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    listed, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=[_review(1)], carried_conclusion="failure",
    )
    # #1781, #2130: only the approval withdrawals, at the start, on the block
    # and at the end; the block itself is never withdrawn.
    assert listed == [7, 7, 7, 7]  # grug#2160: plus the later-run check
    assert dismissed == []


def test_unknown_carry_forward_keeps_the_block(monkeypatch):
    """No thread listing means the carry-forward check could not run, so a
    clean review cannot vouch for earlier commits."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=[_review(1)], threads=None)
    # #1758: the run lists reviews only to withdraw Elder's approvals.
    assert dismissed == []


def test_failing_review_keeps_the_block(monkeypatch):
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="high", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    listed, dismissed = _run_dismiss(monkeypatch, llm, reviews=[_review(1)])
    # #1781, #2130: only the approval withdrawals, at the start, on the block
    # and at the end; the block itself is never withdrawn.
    assert listed == [7, 7, 7, 7]  # grug#2160: plus the later-run check
    assert dismissed == []


def test_degraded_review_never_unblocks(monkeypatch):
    """An LLM outage read nothing, so it must not withdraw a block."""
    llm = LlmReviewResponse(kind="all_failed", error="poolside: timeout")
    _, dismissed = _run_dismiss(monkeypatch, llm, reviews=[_review(1)])
    # #1758: the run lists reviews only to withdraw Elder's approvals.
    assert dismissed == []


# --- grug#1581: a clean `/grug improve` re-review withdraws the block -------

_CLEAN_CHECK_URL = "https://github.com/myorg/myrepo/runs/424242"


def _medium_finding() -> LlmFinding:
    return LlmFinding(
        path="src/x.py", line=2, rule="sanitizer-missing-negative-test",
        severity="medium", message="m",  # type: ignore[arg-type]
    )


def test_clean_improve_rerun_dismisses_same_head_block(monkeypatch):
    """grug#1581: Elder requested changes on a head, then a `/grug improve`
    re-review (action "rerun") of the same head came back clean. The check
    turned green but the block stayed, and GitHub refused the merge."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)]
    _, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=reviews, action="rerun",
    )
    assert dismissed == [1]


def test_advisory_findings_with_a_green_check_still_dismiss(monkeypatch):
    """grug#1581: a re-review that repeats only an advisory (medium) finding
    concludes the check `success`; the dismissal follows the check, not a
    zero-finding count, so the block is withdrawn."""
    llm = LlmReviewResponse(
        kind="reviewed", findings=(_medium_finding(),), backend_used=Backend.POOLSIDE,
    )
    recorded: dict = {}

    def _check(_token, _owner, _repo, result, **_kw):
        recorded["conclusion"] = result.conclusion
        return {}

    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN), _review(2)]
    for action in ("rerun", "synchronize"):
        _, dismissed = _run_dismiss(
            monkeypatch, llm, reviews=reviews, action=action, check_run=_check,
        )
        assert dismissed == [1], action  # #1781: 2 sits on another commit
    assert recorded["conclusion"] == "success"


def test_failing_improve_rerun_keeps_the_block(monkeypatch):
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity="high", message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )
    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)]
    listed, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=reviews, action="rerun",
    )
    # #1781, #2130: only the approval withdrawals, at the start, on the block
    # and at the end; the block itself is never withdrawn.
    assert listed == [7, 7, 7, 7]  # grug#2160: plus the later-run check
    assert dismissed == []


def test_advisory_clean_review_approves_and_withdraws_the_block(monkeypatch):
    """#1758: the dismissal follows the verdict, not the check. An
    advisory-mode clean review concludes the check `neutral` but approves
    the head, so Elder's own older block is withdrawn."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)]
    listed, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=reviews, action="synchronize", blocking=False,
    )
    # #1781: approvals at start and end, plus the block; grug#2160: the
    # later-run check before publishing.
    assert listed == [7, 7, 7, 7]
    assert dismissed == [1]


def test_advisory_neutral_from_a_lock_file_keeps_the_block(monkeypatch):
    """A clean pass that did not read a lock file cannot vouch for the head,
    so it neither approves nor withdraws the block."""
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    monkeypatch.setattr(
        cr_dispatch, "_lock_findings",
        lambda *a, **kw: cr_dispatch.LockCheck(unreviewed=("uv.lock",)),
    )
    reviews = [_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)]
    _, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=reviews, action="synchronize", blocking=False,
    )
    assert dismissed == []


def test_clean_improve_rerun_never_touches_a_human_block(monkeypatch):
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    reviews = [
        _review(1, commit=_HEAD, submitted_at=_BEFORE_RUN, login="a-human"),
        _review(2, login="a-human", body=_ELDER_TAG),
    ]
    listed, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=reviews, action="rerun",
    )
    # #1781: approvals at start and end, plus the block; grug#2160: the
    # later-run check before publishing.
    assert listed == [7, 7, 7, 7]
    assert dismissed == []


def test_dismissal_message_links_the_clean_check_run(monkeypatch):
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    messages: list[str] = []
    _, dismissed = _run_dismiss(
        monkeypatch, llm, reviews=[_review(1, commit=_HEAD, submitted_at=_BEFORE_RUN)],
        action="rerun", messages=messages,
        check_run=lambda *a, **kw: {"id": 424242, "html_url": _CLEAN_CHECK_URL},
    )
    assert dismissed == [1]
    assert messages == [
        f"Superseded: Elder approved abcd123 with nothing blocking: {_CLEAN_CHECK_URL}"
    ]


def test_dismiss_failure_does_not_change_the_result(monkeypatch):
    llm = LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [_review(1)])
    monkeypatch.setattr(cr_dispatch.carry_forward, "list_threads", lambda *a, **kw: [])

    def _boom(*a, **kw):
        raise httpx.RequestError("down")

    monkeypatch.setattr(cr_dispatch, "dismiss_review", _boom)
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=True)
    assert out["result"] == "pass"


def test_review_body_carries_the_persona_tag():
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    evaluation = CodeReviewEvaluation(
        findings=(Finding(
            file="src/x.py", line=2, severity="medium",
            rule_name="silent-failure", message="m", suggestion=None,
        ),),
        conclusion="success",
    )
    elder, _ = cr_dispatch.build_review_result(evaluation, head_sha="a" * 40, event="COMMENT")
    guard, _ = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT", persona="guard",
    )
    assert _ELDER_TAG in elder.body
    assert "<!-- grug:review persona=guard -->" in guard.body
    assert _ELDER_TAG not in guard.body


def test_low_confidence_review_publishes_findings_and_says_low_confidence():
    """grug#1097: a low-confidence clean cohort is its own reason. Findings
    from the other cohorts still publish, the check stays advisory, and the
    title names the low confidence instead of 'eyes clouded'."""
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    evaluation = CodeReviewEvaluation(
        findings=(Finding(
            file="src/x.py",
            line=2,
            severity="high",
            rule_name="null-deref",
            message="finding from another cohort",
            suggestion=None,
        ),),
        conclusion="neutral",
        degraded_reason="low_confidence_review",
    )

    result, posted_findings = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
    )
    assert result is not None
    assert posted_findings == evaluation.findings
    title, summary = cr_dispatch._summary_markdown(evaluation)
    assert "low confidence" in title
    assert "clouded" not in title
    assert "could not see" not in summary
    assert not cr_dispatch.is_blackout("low_confidence_review")


def test_inline_comment_body_neutralizes_mentions_in_prose():
    """#709: a marking posts with the app's own authority, so a live
    `@user` in model-authored prose (the message, the Lore note) would
    notify a real account. The prose surfaces break every mention."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="ask @octocat to review", suggestion=None,
    )
    body = cr_dispatch._inline_comment_body(f, "seen before by @hubot")
    # The agent prompt carries the message too, inside a fence (no mention
    # renders there), so check the rendered prose, which ends at the prompt.
    prose = body.split(cr_dispatch._agent_prompt_block(f))[0]
    assert "ask @\u200boctocat to review" in prose
    assert "> seen before by @\u200bhubot" in prose
    assert "@octocat" not in prose
    assert "@hubot" not in prose


def test_committable_suggestion_keeps_mentions_and_markup_verbatim():
    """#709: inside the suggestion fence a mention does not render and markup
    is inert, so the replacement line stays byte-exact: neutralizing there
    would commit a zero-width space into code such as a decorator. The
    message prose around it is still neutralized."""
    from personas.code_reviewer.persona import Finding
    line = "    @property  # <b>see</b> [x](http://e) @octocat"
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="decorate for @octocat", suggestion=line,
    )
    body = cr_dispatch._inline_comment_body(f)
    assert f"```suggestion\n{line}\n```" in body
    assert "decorate for @\u200boctocat" in body


def test_carriage_return_suggestion_is_never_committable():
    """#709: CommonMark ends a line at a bare CR, so a suggestion carrying
    one is two lines once rendered and would replace the one anchored line
    with two. It degrades to contained prose, like any multi-line fix."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=1, severity="high", rule_name="null-deref",
        message="m", suggestion="x = 1\ry = 2",
    )
    body = cr_dispatch._inline_comment_body(f)
    assert "```suggestion" not in body
    assert "verify scope before applying" in body


def test_dispatch_skips_a_byte_identical_copy_of_an_untouched_repo_file(monkeypatch):
    """#813: a PR that copies an existing module under a new
    path (its build tool cannot symlink outside its root) must not spend review
    budget on the copy. The head tree proves the bytes match a file already
    in the repo; the copy is dropped before review and named in the board
    against that file, while the genuinely edited file is still reviewed."""
    content_lines = [f"def step_{i}(x):" for i in range(30)]
    copy_path = "manifests/pkg/transport.py"
    original_path = "agent/core/transport.py"
    full_blob = "abc1234" + "5" * 33
    diff = _DIFF + (
        f"diff --git a/{copy_path} b/{copy_path}\n"
        "new file mode 100644\n"
        "index 0000000..abc1234\n"
        "--- /dev/null\n"
        f"+++ b/{copy_path}\n"
        f"@@ -0,0 +1,{len(content_lines)} @@\n"
        + "".join(f"+{line}\n" for line in content_lines)
    )
    reviewed_paths: list[str] = []
    posted_check = []

    def _fake_review_diff(evidence, installation_id, **kwargs):
        reviewed_paths.extend(h.path for h in evidence.hunks)
        return LlmReviewResponse(
            kind="reviewed", findings=(),
            backend_used=Backend.POOLSIDE, model_name="laguna",
        )

    def _fake_get(url, *args, **kwargs):
        if "/git/trees/" in url:
            assert url.endswith("/git/trees/abcd1234efgh")
            tree = MagicMock(spec=httpx.Response)
            tree.status_code = 200
            tree.raise_for_status = MagicMock()
            tree.json = MagicMock(return_value={"tree": [
                {"path": "src/x.py", "type": "blob", "sha": "1" * 40},
                {"path": original_path, "type": "blob", "sha": full_blob},
                {"path": copy_path, "type": "blob", "sha": full_blob},
                {"path": "agent", "type": "tree", "sha": full_blob},
            ]})
            return tree
        return _diff_response(diff)

    monkeypatch.setattr(cr_dispatch, "review_diff", _fake_review_diff)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, external_id=None: (
            posted_check.append(result) or {"id": 1}
        ),
    )
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **k: {"id": 2})

    with patch("httpx.get", side_effect=_fake_get):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert reviewed_paths == ["src/x.py"]
    summary = posted_check[-1].summary
    assert f"`{copy_path}` (= `{original_path}`)" in summary
    assert "already in the repo at this head" in summary


def test_dispatch_reviews_a_copy_when_the_head_tree_is_unreadable(monkeypatch):
    """A failed tree read is no proof of a copy: everything is reviewed."""
    content_lines = [f"def step_{i}(x):" for i in range(30)]
    copy_path = "manifests/pkg/transport.py"
    diff = (
        f"diff --git a/{copy_path} b/{copy_path}\n"
        "new file mode 100644\n"
        "index 0000000..abc1234\n"
        "--- /dev/null\n"
        f"+++ b/{copy_path}\n"
        f"@@ -0,0 +1,{len(content_lines)} @@\n"
        + "".join(f"+{line}\n" for line in content_lines)
    )
    reviewed_paths: list[str] = []

    def _fake_review_diff(evidence, installation_id, **kwargs):
        reviewed_paths.extend(h.path for h in evidence.hunks)
        return LlmReviewResponse(
            kind="reviewed", findings=(),
            backend_used=Backend.POOLSIDE, model_name="laguna",
        )

    def _fake_get(url, *args, **kwargs):
        if "/git/trees/" in url:
            raise httpx.ConnectError("tree read down")
        return _diff_response(diff)

    monkeypatch.setattr(cr_dispatch, "review_diff", _fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **k: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **k: {"id": 2})

    with patch("httpx.get", side_effect=_fake_get):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert reviewed_paths == [copy_path]


def test_model_set_category_renders_as_chip_and_beats_rule_category():
    """The reviewer-set taxonomy category replaces the rule-derived one."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=3, severity="high", rule_name="dead-code",
        message="m", suggestion=None, category="data-integrity",
    )
    head = cr_dispatch._inline_comment_body(f).split("\n", 1)[0]
    assert "_data-integrity_" in head
    assert "maintainability" not in head


def test_unset_category_renders_as_general():
    """#683 criterion 4: an unset category degrades to "general" on the
    Marking too - the chip, the ledger row and the run store all carry the
    finding's one category, never the rule-derived class."""
    from personas.code_reviewer.persona import Finding
    f = Finding(
        file="x.py", line=3, severity="high", rule_name="dead-code",
        message="m", suggestion=None,
    )
    assert f.category == "general"
    head = cr_dispatch._inline_comment_body(f).split("\n", 1)[0]
    assert "_general_" in head
    assert "maintainability" not in head



# --- muting a rarely-fixed finding class (#1436) ----------------------------
# Fixture rows are dicts in the shape ledger.parse_row reads (the writer is
# services/_shared/ledger.py); no live read.

def _mute_rows(cls, accepted, rejected):
    def row(i, verdict):
        return {"repo": "o/r", "pr": i, "reviewer": "claude/x",
                "severity": "HIGH", "class": cls, "finding": "f",
                "verdict": verdict, "ts": "2026-06-10T00:00:00Z"}
    return ([row(i, "fixed") for i in range(accepted)]
            + [row(100 + i, "false-positive") for i in range(rejected)])


def _mute_eval(cls, severity="medium"):
    from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

    f = Finding(file="src/x.py", line=2, severity=severity, rule_name=cls,
                message="m", suggestion=None)
    conclusion = "failure" if severity in ("high", "critical") else "success"
    return CodeReviewEvaluation(findings=(f,), conclusion=conclusion)


def _muted(monkeypatch, rows, config=None):
    monkeypatch.setattr("adapters.install_store.list_ledger_rows",
                        lambda repo, *a, **k: rows, raising=False)
    return cr_dispatch._muted_classes_for("o/r", config)


def test_rarely_fixed_class_posts_no_inline_and_one_board_line(monkeypatch):
    muted = _muted(monkeypatch, _mute_rows("noisy", 2, 23))  # 25 labeled, 0.08
    evaluation = _mute_eval("noisy")

    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT", muted=muted,
    )

    assert result is None and posted == ()
    _, summary = cr_dispatch._summary_markdown(evaluation, muted=muted)
    assert summary.count("muted: fixed in 2 of 25 past findings") == 1
    board = cr_dispatch._review_stack_body(
        evaluation, conclusion="success", muted=muted,
    )
    assert board.count("muted: fixed in 2 of 25 past findings") == 1


def test_a_security_finding_of_a_muted_class_still_posts_inline(monkeypatch):
    """#1571: the class was muted on general rows; this finding is security."""
    from dataclasses import replace

    muted = _muted(monkeypatch, _mute_rows("noisy", 2, 23))
    evaluation = _mute_eval("noisy")
    finding = replace(evaluation.findings[0], category="security")
    evaluation = replace(evaluation, findings=(finding,))

    _, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT", muted=muted,
    )

    assert posted == (finding,)


def test_class_below_min_labeled_is_not_muted(monkeypatch):
    assert _muted(monkeypatch, _mute_rows("noisy", 0, 19)) == {}


def test_critical_finding_of_muted_class_still_posts_inline_and_blocks(monkeypatch):
    muted = _muted(monkeypatch, _mute_rows("noisy", 2, 23))
    evaluation = _mute_eval("noisy", severity="critical")

    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="REQUEST_CHANGES", muted=muted,
    )

    assert result is not None and len(result.comments) == 1
    assert posted == evaluation.findings
    outcome = plan_publish(evaluation, mode="blocking")
    assert (outcome.conclusion, outcome.event) == ("failure", "REQUEST_CHANGES")


def test_locked_class_posts_inline_at_zero_precision(monkeypatch):
    from personas.code_reviewer.repo_config import parse_repo_config

    config = parse_repo_config("elder_mute_locked_classes: [noisy]\n")
    muted = _muted(monkeypatch, _mute_rows("noisy", 0, 25), config)
    assert muted == {}

    result, posted = cr_dispatch.build_review_result(
        _mute_eval("noisy"), head_sha="a" * 40, event="COMMENT", muted=muted,
    )

    assert result is not None and len(result.comments) == 1


def test_mute_thresholds_come_from_repo_config(monkeypatch):
    from personas.code_reviewer.repo_config import parse_repo_config

    config = parse_repo_config(
        "elder_mute_min_labeled: 5\nelder_mute_below_precision: 0.5\n"
    )
    assert "noisy" in _muted(monkeypatch, _mute_rows("noisy", 2, 4), config)
    assert _muted(monkeypatch, _mute_rows("noisy", 3, 3), config) == {}


def test_high_finding_of_muted_class_keeps_its_inline_thread(monkeypatch):
    muted = _muted(monkeypatch, _mute_rows("noisy", 2, 23))
    result, _ = cr_dispatch.build_review_result(
        _mute_eval("noisy", severity="high"), head_sha="a" * 40,
        event="REQUEST_CHANGES", muted=muted,
    )
    assert result is not None and len(result.comments) == 1


def _run_rerun_dedup(
    monkeypatch,
    *,
    prior_comments: list[dict],
    threads: list[dict],
    action: str = "rerun",
    pr_author: str = "alice",
) -> tuple[list[cr_dispatch.ReviewResult], list[cr_dispatch.CheckRunResult]]:
    """Run dispatch_code_review with a single weakened-test finding and capture
    posted reviews and check runs."""
    monkeypatch.delenv("GRUG_COMMENT_BUDGET", raising=False)
    llm = LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="weakened-test",
            severity="high", message="Removed tests without citing them.",
        ),),
        backend_used=Backend.POOLSIDE,
    )
    posted_reviews: list[cr_dispatch.ReviewResult] = []
    posted_checks: list[cr_dispatch.CheckRunResult] = []

    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda _tok, _o, _r, result, **_kw: posted_checks.append(result) or {"id": 1},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda _tok, _o, _r, *, pull_number, result, timeout=10.0: posted_reviews.append(result) or {"id": 99},
    )
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [])
    monkeypatch.setattr(
        cr_dispatch.carry_forward, "list_threads",
        lambda *a, **kw: list(threads),
    )

    from personas.code_reviewer import thread_resolver

    monkeypatch.setattr(thread_resolver, "with_install_token_retry", lambda _i, fn: fn("tok"))

    def _fake_get(url, *a, **kw):
        if url.endswith(f"/compare/{'1' * 40}...abcd1234efgh"):
            # The earlier finding's original line was replaced in the changed-file fixture.
            return httpx.Response(200, request=httpx.Request("GET", url), json={
                "status": "ahead", "behind_by": 0,
                "files": [{"filename": "src/x.py", "patch": "@@ -2 +2 @@\n-old\n+new"}],
            })
        if url.endswith("/comments"):
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = lambda: None
            resp.json = lambda: list(prior_comments)
            return resp
        return _diff_response()

    payload = _payload(action=action)
    payload["pull_request"]["user"] = {"login": pr_author}
    with patch("httpx.get", side_effect=_fake_get):
        cr_dispatch.dispatch_code_review(payload, blocking=True)
    return posted_reviews, posted_checks


def test_rerun_does_not_repost_resolved_finding_on_unchanged_file(monkeypatch):
    """#1897: On `/grug improve` (action='rerun'), a finding whose earlier
    thread was answered and resolved on an unchanged file (line still anchored,
    not outdated) must not be re-posted as a duplicate inline thread."""
    prior_comments = [{
        "path": "src/x.py",
        "line": 2,
        "original_line": 2,
        "side": "RIGHT",
        "body": (
            "Removed tests without citing them.\n"
            "<!-- grug-rule:weakened-test -->"
        ),
    }]
    threads = [{
        "id": "T1",
        "isResolved": True,
        "isOutdated": False,
        "resolvedBy": {"login": "alice", "__typename": "User"},
        "comments": {
            "totalCount": 2,
            "nodes": [
                {
                    "id": "C1",
                    "author": {"login": "grug-tribe"},
                    "body": "Removed tests without citing them.\n<!-- grug-rule:weakened-test -->",
                    "path": "src/x.py",
                    "line": 2,
                    "originalLine": 2,
                    "originalCommit": {"oid": "1" * 40},
                },
                {
                    "id": "C2",
                    "author": {"login": "alice"},
                    "body": "Replaced by new tests in the same PR.",
                },
            ],
        },
    }]
    posted_reviews, _ = _run_rerun_dedup(
        monkeypatch, prior_comments=prior_comments, threads=threads, action="rerun",
    )
    inline_comments = [c for r in posted_reviews for c in r.comments]
    assert inline_comments == []


def test_rerun_reposts_resolved_finding_when_file_changed_and_defect_returned(monkeypatch):
    """#1897: When a resolved finding's file changed (GitHub marks the prior
    thread outdated and nulls `line` on the REST comment) and the defect is back,
    re-reviewing MUST re-post the finding as a new inline comment."""
    prior_comments = [{
        "path": "src/x.py",
        "line": None,
        "original_line": 2,
        "side": "RIGHT",
        "body": (
            "Removed tests without citing them.\n"
            "<!-- grug-rule:weakened-test -->"
        ),
    }]
    threads = [{
        "id": "T1",
        "isResolved": True,
        "isOutdated": True,
        "resolvedBy": {"login": "bob-maintainer", "__typename": "User"},
        "comments": {
            "totalCount": 2,
            "nodes": [
                {
                    "id": "C1",
                    "author": {"login": "grug-tribe"},
                    "body": "Removed tests without citing them.\n<!-- grug-rule:weakened-test -->",
                    "path": "src/x.py",
                    "line": None,
                    "originalLine": 2,
                    "originalCommit": {"oid": "1" * 40},
                },
                {
                    "id": "C2",
                    "author": {"login": "alice"},
                    "body": "Replaced by new tests in the same PR.",
                },
            ],
        },
    }]
    posted_reviews, _ = _run_rerun_dedup(
        monkeypatch, prior_comments=prior_comments, threads=threads, action="rerun",
    )
    inline_comments = [c for r in posted_reviews for c in r.comments]
    assert len(inline_comments) == 1
    assert inline_comments[0].path == "src/x.py"
    assert inline_comments[0].line == 2
    assert "changed since earlier answer" in inline_comments[0].body


def test_rerun_posts_finding_that_was_never_commented(monkeypatch):
    """#1897: A finding with no prior review comment is still posted on rerun."""
    posted_reviews, _ = _run_rerun_dedup(
        monkeypatch, prior_comments=[], threads=[], action="rerun",
    )
    inline_comments = [c for r in posted_reviews for c in r.comments]
    assert len(inline_comments) == 1
    assert inline_comments[0].path == "src/x.py"
    assert inline_comments[0].line == 2


# --- grug#2160: no review after a merge; a later run's verdict stands -------


def _publish_spies(monkeypatch):
    review = MagicMock(return_value=_llm_with_span())
    post_check = MagicMock(return_value={"id": 1})
    post_review = MagicMock(return_value={"id": 2})
    monkeypatch.setattr(cr_dispatch, "review_diff", review)
    monkeypatch.setattr(cr_dispatch, "post_check_run", post_check)
    monkeypatch.setattr(cr_dispatch, "post_review", post_review)
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [])
    return review, post_check, post_review


def test_a_command_rerun_of_a_merged_pr_never_runs_elder(monkeypatch):
    """`/grug improve` (action `rerun`) skipped the closed-PR gate, so a
    command dequeued after the merge reviewed the merged PR."""
    review, post_check, post_review = _publish_spies(monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "closed", False),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)
    assert out["degraded_reason"] == "pr_ineligible"
    review.assert_not_called()
    post_check.assert_not_called()
    post_review.assert_not_called()


def test_a_command_rerun_whose_pr_merges_mid_run_posts_nothing(monkeypatch):
    """The incident's first command: open when its run started, merged
    while the models ran, then it posted a block after the merge."""
    review, post_check, post_review = _publish_spies(monkeypatch)
    states = iter(("open", "closed"))
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", next(states), False),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)
    assert out["degraded_reason"] == "pr_ineligible"
    review.assert_called_once()
    post_check.assert_not_called()
    post_review.assert_not_called()


def test_a_command_rerun_on_an_open_draft_still_reviews(monkeypatch):
    """A command may review a draft; only the durable gate refuses one."""
    _, post_check, post_review = _publish_spies(monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a: ("snap", "abcd1234efgh", "open", True),
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)
    assert "degraded_reason" not in out
    post_check.assert_called()
    post_review.assert_called()


def _marked_verdict(started: str, *, state: str) -> dict:
    from datetime import datetime

    from personas.code_reviewer.markings import run_marker

    marker = run_marker(datetime.fromisoformat(started.replace("Z", "+00:00")))
    return _review(9, state=state, commit=_HEAD, body=f"{_ELDER_TAG}\n{marker}")


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED"])
def test_a_run_stands_down_when_a_later_started_run_posted_the_verdict(monkeypatch, state):
    """The incident's flip: a run started at 18:22 published its block at
    18:32, over the approval of a run that started at 18:25. Verdicts on a
    head are ordered by run start, so the earlier run posts nothing."""
    _, post_check, post_review = _publish_spies(monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "list_reviews",
        lambda *a, **kw: [_marked_verdict(_AFTER_RUN, state=state)],
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert out == {
        "persona": "code_reviewer", "result": "skipped",
        "degraded_reason": cr_dispatch.SUPERSEDED_BY_LATER_RUN,
    }
    post_check.assert_not_called()
    post_review.assert_not_called()


def test_an_earlier_started_verdict_does_not_stop_a_run(monkeypatch):
    _, post_check, post_review = _publish_spies(monkeypatch)
    monkeypatch.setattr(
        cr_dispatch, "list_reviews",
        lambda *a, **kw: [_marked_verdict(_BEFORE_RUN, state="APPROVED")],
    )
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert out["result"] in ("pass", "fail")
    post_check.assert_called()
    post_review.assert_called()


def test_a_failed_review_listing_does_not_stop_a_run(monkeypatch):
    _, post_check, _ = _publish_spies(monkeypatch)

    def _boom(*a, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(cr_dispatch, "list_reviews", _boom)
    with patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert out["result"] in ("pass", "fail")
    post_check.assert_called()


def _blocking_finding_llm() -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(
                path="src/x.py",
                line=2,
                rule="null-deref",
                severity="high",  # type: ignore[arg-type]
                message="value may be None here",
            ),
        ),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
    )


def test_tier1_review_422_falls_back_to_body_only_verdict(monkeypatch, caplog):
    """When GitHub 422s a Tier-1 review with inline comments, retry once body-only
    so REQUEST_CHANGES still publishes, log the fallback, and skip comment capture."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _blocking_finding_llm())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    capture_called: list[int] = []
    monkeypatch.setattr(
        cr_dispatch, "_capture_review_comments",
        lambda **kw: capture_called.append(1) or {},
    )
    attempts: list[tuple[cr_dispatch.ReviewResult, float]] = []

    def _post(token, owner, repo, *, pull_number, result, timeout=10.0):
        attempts.append((result, timeout))
        if len(attempts) == 1:
            raise _review_status_error(
                422, '{"message":"Unprocessable Entity","errors":["line not in diff"]}',
            )
        return {"id": 88, "state": "CHANGES_REQUESTED"}

    monkeypatch.setattr(cr_dispatch, "post_review", _post)
    with caplog.at_level("WARNING"), patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
    assert len(attempts) == 2
    first_result, first_timeout = attempts[0]
    second_result, second_timeout = attempts[1]
    assert len(first_result.comments) == 1
    assert first_timeout == 30.0
    assert second_result.event == "REQUEST_CHANGES"
    assert second_result.comments == ()
    assert second_timeout == 10.0
    assert capture_called == []
    assert any(r.message == "code_review_review_fallback_body_only" for r in caplog.records)


def test_tier1_review_timeout_adopts_existing_review_by_publish_key(monkeypatch, caplog):
    """On httpx.TimeoutException, list_reviews checks for an already-committed review
    carrying the publish key and adopts it instead of reporting publish_failed."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _blocking_finding_llm())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: [])
    posted_bodies: list[str] = []

    def _timeout_post(token, owner, repo, *, pull_number, result, timeout=10.0):
        posted_bodies.append(result.body)
        raise httpx.ReadTimeout("timed out waiting for GitHub")

    monkeypatch.setattr(cr_dispatch, "post_review", _timeout_post)
    monkeypatch.setattr(
        cr_dispatch, "list_reviews",
        lambda token, owner, repo, *, pull_number: (
            [{"id": 505, "body": posted_bodies[0], "state": "CHANGES_REQUESTED"}]
            if posted_bodies else []
        ),
    )
    with caplog.at_level("INFO"), patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
    assert any(r.message == "code_review_review_adopted_after_timeout" for r in caplog.records)


def test_tier1_review_timeout_returns_publish_failed_when_list_reviews_fails(monkeypatch, caplog):
    """If list_reviews fails during timeout recovery, log a warning and return publish_failed."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _blocking_finding_llm())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})

    def _timeout_post(*a, **kw):
        raise httpx.ReadTimeout("timed out")

    def _list_boom(*a, **kw):
        raise httpx.ConnectError("list failed")

    monkeypatch.setattr(cr_dispatch, "post_review", _timeout_post)
    monkeypatch.setattr(cr_dispatch, "list_reviews", _list_boom)
    with caplog.at_level("WARNING"), patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "publish_failed"
    assert any(r.message == "code_review_timeout_recovery_list_failed" for r in caplog.records)


def test_with_body_note_truncates_at_max_body_chars():
    """Appending a body note to a near-limit ReviewResult truncates to <= 65,536 chars
    without raising ValueError and preserves the trailing persona tag."""
    tag = "\n\n<!-- grug:review persona=elder -->"
    near_limit = ("x" * (65536 - len(tag) - 10)) + tag
    review = cr_dispatch.ReviewResult(
        commit_id="abcd1234efgh", event="REQUEST_CHANGES", body=near_limit, comments=(),
    )
    updated = cr_dispatch._with_body_note(review, "Carried finding note " * 20)
    assert updated is not None
    assert len(updated.body) <= 65536
    assert updated.body.endswith(tag)
    assert "\n\n...(review body truncated)" in updated.body


def test_tier1_projection_value_error_falls_back_to_verdict_only(monkeypatch, caplog):
    """If _project_tier1 raises ValueError, dispatch logs code_review_review_projection_failed
    and still posts a verdict-only review instead of crashing."""
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _blocking_finding_llm())
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(
        cr_dispatch, "_project_tier1",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("body too large")),
    )
    posted: list[cr_dispatch.ReviewResult] = []
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda token, owner, repo, *, pull_number, result, timeout=10.0: posted.append(result) or {"id": 91},
    )
    with caplog.at_level("ERROR"), patch("httpx.get", return_value=_diff_response()):
        out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
    assert len(posted) == 1
    assert posted[0].event == "REQUEST_CHANGES"
    assert posted[0].comments == ()
    assert any(r.message == "code_review_review_projection_failed" for r in caplog.records)


def test_async_deep_append_skips_reasoner_when_remaining_budget_below_floor(monkeypatch):
    """Deep append skips review_reasoner_diff below _MIN_DEADLINE_COHORT_SECONDS and publishes degraded."""
    import time as _time
    import llm_client

    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    monkeypatch.setenv("GRUG_DEEP_ASYNC", "1")
    monkeypatch.setenv("GRUG_DEEP_SAMPLE_RATE", "0")
    monkeypatch.setenv("GRUG_DEEP_DIFF_LINES", "1")

    reasoner_called = False

    def fake_reasoner(*_args, **_kwargs):
        nonlocal reasoner_called
        reasoner_called = True
        return LlmReviewResponse(kind="reviewed", findings=())

    tier1 = LlmReviewResponse(
        kind="reviewed",
        findings=(),
        backend_used=Backend.CAVE,
        model_name="coder",
        backends_used=(Backend.CAVE,),
        models_used=("coder",),
    )
    posted_checks: list[dict] = []

    def fake_post_check(_token, _owner, _repo, result, external_id=None):
        posted_checks.append({
            "title": result.title,
            "conclusion": result.conclusion,
            "summary": result.summary,
        })
        return {"id": len(posted_checks)}

    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: tier1)
    monkeypatch.setattr(cr_dispatch, "review_reasoner_diff", fake_reasoner)
    monkeypatch.setattr(cr_dispatch, "post_check_run", fake_post_check)
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [])
    monkeypatch.setattr(cr_dispatch, "_newer_elder_verdict_on_head", lambda **kw: False)

    payload = _payload()
    payload["pull_request"]["body"] = "deep-review please"
    with (
        patch("httpx.get", return_value=_diff_response()),
        llm_client._review_deadline(_time.monotonic() + 10.0),
    ):
        cr_dispatch.dispatch_code_review(payload, blocking=True)

    assert reasoner_called is False
    deep_checks = [c for c in posted_checks if "(deep append)" in c["title"]]
    assert len(deep_checks) == 1
    assert deep_checks[0]["conclusion"] in ("failure", "neutral")
    assert "did not run" in deep_checks[0]["summary"]


def test_assess_review_propagates_shared_deadline_to_analyzers_and_lane_work(monkeypatch):
    """_assess_review passes the effective outer deadline to run_analyzers and wraps lane work."""
    import time as _time
    import llm_client
    from personas.code_reviewer import analyzers as an

    outer_deadline = _time.monotonic() + 120.0
    seen_analyzer_deadline: list[float | None] = []
    seen_lane_work_context: list[tuple[float | None, float | None]] = []

    def fake_run_analyzers(*_args, **kwargs):
        seen_analyzer_deadline.append(kwargs.get("deadline"))
        return an.AnalyzerRun(findings=(), ran=(), skipped=(), policy_dropped=0)

    real_lane_work = cr_dispatch._merge_lane_work_for_pass

    def fake_lane_work(evaluation, this_pass, pr_context, **kwargs):
        seen_lane_work_context.append((
            llm_client._REVIEW_DEADLINE.get(),
            kwargs.get("deadline"),
        ))
        return real_lane_work(evaluation, this_pass, pr_context, **kwargs)

    monkeypatch.setattr(cr_dispatch, "configured_engines", lambda: ("ruff",))
    monkeypatch.setattr(cr_dispatch, "run_analyzers", fake_run_analyzers)
    monkeypatch.setattr(cr_dispatch, "_merge_lane_work_for_pass", fake_lane_work)
    monkeypatch.setattr(
        cr_dispatch, "review_diff",
        lambda *a, **kw: LlmReviewResponse(kind="reviewed", findings=()),
    )
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 1})

    with (
        patch("httpx.get", return_value=_diff_response()),
        llm_client._review_deadline(outer_deadline),
    ):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)

    assert seen_analyzer_deadline == [outer_deadline]
    assert seen_lane_work_context == [(outer_deadline, outer_deadline)]

