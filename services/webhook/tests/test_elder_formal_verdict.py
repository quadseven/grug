"""#1758: Elder posts its verdict as a formal GitHub review.

Merge gates read GitHub review state, so on every head Elder reviews the
Tier-1 pass posts one formal review whose state is the verdict: APPROVE
when the head is clean, REQUEST_CHANGES when a blocking finding stands,
COMMENT only when the run is degraded or superseded. The states do not
depend on `code_reviewer_blocking`, which still picks only the check-run
conclusion. A degraded run never approves.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest

import llm_client
from github_reviews_client import ReviewResult
from llm_client import Backend, Finding as LlmFinding, LlmReviewResponse, _build_messages
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.carry_forward import CarriedFinding
from personas.code_reviewer import pinned_review
from personas.code_reviewer.markings import run_marker
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.review_publish import verdict_event

_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
"""
_HEAD = "abcd1234efgh"
_ELDER_TAG = "<!-- grug:review persona=elder -->"
_BEFORE_RUN = "2000-01-01T00:00:00Z"


def _payload(action: str = "opened") -> dict:
    return {
        "action": action,
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7,
            "head": {"sha": _HEAD},
            "base": {"sha": "base5678ijkl"},
            "title": "Preserve PR intent",
            "body": "Reviewer should understand the requested behavior.",
            "user": {"login": "alice"},
        },
    }


def _diff_response(diff: str = _DIFF):
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = diff
    return r


@pytest.fixture(autouse=True)
def _patch_token(monkeypatch):
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry", lambda inst_id, fn: fn("fake-token"),
    )
    monkeypatch.setattr(
        review_publish, "with_install_token_retry", lambda inst_id, fn: fn("fake-token"),
    )


def _clean() -> LlmReviewResponse:
    return LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)


def _with(severity: str) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="silent-failure",
            severity=severity, message="m",  # type: ignore[arg-type]
        ),),
        backend_used=Backend.POOLSIDE,
    )


def _review(rid, *, state, commit="old0000", submitted_at=None):
    return {"id": rid, "state": state, "commit_id": commit, "body": _ELDER_TAG,
            "user": {"login": "grug-tribe[bot]"}, "submitted_at": submitted_at}


def _run(monkeypatch, llm, *, blocking, action="opened", threads=(),
         carried=(), reviews=(), author="alice", head_state="current",
         rerun_pending=False, diff=_DIFF, checks=None, head=_HEAD, model_prompts=None,
         pr_body=None, respond=None):
    """Drive one Tier-1 review; return (posted reviews, dismissed ids).
    `checks`, when given, collects every posted check-run.

    `head_state` is what GitHub says about the head when Elder checks it
    (#1781): "moved" models a push that landed after the run started."""
    posted: list[ReviewResult] = []
    dismissed: list[int] = []
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: head_state)

    def _review(evidence, *a, **kw):
        if model_prompts is not None:
            model_prompts.append(_build_messages(evidence, "v2")[1]["content"])
        return respond(evidence) if respond is not None else llm

    monkeypatch.setattr(cr_dispatch, "review_diff", _review)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **kw: (checks.append(a[3]) if checks is not None else None) or {},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, result, **kw: posted.append(result) or {"id": 500 + len(posted)},
    )
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: list(reviews))

    def _dismiss(*a, review_id, **kw):
        # As on GitHub: a dismissed review lists as DISMISSED afterward.
        dismissed.append(review_id)
        for review in reviews:
            if review["id"] == review_id:
                review["state"] = "DISMISSED"
        return {}

    monkeypatch.setattr(cr_dispatch, "dismiss_review", _dismiss)
    monkeypatch.setattr(
        cr_dispatch.carry_forward, "list_threads",
        lambda *a, **kw: None if threads is None else list(threads),
    )
    monkeypatch.setattr(
        cr_dispatch.carry_forward, "select_carried", lambda *a, **kw: tuple(carried),
    )
    payload = _payload(action)
    payload["pull_request"]["user"]["login"] = author
    payload["pull_request"]["head"]["sha"] = head
    if pr_body is not None:
        payload["pull_request"]["body"] = pr_body
    with patch("httpx.get", return_value=_diff_response(diff)):
        cr_dispatch.dispatch_code_review(
            payload, blocking=blocking, rerun_pending=rerun_pending,
        )
    return posted, dismissed


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_clean_review_posts_one_approve_review(monkeypatch, blocking):
    posted, _ = _run(monkeypatch, _clean(), blocking=blocking)
    assert [r.event for r in posted] == ["APPROVE"]
    assert posted[0].comments == ()
    assert posted[0].commit_id == _HEAD
    assert _ELDER_TAG in posted[0].body


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_clean_review_with_advisory_findings_approves(monkeypatch, blocking):
    """A medium finding is advice, not a block: the inline review carries it
    and still approves."""
    posted, _ = _run(monkeypatch, _with("medium"), blocking=blocking)
    assert [r.event for r in posted] == ["APPROVE"]
    assert len(posted[0].comments) == 1


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_standing_high_finding_requests_changes(monkeypatch, blocking):
    posted, _ = _run(monkeypatch, _with("high"), blocking=blocking)
    assert [r.event for r in posted] == ["REQUEST_CHANGES"]


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_carried_blocking_finding_requests_changes(monkeypatch, blocking):
    """A clean re-review with an earlier high finding still open requests
    changes, with no new inline comment to carry the state."""
    carried = (CarriedFinding(
        path="src/x.py", line=9, rule="sql-injection", severity="high",
        url="https://github.com/myorg/myrepo/pull/7#discussion_r1",
    ),)
    posted, _ = _run(
        monkeypatch, _clean(), blocking=blocking, action="synchronize",
        carried=carried,
    )
    assert [r.event for r in posted] == ["REQUEST_CHANGES"]
    assert posted[0].comments == ()
    assert _ELDER_TAG in posted[0].body


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
@pytest.mark.parametrize(
    "llm",
    [
        LlmReviewResponse(kind="all_failed", error="poolside: timeout"),
        LlmReviewResponse(kind="parse_failed", error="bad json"),
    ],
    ids=["all_failed", "parse_failed"],
)
def test_degraded_review_never_approves(monkeypatch, blocking, llm):
    """A fully degraded run has nothing to post inline and no verdict, so it
    posts no review at all (a COMMENT with nothing in it is never sent)."""
    posted, _ = _run(monkeypatch, llm, blocking=blocking)
    assert [r.event for r in posted] == []
    assert "APPROVE" not in [r.event for r in posted]


