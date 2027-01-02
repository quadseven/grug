"""Living Hunt (#557): last-reviewed head + delta scope."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest

from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.persona import _changed_line_text


@pytest.fixture(autouse=True)
def _github_reads_answer_401_offline(monkeypatch):
    """The delta-scope assertions read what the model saw and what was
    published, never the best-effort GitHub reads around them. Unmocked,
    those reads (list_reviews, get_review_comments, repo file reads, prior
    review comments, code search) make real api.github.com round-trips per
    test and get a 401 with the fake token, which the best-effort paths
    swallow: dead time, and a flake offline. This answers the same 401 at
    httpx.Client.send, the one seam every request passes through — the
    module-level httpx.get helpers, the shared pooled client and
    cross_file's own client alike — so each path takes exactly the branch
    it takes today, with no DNS, TLS or request. A test that exercises a
    seam itself patches it innermost and wins (the fetch_pr_diff fakes on
    httpx.get, _lane_work_on_delta's fetch_file_contents spy, the steering
    test's _load_repo_docs / _load_repo_ruff_policy)."""
    def _offline_send(self, request, **_k):
        # The body GitHub answers a bad token with, so a path that reads the
        # refusal's message sees what it sees today.
        return httpx.Response(
            401,
            json={
                "message": "Bad credentials",
                "documentation_url": "https://docs.github.com/rest",
            },
            request=request,
        )

    monkeypatch.setattr(httpx.Client, "send", _offline_send)


def test_summary_markdown_includes_living_range():
    ev = CodeReviewEvaluation(
        findings=(
            Finding(
                file="x.py", line=1, severity="high", rule_name="null-deref",
                message="m", suggestion=None,
            ),
        ),
        conclusion="failure",
    )
    title, summary = cr_dispatch._summary_markdown(
        ev, living_range="abc12345..def67890",
    )
    assert "Living Hunt abc12345..def67890" in title
    assert "Living Hunt: reviewing `abc12345..def67890`" in summary


def test_summary_markdown_omits_living_range_when_empty():
    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    title, summary = cr_dispatch._summary_markdown(ev)
    assert "Living Hunt" not in title
    assert "Living Hunt" not in summary


def test_clean_living_hunt_names_delta_in_title_and_scope():
    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    title, summary = cr_dispatch._summary_markdown(
        ev, living_range="abc12345..def67890",
    )
    assert title.startswith("Living Hunt abc12345..def67890 - ")
    assert "walked the delta diff" in summary
    assert "walked the whole diff" not in summary


def test_degraded_living_hunt_names_delta_in_title():
    ev = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="timeout",
    )
    title, _ = cr_dispatch._summary_markdown(
        ev, living_range="abc12345..def67890",
    )
    assert title.startswith("Living Hunt abc12345..def67890 - ")


def test_fetch_pr_diff_scope_reports_full_fallback(monkeypatch):
    responses = [
        httpx.Response(422, request=httpx.Request("GET", "https://compare")),
        httpx.Response(
            200, text="full diff",
            request=httpx.Request("GET", "https://pull"),
        ),
    ]
    requested_urls: list[str] = []

    def fake_get(url: str, **_kwargs):
        requested_urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(
        cr_dispatch.httpx, "get", fake_get,
    )

    diff, used_compare, _rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token", "owner", "repo", 7, base_sha="abc", head_sha="def",
    )

    assert diff == "full diff"
    assert used_compare is False
    assert requested_urls == [
        "https://api.github.com/repos/owner/repo/compare/abc...def",
        "https://api.github.com/repos/owner/repo/pulls/7",
    ]


def test_fetch_pr_diff_scope_zippie_127_diverged_baseline_falls_back(monkeypatch):
    """grug#845, reproduced live on quadseven/zippie PR #127 and verified
    independently against the GitHub compare API: a diff-media-type
    compare between a non-ancestor base and the PR head returns 200 with a
    REAL (but wrong) diff - nothing about that response says the history
    diverged. Using the recorded compare response
    (`GET .../compare/4dbd2011...2a913a31` -> `status: diverged, ahead_by:
    18, behind_by: 2`) rather than a live call, per acceptance criterion 2."""
    responses = [
        # 1. the JSON-media-type preflight check on the range - the recorded
        #    zippie #127 response.
        httpx.Response(
            200,
            json={"status": "diverged", "ahead_by": 18, "behind_by": 2},
            request=httpx.Request("GET", "https://compare-json"),
        ),
        # 2. fallback directly to the ordinary mutable PR diff without
        #    downloading the discarded compare diff.
        httpx.Response(
            200, text="the real PR #127 diff",
            request=httpx.Request("GET", "https://pull"),
        ),
    ]
    requested_urls: list[str] = []

    def fake_get(url: str, **_kwargs):
        requested_urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get)

    diff, used_compare, _rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token", "quadseven", "zippie", 127,
        base_sha="4dbd2011", head_sha="2a913a31",
    )

    assert diff == "the real PR #127 diff"
    assert used_compare is False   # rejected baseline - never silently trusted
    assert requested_urls == [
        "https://api.github.com/repos/quadseven/zippie/compare/4dbd2011...2a913a31",
        "https://api.github.com/repos/quadseven/zippie/pulls/127",
    ]


def test_fetch_pr_diff_scope_behind_baseline_falls_back(monkeypatch):
    """A base AHEAD of head (status: behind) is just as unusable as
    diverged - head moved backward relative to the stored pointer, which
    should never happen for an honest git history but must still degrade
    safely rather than being trusted."""
    responses = [
        httpx.Response(
            200, json={"status": "behind", "ahead_by": 0, "behind_by": 3},
            request=httpx.Request("GET", "https://compare-json"),
        ),
        httpx.Response(200, text="full diff", request=httpx.Request("GET", "https://pull")),
    ]
    requested_urls: list[str] = []

    def fake_get(url: str, **_kw):
        requested_urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get)

    diff, used_compare, _rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token", "owner", "repo", 7, base_sha="abc", head_sha="def",
    )
    assert diff == "full diff"
    assert used_compare is False
    assert len(requested_urls) == 2


def test_fetch_pr_diff_scope_clean_ahead_baseline_uses_compare(monkeypatch):
    """The happy path is unchanged: a genuine ancestor base (status: ahead,
    behind_by: 0) still returns the scoped delta diff, not the full PR."""
    responses = [
        httpx.Response(
            200,
            json={
                "status": "ahead", "ahead_by": 3, "behind_by": 0,
                "commits": [_commit("c1", "p0"), _commit("c2", "c1"),
                            _commit("c3", "c2")],
            },
            request=httpx.Request("GET", "https://compare-json"),
        ),
        httpx.Response(200, text="the real delta diff", request=httpx.Request("GET", "https://compare-diff")),
    ]
    monkeypatch.setattr(cr_dispatch.httpx, "get", lambda url, **kw: responses.pop(0))

    diff, used_compare, _rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token", "owner", "repo", 7, base_sha="abc", head_sha="def",
    )
    assert diff == "the real delta diff"
    assert used_compare is True


def _commit(sha: str, *parents: str) -> dict:
    return {"sha": sha, "parents": [{"sha": p} for p in parents]}


def test_fetch_pr_diff_scope_merge_from_main_reviews_pr_own_diff(monkeypatch):
    """grug#1092: reviewed SHA -> merge of main -> head. The compare is
    `ahead` with behind_by 0, but its diff carries main's changes. The range
    holds a merge commit, so the PR's own diff must be reviewed instead."""
    pr_only = "diff --git a/feature.py b/feature.py\n"
    responses = [
        httpx.Response(
            200,
            json={
                "status": "ahead", "ahead_by": 3, "behind_by": 0,
                "commits": [
                    _commit("m1", "reviewed", "main-tip"),
                    _commit("m0", "main-tip", "main-prev"),
                    _commit("h1", "m1"),
                ],
            },
            request=httpx.Request("GET", "https://compare-json"),
        ),
        httpx.Response(
            200, text=pr_only, request=httpx.Request("GET", "https://pull"),
        ),
    ]
    urls: list[str] = []

    def fake_get(url: str, **_kw):
        urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get)

    diff, used_compare, rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token", "owner", "repo", 7, base_sha="reviewed", head_sha="h1",
    )
    assert "walkthrough/related.py" not in diff
    assert "feature.py" in diff
    assert used_compare is False
    assert rejected is True
    assert urls == [
        "https://api.github.com/repos/owner/repo/compare/reviewed...h1",
        "https://api.github.com/repos/owner/repo/pulls/7",
    ]


def test_compare_is_clean_ancestor_rejects_range_with_merge_commit(monkeypatch):
    body = {
        "status": "ahead", "ahead_by": 2, "behind_by": 0,
        "commits": [_commit("m1", "a", "b"), _commit("h1", "m1")],
    }
    monkeypatch.setattr(
        cr_dispatch.httpx, "get",
        lambda url, **kw: httpx.Response(
            200, json=body, request=httpx.Request("GET", url)),
    )
    assert review_publish._compare_is_clean_ancestor(
        "token", "owner", "repo", "a", "h1") is False


def test_compare_is_clean_ancestor_fails_closed_on_truncated_commit_list(
    monkeypatch,
):
    """GitHub caps `commits` per page; a list shorter than ahead_by cannot
    prove the absence of a merge commit."""
    body = {
        "status": "ahead", "ahead_by": 400, "behind_by": 0,
        "commits": [_commit("c1", "c0")],
    }
    monkeypatch.setattr(
        cr_dispatch.httpx, "get",
        lambda url, **kw: httpx.Response(
            200, json=body, request=httpx.Request("GET", url)),
    )
    assert review_publish._compare_is_clean_ancestor(
        "token", "owner", "repo", "a", "h1") is False