@pytest.mark.parametrize(
    ("llm", "expected"),
    [(_clean(), ["COMMENT"]), (_with("medium"), ["COMMENT"])],
    ids=["clean", "medium_finding"],
)
def test_unknown_carry_forward_never_approves(monkeypatch, llm, expected):
    """No thread listing: the clean pass cannot vouch for earlier findings.
    It posts exactly one COMMENT review, its inline findings if any, and
    says why the head is not approved."""
    posted, _ = _run(
        monkeypatch, llm, blocking=False, action="synchronize", threads=None,
    )
    assert [r.event for r in posted] == expected
    assert "APPROVE" not in [r.event for r in posted]
    assert "could not list its earlier findings" in posted[0].body


@pytest.mark.parametrize(
    ("llm", "expected"),
    [(_clean(), []), (_with("medium"), ["COMMENT"]), (_with("high"), ["COMMENT"])],
    ids=["clean", "medium_finding", "high_finding"],
)
def test_own_pull_request_gets_no_verdict_state(monkeypatch, llm, expected):
    """GitHub refuses a verdict review from a pull request's author, so a PR
    the Grug App opened gets no APPROVE or REQUEST_CHANGES: its findings,
    if any, ride exactly one COMMENT review."""
    posted, _ = _run(monkeypatch, llm, blocking=True, author="grug-tribe[bot]")
    events = [r.event for r in posted]
    assert events == expected
    assert "APPROVE" not in events and "REQUEST_CHANGES" not in events


def test_clean_advisory_rereview_withdraws_elders_stale_block(monkeypatch):
    """The verdict, not the check conclusion, withdraws an older block: an
    advisory-mode clean review approves and dismisses Elder's own block."""
    reviews = [_review(1, state="CHANGES_REQUESTED", commit=_HEAD, submitted_at=_BEFORE_RUN)]
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=False, action="synchronize", reviews=reviews,
    )
    assert [r.event for r in posted] == ["APPROVE"]
    assert dismissed == [1]


def test_clean_review_withdraws_a_same_head_block_from_an_earlier_started_run(monkeypatch):
    """Recency is the run start, not the post time: a block an earlier run
    posted after this run started is still that earlier run's verdict."""
    block = _review(1, state="CHANGES_REQUESTED", commit=_HEAD,
                    submitted_at="2999-01-01T00:00:00Z")
    block["body"] += "\n" + run_marker(datetime(2000, 1, 1, tzinfo=timezone.utc))
    _, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", reviews=[block],
    )
    assert dismissed == [1]


def test_clean_review_keeps_a_same_head_block_from_a_later_started_run(monkeypatch):
    block = _review(1, state="CHANGES_REQUESTED", commit=_HEAD, submitted_at=_BEFORE_RUN)
    block["body"] += "\n" + run_marker(datetime(2999, 1, 1, tzinfo=timezone.utc))
    _, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", reviews=[block],
    )
    assert dismissed == []