def test_compare_is_clean_ancestor_accepts_linear_fast_forward(monkeypatch):
    body = {
        "status": "ahead", "ahead_by": 2, "behind_by": 0,
        "commits": [_commit("c1", "a"), _commit("c2", "c1")],
    }
    monkeypatch.setattr(
        cr_dispatch.httpx, "get",
        lambda url, **kw: httpx.Response(
            200, json=body, request=httpx.Request("GET", url)),
    )
    assert review_publish._compare_is_clean_ancestor(
        "token", "owner", "repo", "a", "c2") is True


def test_fetch_pr_diff_scope_diverged_reports_baseline_rejected(monkeypatch):
    """grug#845's last criterion: a rejected baseline must be REPORTED, not
    just logged. The fetch layer distinguishes \"baseline unusable because
    diverged\" (rejected=True) from \"baseline unavailable\" (404/422,
    rejected=False) so the summary can say which happened."""
    responses = [
        httpx.Response(
            200,
            json={"status": "diverged", "ahead_by": 18, "behind_by": 2},
            request=httpx.Request("GET", "https://compare-json"),
        ),
        httpx.Response(200, text="full diff", request=httpx.Request("GET", "https://pull")),
    ]
    requested_urls: list[str] = []

    def fake_get(url: str, **_kw):
        requested_urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get)

    diff, used_compare, baseline_rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token",
        "owner",
        "repo",
        7,
        base_sha="abc",
        head_sha="def",
    )
    assert diff == "full diff"
    assert used_compare is False
    assert baseline_rejected is True
    assert len(requested_urls) == 2


@pytest.mark.parametrize("status_code", [406, 429, 502])
def test_fetch_pr_diff_scope_does_not_fallback_on_406_or_5xx(monkeypatch, status_code):
    """Non-404/422 errors (406, 429, 502) from either the compare JSON preflight
    or the compare diff GET must raise httpx.HTTPStatusError immediately without
    issuing a fallback GET to /pulls/{pull_number}."""
    # Case 1: error returned on the JSON preflight compare call.
    urls_preflight: list[str] = []

    def fake_get_preflight(url: str, **_kw):
        urls_preflight.append(url)
        return httpx.Response(status_code, request=httpx.Request("GET", url))

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get_preflight)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        cr_dispatch.fetch_pr_diff_with_scope(
            "token", "owner", "repo", 7, base_sha="abc", head_sha="def",
        )
    assert exc_info.value.response.status_code == status_code
    assert urls_preflight == [
        "https://api.github.com/repos/owner/repo/compare/abc...def",
    ]

    # Case 2: JSON preflight is clean, then compare diff GET returns 406/429/502.
    urls_diff: list[str] = []
    responses = [
        httpx.Response(
            200,
            json={
                "status": "ahead", "ahead_by": 1, "behind_by": 0,
                "commits": [_commit("c1", "abc")],
            },
            request=httpx.Request("GET", "https://compare-json"),
        ),
        httpx.Response(
            status_code,
            request=httpx.Request("GET", "https://compare-diff"),
        ),
    ]

    def fake_get_diff(url: str, **_kw):
        urls_diff.append(url)
        return responses.pop(0)

    monkeypatch.setattr(cr_dispatch.httpx, "get", fake_get_diff)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        cr_dispatch.fetch_pr_diff_with_scope(
            "token", "owner", "repo", 7, base_sha="abc", head_sha="def",
        )
    assert exc_info.value.response.status_code == status_code
    assert all("/pulls/" not in u for u in urls_diff)
    assert len(urls_diff) == 2


def test_fetch_pr_diff_scope_unavailable_baseline_is_not_rejected(monkeypatch):
    """A 404/422 means the baseline is simply unavailable (never stored,
    GC'd) - not a rejected one. The summary must not claim a rewrite."""
    responses = [
        httpx.Response(422, request=httpx.Request("GET", "https://compare")),
        httpx.Response(200, text="full diff", request=httpx.Request("GET", "https://pull")),
    ]
    monkeypatch.setattr(cr_dispatch.httpx, "get", lambda url, **kw: responses.pop(0))

    diff, used_compare, baseline_rejected = cr_dispatch.fetch_pr_diff_with_scope(
        "token",
        "owner",
        "repo",
        7,
        base_sha="abc",
        head_sha="def",
    )
    assert diff == "full diff"
    assert used_compare is False
    assert baseline_rejected is False


def test_summary_marks_rejected_living_hunt_baseline():
    """grug#845: when the stored Living Hunt baseline was rejected as a
    non-ancestor, the check-run summary says so - the fallback to the full
    PR diff is visible, not silent."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    title, summary = cr_dispatch._summary_markdown(
        ev,
        living_baseline_rejected="4dbd2011",
    )
    assert "4dbd2011" in summary
    assert "not an ancestor" in summary
    assert "full PR diff" in summary
    # The title stays clean: no range to name, nothing to prefix.
    assert "Living Hunt" not in title


def test_summary_omits_rejected_note_without_rejection():
    """No rejection, no note - ordinary reviews and clean Living Hunt
    deltas render exactly as before."""
    from personas.code_reviewer.persona import CodeReviewEvaluation
    ev = CodeReviewEvaluation(findings=(), conclusion="success")
    _, summary = cr_dispatch._summary_markdown(ev)
    assert "not an ancestor" not in summary
    _, summary = cr_dispatch._summary_markdown(ev, living_range="abc123..def456")
    assert "not an ancestor" not in summary
    assert "Living Hunt: reviewing `abc123..def456`" in summary


def test_compare_is_clean_ancestor_fails_closed_on_transport_error(monkeypatch):
    """An unreadable status is not proof of a clean history - a compare
    that cannot even be checked must never be trusted."""
    def _raise(url, **kw):
        raise httpx.ConnectTimeout("gh down", request=httpx.Request("GET", url))

    monkeypatch.setattr(cr_dispatch.httpx, "get", _raise)
    assert review_publish._compare_is_clean_ancestor(
        "token", "owner", "repo", "abc", "def",
    ) is False


def test_compare_is_clean_ancestor_fails_closed_on_malformed_body(monkeypatch):
    monkeypatch.setattr(
        cr_dispatch.httpx, "get",
        lambda url, **kw: httpx.Response(200, text="not json", request=httpx.Request("GET", url)),
    )
    assert review_publish._compare_is_clean_ancestor(
        "token", "owner", "repo", "abc", "def",
    ) is False


def test_elder_last_sk_is_stable():
    from adapters.pg_install_store import _elder_last_sk

    assert _elder_last_sk("o/r", 7) == "ELDER#LAST#o/r#7"


def test_changed_line_text_empty_body_returns_none():
    """No AttributeError when body is empty/missing (high null-deref path)."""
    header_only = DiffHunk(
        file_path="a.yml",
        new_start=1,
        new_lines=frozenset({1}),
        body="@@ -0,0 +1 @@\n",
    )
    # Valid header-only body: no new-side content at line 1 after header.
    assert _changed_line_text(header_only, 1) is None
    # Synthetic object with body=None must not raise.
    synthetic = MagicMock(spec=["body", "new_start"])
    synthetic.body = None
    synthetic.new_start = 1
    assert _changed_line_text(synthetic, 1) is None


def test_put_elder_last_reviewed_upserts_with_90d_ttl(monkeypatch):
    """put_elder_last_reviewed writes ON CONFLICT upsert and ~90-day TTL."""
    import adapters.pg_install_store as store

    executed: list[tuple] = []

    class _Conn:
        def execute(self, sql, params):
            executed.append((sql, params))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Pool:
        def connection(self):
            return _Conn()

    monkeypatch.setattr(store, "get_pool", lambda: _Pool())
    before = int(datetime.now(timezone.utc).timestamp())
    store.put_elder_last_reviewed(
        install_id=9, repo="o/r", pr_number=7, head_sha="deadbeef",
    )
    after = int(datetime.now(timezone.utc).timestamp())

    assert len(executed) == 1
    sql, params = executed[0]
    assert "ON CONFLICT (pk, sk) DO UPDATE" in sql
    assert params["sk"] == "ELDER#LAST#o/r#7"
    assert params["data"]  # encoded attrs present
    # TTL = now + 90 days (±2s clock slack for the test run).
    expected_lo = before + store._ELDER_LAST_TTL_DAYS * 86400 - 2
    expected_hi = after + store._ELDER_LAST_TTL_DAYS * 86400 + 2
    assert expected_lo <= params["ttl"] <= expected_hi
    assert store._ELDER_LAST_TTL_DAYS == 90


def test_living_hunt_delta_done_log_on_successful_persist(monkeypatch, caplog):
    """Successful delta review with stable head emits elder_living_hunt_delta_done."""
    import logging

    from llm_client import Backend, LlmReviewResponse

    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.CAVE, model_name="coder",
    )
    put_calls: list[dict] = []

    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("fake-token"),
    )
    monkeypatch.setattr(
        review_publish, "with_install_token_retry",
        lambda inst_id, fn: fn("fake-token"),
    )
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **k: llm)
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda *a, **k: {"id": 1},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, **k: {"id": 2},
    )
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff_with_scope",
        lambda *a, **k: ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n", True, False),
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a, **k: ("base5678ijkl", "abcd1234efgh", "t", "b"),
    )

    def _fake_put(**kwargs):
        put_calls.append(kwargs)

    # Prior head makes living_prior_sha set and living_range non-empty.
    with patch(
        "adapters.install_store.get_elder_last_reviewed",
        return_value="priorhead0001",
    ), patch(
        "adapters.install_store.put_elder_last_reviewed",
        side_effect=_fake_put,
    ):
        with caplog.at_level(logging.INFO):
            out = cr_dispatch.dispatch_code_review(
                {
                    "action": "synchronize",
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
                        "title": "t",
                        "body": "b",
                        "user": {"login": "alice"},
                    },
                },
                blocking=False,
            )

    assert out["result"] in {"pass", "fail", "skipped"}
    assert put_calls, "expected put_elder_last_reviewed after stable head"
    assert any(
        getattr(r, "message", "") == "elder_living_hunt_delta_done"
        or "elder_living_hunt_delta_done" in str(r)
        for r in caplog.records
    ) or any(
        "elder_living_hunt_delta_done" in r.getMessage() for r in caplog.records
    )


def test_push_after_first_review_is_a_scoped_delta_review(monkeypatch):
    """grug#1188 AC: a push after the first review gives the model the diff
    from the last reviewed head, and the check names the commit range it
    reviewed. The full PR diff is fetched only for the deterministic
    lane-work checks (#1343), never handed to the model."""
    from github_checks_client import CheckRunResult
    from llm_client import Backend, LlmReviewResponse

    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.CAVE, model_name="coder",
    )
    scoped_calls: list[dict] = []
    titles: list[str] = []

    def _scoped(*_a, **k):
        scoped_calls.append(k)
        return ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n", True, False)

    full_calls: list[dict] = []
    reviewed_paths: list[set[str]] = []

    def _full(*_a, **k):
        full_calls.append(k)
        return "diff --git a/earlier.py b/earlier.py\n--- a/earlier.py\n+++ b/earlier.py\n@@ -1 +1 @@\n-a\n+b\n"

    contexts: list[dict] = []
    steering_refs: list[tuple[str, str]] = []

    def _review(evidence, *_a, **_k):
        reviewed_paths.append({h.path for h in evidence.hunks})
        contexts.append(dict(evidence.pr_context))
        return llm

    def _check(*a, **k):
        result = k.get("result") or next(x for x in a if isinstance(x, CheckRunResult))
        titles.append(result.title)
        return {"id": 1}

    def _docs(_token, _owner, _repo, ref, _hunks):
        steering_refs.append(("docs", ref))

    def _ruff(_install, _owner, _repo, ref):
        steering_refs.append(("ruff", ref))
        return cr_dispatch.parse_repo_ruff_policy(None)

    monkeypatch.setenv("GRUG_ELDER_ANALYZERS", "ruff")
    monkeypatch.setattr(cr_dispatch, "_load_repo_docs", _docs)
    monkeypatch.setattr(cr_dispatch, "_load_repo_ruff_policy", _ruff)
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(review_publish, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(cr_dispatch, "review_diff", _review)
    monkeypatch.setattr(cr_dispatch, "post_check_run", _check)
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **k: {"id": 2})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff_with_scope", _scoped)
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", _full)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a, **k: ("base5678ijkl", "abcd1234efgh", "t", "b"),
    )

    with patch(
        "adapters.install_store.get_elder_last_reviewed",
        return_value="prior0001head",
    ), patch("adapters.install_store.put_elder_last_reviewed", lambda **k: None):
        cr_dispatch.dispatch_code_review(
            {
                "action": "synchronize",
                "installation": {"id": 11},
                "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abcd1234efgh"},
                    "base": {"sha": "base5678ijkl"},
                    "title": "t",
                    "body": "b",
                    "user": {"login": "alice"},
                },
            },
            blocking=False,
        )

    assert len(scoped_calls) == 1
    assert scoped_calls[0]["base_sha"] == "prior0001head"
    assert scoped_calls[0]["head_sha"] == "abcd1234efgh"
    assert titles and "Living Hunt prior000..abcd1234 - Elder clear" in titles[-1]
    # grug#1753: this is an advisory (neutral) check, so its title says why.
    assert "Neutral because" in titles[-1]
    assert reviewed_paths == [{"x.py"}]
    assert [(c["base_sha"], c["head_sha"]) for c in full_calls] == [
        ("base5678ijkl", "abcd1234efgh"),
    ]
    # grug#1574: the diff starts at a PR commit, the steering files do not.
    assert contexts[0]["base_sha"] == "prior0001head"
    assert contexts[0]["pr_base_sha"] == "base5678ijkl"
    assert ("docs", "base5678ijkl") in steering_refs
    assert ("ruff", "base5678ijkl") in steering_refs
    assert {ref for _, ref in steering_refs} == {"base5678ijkl"}