def test_degraded_rereview_withdraws_elders_older_approval(monkeypatch):
    """Fail closed: Elder's newest word on the head is "could not review",
    so an approval it gave earlier no longer stands."""
    reviews = [
        _review(1, state="APPROVED", commit="old0000"),
        _review(2, state="CHANGES_REQUESTED", commit="old0000"),
    ]
    _, dismissed = _run(
        monkeypatch, LlmReviewResponse(kind="all_failed", error="poolside: timeout"),
        blocking=True, action="synchronize", reviews=reviews,
    )
    assert dismissed == [1]


def test_rereview_withdraws_elders_approval_on_an_earlier_commit(monkeypatch):
    """#1781: the approval vouched for an older commit. A clean finish
    approves the new head again."""
    reviews = [_review(1, state="APPROVED", commit="old0000")]
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", reviews=reviews,
    )
    assert dismissed == [1]
    assert [r.event for r in posted] == ["APPROVE"]


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_degraded_rerun_pending_withdraws_elders_older_approval(monkeypatch, blocking):
    """#1781: a run that exits early to wait for its re-run cannot vouch
    for the head either, so the earlier approval is withdrawn first."""
    reviews = [_review(1, state="APPROVED", commit="old0000")]
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    _, dismissed = _run(
        monkeypatch, LlmReviewResponse(kind="all_failed", error="poolside: timeout"),
        blocking=blocking, action="synchronize", reviews=reviews, rerun_pending=True,
    )
    assert dismissed == [1]


def test_stale_rereview_withdraws_elders_older_approval(monkeypatch):
    """A queued re-review whose input went stale exits before any model
    call, after withdrawing the approval it can no longer stand behind."""
    reviews = [_review(1, state="APPROVED", commit="old0000")]
    monkeypatch.setattr(
        cr_dispatch, "_review_snapshot_freshness_failure",
        lambda **kw: {"persona": "code_reviewer", "result": "stale"},
    )
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="review", reviews=reviews,
    )
    assert posted == []
    assert dismissed == [1]


# --- grug#2130: a same-head approval survives a re-review with no case ------


@pytest.fixture
def _fresh(monkeypatch):
    """The queued `/grug improve` input is still current."""
    monkeypatch.setattr(
        cr_dispatch, "_review_snapshot_freshness_failure", lambda **kw: None,
    )


def _same_head_approval() -> list[dict]:
    """Elder's approval of this exact head, from a run that started earlier."""
    approval = _review(1, state="APPROVED", commit=_HEAD, submitted_at=_BEFORE_RUN)
    approval["body"] += "\n" + run_marker(datetime(2000, 1, 1, tzinfo=timezone.utc))
    return [approval]


def _low_confidence() -> LlmReviewResponse:
    """Built by the ladder's own constructor for a short empty answer no
    later model replaced, the response infra#10063's re-reviews ended on."""
    response = llm_client._untrusted_empty_review(
        Backend.CAVE, "nemotron-3.5-super-vl", ("nemotron-3.5-super-vl",), None,
        "self-hosted",
    )
    assert llm_client._is_low_confidence_review(response)
    return response


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
@pytest.mark.parametrize("rerun_pending", [True, False], ids=["held", "published"])
@pytest.mark.usefixtures("_fresh")
def test_low_confidence_rereview_keeps_the_same_head_approval(
    monkeypatch, blocking, rerun_pending,
):
    """infra#10063: a `/grug improve` held behind the approving run started
    right after it, withdrew the approval before any model call, then ended
    low-confidence with nothing blocking. It read the same head and found
    nothing against it, so the approval stands."""
    reviews = _same_head_approval()
    posted, dismissed = _run(
        monkeypatch, _low_confidence(), blocking=blocking, action="review",
        reviews=reviews, rerun_pending=rerun_pending,
    )
    assert dismissed == []
    assert reviews[0]["state"] == "APPROVED"
    assert "APPROVE" not in [r.event for r in posted]


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
@pytest.mark.usefixtures("_fresh")
def test_blocking_rereview_withdraws_the_same_head_approval(monkeypatch, blocking):
    """Fail closed: a re-review that finds a block on the same head
    withdraws the approval an earlier run gave it."""
    posted, dismissed = _run(
        monkeypatch, _with("high"), blocking=blocking, action="review",
        reviews=_same_head_approval(),
    )
    assert [r.event for r in posted] == ["REQUEST_CHANGES"]
    assert dismissed == [1]