# --- #1343: the lane-work checks judge the whole PR on every pass ------------

_LANE_BODY = (
    "## Why\nRetry the nightly upload.\n\n---\n"
    "Loom ticket example.ops-83-r1, lane codex, model coder.\nRefs #83\n"
)
_LINKED = "#83 criterion 1 [open]: The nightly sync retries a failed upload three times\n"
_SCRIPT = ["#!/bin/sh", "set -eu", "for i in 1 2 3; do upload && break; done"]
_WORKFLOW = ["on: schedule", "jobs:", "  sync:", "    steps:", "      - run: ops/retry-upload.sh"]


def _added(path: str, lines: list[str]) -> str:
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
        + "".join(f"+{ln}\n" for ln in lines)
    )


def _lane_work_on_delta(monkeypatch, *, delta: str, full: str, context_paths=None) -> list[tuple]:
    """Run a delta review (a prior head is stored) of a lane PR and return
    the (diff, findings) of every lane-work call."""
    from llm_client import Backend, LlmReviewResponse

    llm = LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.CAVE, model_name="coder",
    )
    calls: list[tuple] = []
    real = cr_dispatch.lane_work_findings

    def _spy(**kw):
        found = real(**kw)
        calls.append((kw["diff_text"], tuple((f.rule_name, f.severity) for f in found)))
        return found

    monkeypatch.setattr(cr_dispatch, "lane_work_findings", _spy)
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(review_publish, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **k: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **k: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **k: {"id": 2})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    def _fetch(_token, _owner, _repo, paths, _ref, **_kwargs):
        if context_paths is not None:
            context_paths.extend(paths)
        return {}

    monkeypatch.setattr(cr_dispatch, "fetch_file_contents", _fetch)
    monkeypatch.setattr(cr_dispatch, "build_linked_issue_context", lambda *a, **k: _LINKED)
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff_with_scope", lambda *a, **k: (delta, True, False),
    )
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", lambda *a, **k: full)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a, **k: ("base5678ijkl", "abcd1234efgh", "t", _LANE_BODY),
    )
    with patch(
        "adapters.install_store.get_elder_last_reviewed", return_value="prior0001head",
    ), patch("adapters.install_store.put_elder_last_reviewed", lambda **k: None):
        cr_dispatch.dispatch_code_review(
            {
                "action": "synchronize",
                "installation": {"id": 11},
                "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abcd1234efgh"},
                    "base": {"sha": "base5678ijkl"},
                    "title": "t",
                    "body": _LANE_BODY,
                    "user": {"login": "alice"},
                },
            },
            blocking=False,
        )
    return calls


def test_a_delta_review_judges_criteria_on_the_whole_pr(monkeypatch):
    """The earlier commit wired the script into the nightly workflow; the
    delta only adds the script. Judged alone the delta's script is inert
    against the runtime criterion; judged as the PR it meets it."""
    delta = _added("ops/retry-upload.sh", _SCRIPT)
    ledger = "logs/review-ledger.jsonl"
    full = delta + _added(".github/workflows/nightly.yml", _WORKFLOW) + _added(ledger, ["{}"])
    context_paths = []
    calls = _lane_work_on_delta(monkeypatch, delta=delta, full=full, context_paths=context_paths)
    assert [diff for diff, _ in calls] == [full]
    assert calls[0][1] == ()
    assert ".github/workflows/nightly.yml" in context_paths
    assert ledger not in context_paths


def test_a_delta_review_still_reports_a_criterion_no_commit_meets(monkeypatch):
    delta = _added("ops/retry-upload.sh", _SCRIPT)
    full = delta + _added("docs/notes.md", ["Upload notes."])
    calls = _lane_work_on_delta(monkeypatch, delta=delta, full=full)
    assert len(calls) == 1
    assert ("intent-mismatch", "high") in calls[0][1]


# --- #1644: an empty delta reviews the whole PR on the current head ----------

_ONE_HUNK = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n"


def _review_after_push(
    monkeypatch, *, delta: str, full: str, findings=(), full_failures=(),
) -> dict:
    """Run a synchronize review with a stored last Elder head and return what
    the model saw, which diffs were fetched, and every published check."""
    from github_checks_client import CheckRunResult
    from llm_client import Backend, LlmReviewResponse

    llm = LlmReviewResponse(
        kind="reviewed", findings=findings, backend_used=Backend.CAVE, model_name="coder",
    )
    seen: dict = {
        "scoped": [], "full": [], "reviewed": [], "checks": [],
        "review_heads": [], "review_contexts": [],
    }

    def _scoped(*_a, **k):
        seen["scoped"].append(k)
        return (delta, True, False)

    failures = list(full_failures)

    def _full(*_a, **k):
        seen["full"].append((k.get("base_sha"), k.get("head_sha")))
        if failures:
            raise failures.pop(0)
        return full

    def _review(evidence, *_a, **_k):
        # As the real review_diff does: no hunks, no model call.
        if not evidence.hunks:
            return LlmReviewResponse(kind="no_diff")
        seen["reviewed"].append({h.path for h in evidence.hunks})
        seen["review_heads"].append(evidence.pr_context["head_sha"])
        seen["review_contexts"].append(dict(evidence.pr_context))
        return llm

    def _check(*a, **k):
        result = k.get("result") or next(x for x in a if isinstance(x, CheckRunResult))
        seen["checks"].append(result)
        return {"id": 1}

    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(review_publish, "with_install_token_retry", lambda _i, fn: fn("t"))
    monkeypatch.setattr(cr_dispatch, "review_diff", _review)
    monkeypatch.setattr(cr_dispatch, "post_check_run", _check)
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **k: {"id": 2})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff_with_scope", _scoped)
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", _full)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda *a, **k: ("base5678ijkl", "abcd1234efgh", "t", "b"),
    )
    with patch(
        "adapters.install_store.get_elder_last_reviewed", return_value="prior0001head",
    ), patch("adapters.install_store.put_elder_last_reviewed", lambda **k: None):
        seen["out"] = cr_dispatch.dispatch_code_review(
            {
                "action": "synchronize",
                "installation": {"id": 11},
                "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abcd1234efgh"},
                    "base": {"sha": "base5678ijkl"},
                    "title": "t",
                    "body": "b",
                    "user": {"login": "alice"},
                },
            },
            blocking=True,
        )
    return seen