@pytest.mark.usefixtures("_fresh")
def test_unvouched_rereview_withdraws_the_same_head_approval(monkeypatch):
    """A non-degraded COMMENT that cannot vouch (earlier findings unlisted)
    still withdraws the same-head approval."""
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="review", threads=None,
        reviews=_same_head_approval(),
    )
    assert [r.event for r in posted] == ["COMMENT"]
    assert dismissed == [1]


@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_push_after_the_run_started_leaves_the_newer_block_and_no_approval(
    monkeypatch, blocking,
):
    """#1781: run A reviews the old head; a push lands and run B blocks the
    new head. A finishes clean: it must not approve the old head, and must
    not dismiss B's block or any approval on the new head."""
    newer_block = _review(1, state="CHANGES_REQUESTED", commit="new9999")
    newer_block["body"] += "\n" + run_marker(datetime(2999, 1, 1, tzinfo=timezone.utc))
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=blocking, action="synchronize",
        reviews=[newer_block, _review(2, state="APPROVED", commit="new9999")],
        head_state="moved",
    )
    assert "APPROVE" not in [r.event for r in posted]
    assert dismissed == []


def test_unconfirmed_head_never_approves(monkeypatch):
    """Fail closed: the head lookup failed, so the approval is not posted."""
    posted, _ = _run(monkeypatch, _clean(), blocking=True, head_state="unknown")
    assert "APPROVE" not in [r.event for r in posted]


def test_approving_run_never_dismisses_a_block_on_another_commit(monkeypatch):
    """Only a same-head block from an earlier-started run is withdrawn; a
    block on another commit may belong to a newer push (#1781)."""
    reviews = [_review(1, state="CHANGES_REQUESTED", commit="other00")]
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", reviews=reviews,
    )
    assert [r.event for r in posted] == ["APPROVE"]
    assert dismissed == []


# --- #1781: every exit withdraws approvals on other commits -----------------


def _old_approval() -> list[dict]:
    return [_review(1, state="APPROVED", commit="old0000")]


def test_config_skip_exit_withdraws_an_approval_on_another_commit(monkeypatch):
    monkeypatch.setattr(cr_dispatch, "pr_skip_rule", lambda *a, **k: "skip_prs: bots")
    reviews = _old_approval()
    posted, dismissed = _run(monkeypatch, _clean(), blocking=True, reviews=reviews)
    assert posted == []
    assert dismissed == [1]


def test_carried_verdict_exit_withdraws_an_approval_on_another_commit(monkeypatch):
    monkeypatch.setattr(
        cr_dispatch.carry_verdict, "carry_if_unchanged",
        lambda *a, **k: {"persona": "code_reviewer", "result": "pass", "carried_from": "prior"},
    )
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, reviews=_old_approval(),
    )
    assert posted == []
    assert dismissed == [1]


def test_degraded_fetch_exit_withdraws_an_approval_on_another_commit(monkeypatch):
    def _down(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", _down)
    posted, dismissed = _run(
        monkeypatch, _clean(), blocking=True, reviews=_old_approval(),
    )
    assert "APPROVE" not in [r.event for r in posted]
    assert dismissed == [1]


def test_exception_exit_withdraws_an_approval_on_another_commit(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(cr_dispatch, "parse_diff", _boom)
    reviews = _old_approval()
    with pytest.raises(RuntimeError):
        _run(monkeypatch, _clean(), blocking=True, reviews=reviews)
    assert reviews[0]["state"] == "DISMISSED"


def test_first_review_exit_keeps_this_heads_approval(monkeypatch):
    """The final withdrawal touches other commits only: the approval this
    run just posted on its head stands."""
    reviews = _old_approval() + [_review(2, state="APPROVED", commit=_HEAD)]
    posted, dismissed = _run(monkeypatch, _clean(), blocking=True, reviews=reviews)
    assert [r.event for r in posted] == ["APPROVE"]
    assert dismissed == [1]


# --- #1781: no approval over unreviewed code ---------------------------------


def _with_file(path: str, body: str = "+x = 1\n") -> str:
    lines = body.count("\n")
    return _DIFF + (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,1 +1,{lines + 1} @@\n context\n{body}"
    )


_REVIEW_LEDGER = "logs/review-ledger.jsonl"


def _ledger_row(finding="One independent test assertion"):
    return json.dumps({
        "repo": "example/project", "pr": 1, "reviewer": "reviewer",
        "class": "test-fidelity", "finding": finding, "verdict": "fixed",
    })


def test_small_ledger_append_is_reviewed_without_fetching_its_history(monkeypatch):
    token = "gh" + "p_" + "x" * 40
    fetched_paths = []

    def fetch_contents(_token, _owner, _repo, paths, _ref, **_kwargs):
        fetched_paths.extend(paths)
        return {
            path: "historical-ledger-row" for path in paths if path == _REVIEW_LEDGER
        }

    monkeypatch.setattr(cr_dispatch, "fetch_file_contents", fetch_contents)
    prompts, checks = [], []
    posted, _ = _run(
        monkeypatch, _clean(), blocking=True,
        diff=_with_file(_REVIEW_LEDGER, "+" + _ledger_row("Fixture value " + token) + "\n"),
        model_prompts=prompts, checks=checks,
    )

    assert fetched_paths.count("src/x.py") >= 1
    assert _REVIEW_LEDGER not in fetched_paths
    assert "src/x.py" in prompts[0]
    assert _REVIEW_LEDGER in prompts[0]
    assert "Fixture value [REDACTED:github-pat]" in prompts[0]
    assert token not in prompts[0]
    assert "historical-ledger-row" not in prompts[0]
    assert "Elder does not approve this head" not in checks[-1].summary
    assert [review.event for review in posted] == ["APPROVE"]


def _ignore_docs(monkeypatch):
    from personas.code_reviewer.repo_config import parse_repo_config

    config = parse_repo_config("ignore:\n  - 'docs/**'\n")
    monkeypatch.setattr(cr_dispatch, "_load_pr_repo_config", lambda *a, **k: config)


@pytest.mark.parametrize("kind", [
    "excluded", "oversized", "ignored", "ledger-other-path", "ledger-malformed", "ledger-oversized",
    "ledger-cohort-unread",
])
@pytest.mark.parametrize("blocking", [False, True], ids=["advisory", "blocking"])
def test_unreviewed_path_never_approves_and_is_named(monkeypatch, kind, blocking):
    """Elder approves only code it read. A changed path dropped before the
    model saw it (data or generated, too big for any cohort, or ignored by
    `.grug.yaml`) leaves the head unvouched, and the summary names it."""
    if kind == "excluded":
        path, body = "data/rows.csv", "+a,b\n"
    elif kind == "oversized":
        path, body = "src/huge.py", "".join(f"+v{i} = {i}\n" for i in range(2000))
        monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    elif kind == "ledger-other-path":
        path, body = "data/" + _REVIEW_LEDGER, "+" + _ledger_row() + "\n"
        contents = {"src/x.py": "context\nnew1\nnew2\n", path: _ledger_row()}
        monkeypatch.setattr(
            cr_dispatch, "fetch_file_contents",
            lambda _token, _owner, _repo, paths, _ref, **_kwargs: {
                name: contents[name] for name in paths if name in contents
            },
        )
    elif kind == "ledger-malformed":
        path, body = _REVIEW_LEDGER, "+{bad json\n"
    elif kind == "ledger-oversized":
        path, body = _REVIEW_LEDGER, "+" + _ledger_row("x" * (13 * 1024)) + "\n"
    elif kind == "ledger-cohort-unread":
        path, body = _REVIEW_LEDGER, "+" + _ledger_row("x" * 2100) + "\n"
        monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    else:
        path, body = "docs/guide.md", "+words\n"
        _ignore_docs(monkeypatch)
    checks: list = []
    prompts: list = []
    posted, _ = _run(
        monkeypatch, _clean(), blocking=blocking, diff=_with_file(path, body),
        checks=checks, model_prompts=prompts,
    )
    assert "APPROVE" not in [r.event for r in posted]
    if kind == "ledger-other-path":
        assert path in prompts[0]
        assert "REVIEW COVERAGE" in prompts[0]
        assert "Do not report `unsupported-claim` solely" in prompts[0]
    summary = checks[-1].summary
    assert "Elder does not approve this head" in summary
    assert f"`{path}`" in summary.split("Elder does not approve this head", 1)[1]


def test_prompt_names_oversized_single_line_json_described_in_pr_body(monkeypatch):
    """A claim about an oversized JSON path sees the exact coverage reason,
    even while a separate changed Python file remains reviewable."""
    path = "pr_903581e4.json"
    payload = '{"records":"' + "x" * 3000 + '"}'
    diff = _with_file(path, f"+{payload}\n")
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    prompts: list = []
    checks: list = []
    posted, _ = _run(
        monkeypatch, _clean(), blocking=True, diff=diff, checks=checks,
        model_prompts=prompts,
        pr_body=f"This change updates generated records in `{path}`.",
    )

    assert "APPROVE" not in [review.event for review in posted]
    assert path in prompts[0]
    assert "This change updates generated records" in prompts[0]
    assert "REVIEW COVERAGE" in prompts[0]
    assert "Do not report `unsupported-claim` solely" in prompts[0]
    assert "Elder does not approve this head" in checks[-1].summary


def test_hunk_that_splits_into_a_few_pieces_is_read_and_the_note_says_so(monkeypatch):
    """#1747: a hunk over one cohort that fits a few pieces is read in full
    (so it is not an unreviewed path) and the summary records the
    compression. A hunk that needs far more pieces is still dropped, named
    and never approved (the oversized case above)."""
    body = "".join(f"+v{i} = {i}\n" for i in range(400))
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    checks: list = []
    _run(
        monkeypatch, _clean(), blocking=True,
        diff=_with_file("src/huge.py", body), checks=checks,
    )
    summary = checks[-1].summary
    assert "Compressed: the change to `src/huge.py`" in summary
    assert "Elder does not approve this head" not in summary


def _oversized(monkeypatch) -> str:
    """A whole-file rewrite (line endings, say) too big for any cohort."""
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    return _with_file(
        "src/huge.py", "".join(f"+v{i} = {i}\n" for i in range(2000)),
    )


@pytest.mark.parametrize("llm", ["clean", "advisory"])
def test_unread_path_closure_never_says_nothing_blocks(monkeypatch, llm):
    """A head Elder will not approve never closes on "Nothing needs to
    change" or "Nothing here blocks": the last line says it is not approved
    and why, and names the file it did not read."""
    checks: list = []
    _run(
        monkeypatch, _clean() if llm == "clean" else _with("low"), blocking=True,
        diff=_oversized(monkeypatch), checks=checks,
    )
    last = checks[-1].summary.rstrip().splitlines()[-1]
    assert "Nothing" not in last.split(" but ")[-1]
    assert "does not approve" in last
    assert last not in (
        pinned_review.CLOSURE_NOTHING,
        pinned_review.CLOSURE_ADVISORY_ONLY,
    )


@pytest.mark.parametrize("llm", ["clean", "advisory"])
def test_unread_path_review_says_why_it_is_not_an_approval(monkeypatch, llm):
    """The formal review is what a merge gate and the author read. When a
    passing check comes without an approval, Elder posts a review that says
    so and names the file it skipped as too large, with or without findings."""
    posted, _ = _run(
        monkeypatch, _clean() if llm == "clean" else _with("low"), blocking=True,
        diff=_oversized(monkeypatch),
    )
    assert [r.event for r in posted] == ["COMMENT"]
    body = posted[0].body
    assert "Elder does not approve this head" in body
    assert "`src/huge.py`" in body
    assert "too large" in body


def test_deferred_approval_comment_carries_no_withheld_note(monkeypatch):
    """A clean head whose approval is only deferred is not a withheld one:
    no not-approved note is posted for it."""
    posted, _ = _run(monkeypatch, _clean(), blocking=True)
    assert all("does not approve" not in r.body for r in posted)


def test_unreviewed_path_still_requests_changes_on_a_block(monkeypatch):
    _ignore_docs(monkeypatch)
    posted, _ = _run(
        monkeypatch, _with("high"), blocking=True,
        diff=_with_file("docs/guide.md", "+words\n"),
    )
    assert [r.event for r in posted][-1] == "REQUEST_CHANGES"


_HEAD2 = "feed5678beef"
_HUGE = "".join(f"+v{i} = {i}\n" for i in range(2000))
_OTHER = """diff --git a/src/y.py b/src/y.py
--- a/src/y.py
+++ b/src/y.py
@@ -1,1 +1,2 @@
 context
+y = 2
"""


def test_unreviewed_path_is_not_skipped_by_the_next_delta_review(monkeypatch):
    """#1781: push 1 carries a file too big to review, so it gets no
    approval. Push 2 touches only another file. The Living Hunt baseline
    must not have moved past push 1, or push 2's delta would skip the big
    file and approve code nobody read."""
    import adapters.install_store as store

    baseline: dict = {}
    monkeypatch.setattr(store, "get_elder_last_reviewed", lambda **k: baseline.get("head"))
    monkeypatch.setattr(
        store, "put_elder_last_reviewed", lambda **k: baseline.update(head=k["head_sha"]),
    )
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    full_pr = _with_file("src/huge.py", _HUGE) + _OTHER
    heads = iter((_HEAD, _HEAD2))
    current = {}

    def _snapshot(*a, **k):
        return ("id", current["head"], "open", False)

    monkeypatch.setattr(cr_dispatch, "_fetch_current_review_snapshot", _snapshot)
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff_with_scope", lambda *a, **k: (_OTHER, True, False),
    )

    current["head"] = next(heads)
    first, _ = _run(
        monkeypatch, _clean(), blocking=True, diff=_with_file("src/huge.py", _HUGE),
    )
    current["head"] = next(heads)
    second, _ = _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", diff=full_pr,
        head=_HEAD2,
    )

    assert "APPROVE" not in [r.event for r in first]
    assert "APPROVE" not in [r.event for r in second]