def test_an_empty_commit_since_the_last_elder_head_reviews_the_full_pr(monkeypatch):
    """grug#1644 criteria 1 and 4: the only change since the last completed
    Elder head is an empty commit, so the delta has no hunks. Elder reviews
    the whole PR diff on the current head, as `/grug improve` would, and
    says why in the summary, instead of publishing neutral no_diff."""
    seen = _review_after_push(monkeypatch, delta="", full=_ONE_HUNK)

    assert seen["reviewed"] == [{"x.py"}]
    assert ("base5678ijkl", "abcd1234efgh") in seen["full"]
    assert seen["review_contexts"][0]["incremental_diff"] is False
    final = seen["checks"][-1]
    assert final.conclusion == "success"
    assert "no_diff" not in final.title
    assert not final.title.startswith("Living Hunt")
    assert (
        "no file changed in `prior000..abcd1234` since the last completed "
        "Elder pass, so Elder reviewed the full PR diff on this head"
    ) in final.summary


def test_an_empty_pr_diff_still_concludes_no_diff(monkeypatch):
    """grug#1644 criterion 2: when the whole PR diff is empty too, the
    review still concludes no_diff, as today."""
    seen = _review_after_push(monkeypatch, delta="", full="")

    assert seen["reviewed"] == []
    final = seen["checks"][-1]
    assert final.conclusion == "neutral"
    assert "no_diff" in final.title


def test_a_non_empty_delta_still_reviews_only_the_delta(monkeypatch):
    """grug#1644 criterion 3: a delta with hunks is reviewed alone, as today."""
    full = _ONE_HUNK + _added("earlier.py", ["a = 1"])
    seen = _review_after_push(monkeypatch, delta=_ONE_HUNK, full=full)

    assert seen["reviewed"] == [{"x.py"}]
    final = seen["checks"][-1]
    assert final.title.startswith("Living Hunt prior000..abcd1234")
    assert "reviewed the full PR diff on this head" not in final.summary


def test_fixture_delta_retains_both_incremental_and_correctness_scope(monkeypatch):
    delta = _added("tests/test_planner.py", ["assert plan() == expected"])
    seen = _review_after_push(monkeypatch, delta=delta, full=delta + _ONE_HUNK)

    assert seen["reviewed"] == [{"tests/test_planner.py"}]
    context, = seen["review_contexts"]
    assert context["incremental_diff"] is True
    assert context["review_scope"] == "correctness findings only (documentation/tests change)"


# --- #1730: an excluded metadata delta still needs a current-head review ---

def test_a_metadata_only_delta_reviews_full_source_on_the_current_head(monkeypatch):
    """Excluded ledger hunks must not strand earlier source changes without a verdict."""
    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    seen = _review_after_push(monkeypatch, delta=metadata, full=_ONE_HUNK + metadata)

    assert seen["reviewed"] == [{"x.py"}]
    assert seen["review_heads"] == ["abcd1234efgh"]
    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")]
    final = seen["checks"][-1]
    assert final.conclusion == "success"
    assert "no_diff" not in final.title
    assert not final.title.startswith("Living Hunt")
    assert "delta contained only excluded metadata" in final.summary
    assert "reviewed the full PR diff on this head" in final.summary


@pytest.mark.parametrize(("source", "source_paths"), [
    ("", set()),
    (_ONE_HUNK, {"x.py"}),
], ids=["ledger-only-pr", "mixed-pr"])
def test_a_reviewable_ledger_delta_expands_to_the_full_pr(monkeypatch, source, source_paths):
    path = "logs/review-ledger.jsonl"
    ledger = _added(path, [
        '{"repo":"example/project","pr":1,"reviewer":"reviewer",'
        '"class":"test-fidelity","finding":"Check expected value","verdict":"fixed"}',
    ])
    seen = _review_after_push(monkeypatch, delta=ledger, full=source + ledger)

    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")]
    assert seen["reviewed"] == [source_paths | {path}]
    assert seen["review_heads"] == ["abcd1234efgh"]
    assert seen["checks"][-1].conclusion == "success"


def test_a_blocking_full_review_after_a_metadata_delta_still_fails(monkeypatch):
    """Widening scope must not manufacture success or carry an earlier verdict."""
    from llm_client import Finding as LlmFinding

    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    finding = LlmFinding(
        path="x.py", line=1, severity="high", rule="undefined-name",
        message="The added name is not defined, so executing this line raises NameError.",
    )
    seen = _review_after_push(
        monkeypatch, delta=metadata, full=_ONE_HUNK + metadata, findings=(finding,),
    )

    assert seen["reviewed"] == [{"x.py"}]
    assert seen["review_heads"] == ["abcd1234efgh"]
    assert seen["checks"][-1].conclusion == "failure"