def test_lock_files_are_left_to_the_lock_check():
    """A lock file the model skipped is the lock check's to vouch for
    (`lock_check.unreviewed`), so it is not counted twice; every other
    dropped path is named once, in diff order."""
    assert cr_dispatch._unreviewed_paths(
        excluded=("uv.lock", "data/rows.csv"),
        oversized=("src/huge.py", "data/rows.csv"),
        ignored=("docs/guide.md",),
    ) == ("data/rows.csv", "src/huge.py", "docs/guide.md")


# --- the pure verdict rule ----------------------------------------------------


def _evaluation(conclusion, degraded_reason=None) -> CodeReviewEvaluation:
    return CodeReviewEvaluation(
        findings=(), conclusion=conclusion, degraded_reason=degraded_reason,
    )


def _published_failure() -> CodeReviewEvaluation:
    return CodeReviewEvaluation(
        findings=(Finding(
            file="a.py", line=1, severity="high", rule_name="null-deref",
            message="the pointer is unchecked", suggestion=None,
        ),),
        conclusion="failure",
    )


@pytest.mark.parametrize(
    ("evaluation", "kwargs", "event"),
    [
        (_evaluation("success"), {"conclusion": "neutral"}, "APPROVE"),
        (_evaluation("success"), {"conclusion": "success"}, "APPROVE"),
        (_evaluation("success"), {"conclusion": "neutral", "vouched": False}, "COMMENT"),
        # grug#2144: nothing published. An empty failure is a comment, and a
        # success whose check failed is a comment, never an approval.
        (_evaluation("success"), {"conclusion": "failure"}, "COMMENT"),
        (_evaluation("success"), {"conclusion": "neutral", "carried_blocking": True},
         "REQUEST_CHANGES"),
        (_evaluation("failure"), {"conclusion": "neutral"}, "COMMENT"),
        (_evaluation("failure"), {"conclusion": "failure", "vouched": False}, "COMMENT"),
        (_published_failure(), {"conclusion": "failure"}, "REQUEST_CHANGES"),
        (_published_failure(), {"conclusion": "neutral"}, "REQUEST_CHANGES"),
        (_evaluation("failure", "partial_review"), {"conclusion": "failure"}, "COMMENT"),
        (_evaluation("neutral", "all_failed"), {"conclusion": "failure"}, "COMMENT"),
        (_evaluation("neutral", "no_diff"), {"conclusion": "neutral"}, "COMMENT"),
        # A neutral evaluation with no findings and no degradation is not an
        # approval, even when the run is vouched (grug#2144).
        (_evaluation("neutral"), {"conclusion": "neutral"}, "COMMENT"),
        (_evaluation("success"), {"conclusion": "success", "superseded": True}, "COMMENT"),
        (_evaluation("failure"), {"conclusion": "failure", "superseded": True}, "COMMENT"),
    ],
)
def test_verdict_event(evaluation, kwargs, event):
    assert verdict_event(evaluation, **kwargs) == event


def test_a_40000_line_file_is_named_and_never_approved_live(monkeypatch):
    """#1747: at the default cohort budget a 40,000 line added file needs
    about 30 pieces, over the bound, so live Elder drops it, names it and
    does not approve. Same bound as the replay harness."""
    body = "".join(f"+v{i} = {i}\n" for i in range(40_000))
    checks: list = []
    posted, _ = _run(
        monkeypatch, _clean(), blocking=True,
        diff=_with_file("src/huge.py", body), checks=checks,
    )
    assert "APPROVE" not in [r.event for r in posted]
    summary = checks[-1].summary
    assert "Compressed: the change to `src/huge.py`" not in summary
    assert "`src/huge.py`" in summary.split("Elder does not approve this head", 1)[1]


# --- #1926: a pass after a fix round reads the fix fresh -----------------------

_PRIOR_HEAD = "prior0001head"
_PRIOR_VERDICT = "PRIOR-ROUND-VERDICT-TEXT sql-injection on line 9 was flagged"
_FIX_DELTA = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,2 +1,3 @@
 context
-old
+new1
+result = eval(request_body)
"""
_FIX_FULL = _DIFF + _FIX_DELTA.split("@@ -1,2 +1,3 @@\n", 1)[1]


def _second_pass(monkeypatch, *, respond, prompts, reviews=(), carried=()):
    """Drive a re-review after a fix round: a prior head is stored, so the
    model is handed only the prior..head delta."""
    import adapters.install_store as store

    monkeypatch.setattr(store, "get_elder_last_reviewed", lambda **k: _PRIOR_HEAD)
    monkeypatch.setattr(store, "put_elder_last_reviewed", lambda **k: None)
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff_with_scope", lambda *a, **k: (_FIX_DELTA, True, False),
    )
    return _run(
        monkeypatch, _clean(), blocking=True, action="synchronize", diff=_FIX_FULL,
        reviews=reviews, carried=carried, model_prompts=prompts, respond=respond,
    )


def test_second_pass_prompt_holds_no_prior_review_text(monkeypatch):
    """#1926 AC1: the prompt of a pass after a fix round carries the fix
    delta and the PR intent, and nothing the earlier round said: not its
    review body, not the finding it carried forward."""
    prior = _review(1, state="CHANGES_REQUESTED", commit="old0000", submitted_at=_BEFORE_RUN)
    prior["body"] += "\n" + _PRIOR_VERDICT
    carried = (CarriedFinding(
        path="src/x.py", line=9, rule="sql-injection", severity="high",
        url="https://github.com/myorg/myrepo/pull/7#discussion_r1",
    ),)
    prompts: list[str] = []
    hunks: list[str] = []

    def _record(evidence) -> LlmReviewResponse:
        hunks.extend(h.body for h in evidence.hunks)
        return _clean()

    _second_pass(monkeypatch, respond=_record, prompts=prompts,
                 reviews=[prior], carried=carried)

    assert len(prompts) == 1
    # The model's diff is the fix delta, not the first round's code.
    assert hunks and all("new2" not in body for body in hunks)
    assert "eval(request_body)" in prompts[0]
    assert "Preserve PR intent" in prompts[0]
    for leaked in (_PRIOR_VERDICT, "PRIOR-ROUND-VERDICT", "sql-injection", "discussion_r1"):
        assert leaked not in prompts[0]


def test_fix_commit_that_adds_a_new_defect_is_caught_on_the_second_pass(monkeypatch):
    """#1926 AC3: the fix commit adds `eval(request_body)`.
    The delta prompt shows that line, a model that reads it flags it, and
    the head is blocked, with the earlier finding still carried (AC2 is
    `test_carried_blocking_finding_requests_changes`)."""
    def _reads_the_delta(evidence) -> LlmReviewResponse:
        new_defect = any("eval(request_body)" in h.body for h in evidence.hunks)
        if not new_defect:
            return _clean()
        return LlmReviewResponse(
            kind="reviewed", backend_used=Backend.POOLSIDE,
            findings=(LlmFinding(
                path="src/x.py", line=3, rule="code-injection",
                severity="high", message="eval of request data",  # type: ignore[arg-type]
            ),),
        )

    prompts: list[str] = []
    posted, _ = _second_pass(monkeypatch, respond=_reads_the_delta, prompts=prompts)

    assert [r.event for r in posted] == ["REQUEST_CHANGES"]
    assert len(posted[0].comments) == 1
    assert "eval(request_body)" in prompts[0]


def _missing_hunk_claim(path: str) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(LlmFinding(
            path="src/x.py", line=2, rule="unsupported-claim", severity="medium",
            message=(
                f"The PR body says `{path}` was updated, but the diff has no "
                "hunk for that file."
            ),
        ),),
        backend_used=Backend.POOLSIDE,
    )


def test_missing_hunk_claim_about_an_oversized_json_path_is_not_published(monkeypatch):
    """#2061 / #2059: one reviewable file plus an oversized single-line JSON
    edit the body describes. Even when the model reports the missing hunk
    anyway, the finding is dropped and the head stays unapproved."""
    path = "pr_903581e4.json"
    diff = _with_file(path, '+{"records":"' + "x" * 3000 + '"}\n')
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 2000)
    checks: list = []
    posted, _ = _run(
        monkeypatch, _missing_hunk_claim(path), blocking=True, diff=diff,
        checks=checks, pr_body=f"This change updates generated records in `{path}`.",
    )

    assert all(r.comments == () for r in posted)
    assert "APPROVE" not in [r.event for r in posted]
    assert "Elder does not approve this head" in checks[-1].summary


def test_missing_hunk_claim_about_a_read_path_is_still_published(monkeypatch):
    """The control: the same claim about a path Elder did read is a real gap."""
    path = "docs/guide.md"
    posted, _ = _run(
        monkeypatch, _missing_hunk_claim(path), blocking=True,
        diff=_with_file(path, "+words\n"),
    )
    assert sum(len(r.comments) for r in posted) == 1