def test_a_metadata_only_full_pr_still_concludes_no_diff(monkeypatch):
    """A bounded fallback does not invent a review for an entirely excluded PR."""
    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    seen = _review_after_push(monkeypatch, delta=metadata, full=metadata)

    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")]
    assert seen["reviewed"] == []
    final = seen["checks"][-1]
    assert final.conclusion == "neutral"
    assert "no_diff" in final.title


def test_metadata_fallback_keeps_the_existing_full_diff_filters(monkeypatch):
    """Full scope still honors ignores, size limits, duplicate copies and metadata exclusion."""
    from personas.code_reviewer.repo_config import RepoConfig

    monkeypatch.setattr(
        cr_dispatch, "_load_pr_repo_config", lambda *a, **k: RepoConfig(ignore=("ignored.py",)),
    )
    monkeypatch.setattr(cr_dispatch, "review_cohort_char_budget", lambda: 1000)
    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    copy_lines = [f"value_{i} = {i}" for i in range(30)]
    full = (
        _ONE_HUNK + metadata
        + _added("ignored.py", ["ignored = True"])
        + _added("oversized.py", ["x = '" + "x" * 2000 + "'"])
        + _added("first_copy.py", copy_lines)
        + _added("second_copy.py", copy_lines)
    )
    seen = _review_after_push(monkeypatch, delta=metadata, full=full)

    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")]
    assert seen["reviewed"] == [{"x.py", "first_copy.py"}]


def _prior_successful_carry_record(monkeypatch):
    """Keep carry policy real while replacing its record and check-list I/O."""
    from personas.code_reviewer import carry_verdict

    monkeypatch.setattr(carry_verdict, "_read_record", lambda request: {
        "head_sha": "prior0001head", "patch_id": carry_verdict.patch_id(_ONE_HUNK),
        "context_id": request.context,
    })
    monkeypatch.setattr(carry_verdict, "get_app_id", lambda: "11")
    monkeypatch.setattr(carry_verdict, "with_install_token_retry", lambda _id, fn: fn("fixture"))
    monkeypatch.setattr(carry_verdict, "list_check_runs_for_ref", lambda *a, **k: [{
        "name": "Grug - Elder", "app": {"id": "11"},
        "status": "completed", "conclusion": "success",
    }])


def test_metadata_fallback_reuses_the_full_diff_read_by_the_carry_probe(monkeypatch):
    """A changed patch cannot carry, but its pinned full diff need not be fetched twice."""
    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    _prior_successful_carry_record(monkeypatch)
    seen = _review_after_push(monkeypatch, delta=metadata, full=_ONE_HUNK + metadata)

    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")]
    assert seen["reviewed"] == [{"x.py"}]
    assert seen["review_heads"] == ["abcd1234efgh"]
    assert seen["checks"][-1].conclusion == "success"


def test_metadata_fallback_retries_a_failed_carry_diff_fetch(monkeypatch):
    """An exception is not cached as a diff or a verdict."""
    metadata = _added("logs/review-ledger.jsonl", ["{}"])
    _prior_successful_carry_record(monkeypatch)
    seen = _review_after_push(
        monkeypatch, delta=metadata, full=_ONE_HUNK + metadata,
        full_failures=(httpx.ConnectError("fixture full-diff fetch unavailable"),),
    )

    assert seen["full"] == [("base5678ijkl", "abcd1234efgh")] * 2
    assert seen["reviewed"] == [{"x.py"}]
    assert seen["review_heads"] == ["abcd1234efgh"]
    assert seen["checks"][-1].conclusion == "success"


def test_the_delta_review_path_makes_no_real_github_request(monkeypatch):
    """Tripwire for the offline fixture: the whole synchronize path these
    tests run must stay off the network. The fixture answers every request
    at httpx.Client.send with an offline 401; this pin guards the layer
    BELOW it — DNS and the socket connect every real request needs — so a
    read that escapes the seam (a new transport, a forgotten path) still
    turns red. Calls are counted as well as refused, so a best-effort path
    that swallows the refusal still fails the final assertion."""
    import socket

    calls: list = []

    def _refuse(*a, **_k):
        calls.append(a)
        raise AssertionError("a living-hunt dispatch test opened a real network connection")

    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket.socket, "connect", _refuse)
    delta = _added("tests/test_planner.py", ["assert plan() == expected"])
    seen = _review_after_push(monkeypatch, delta=delta, full=delta + _ONE_HUNK)
    # Same scoped-review expectation as
    # test_fixture_delta_retains_both_incremental_and_correctness_scope:
    # a tests-only delta reviews exactly its own hunk.
    assert seen["reviewed"] == [{"tests/test_planner.py"}]
    assert calls == [], f"real network connections: {calls}"
