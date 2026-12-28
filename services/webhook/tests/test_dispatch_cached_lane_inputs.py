"""Regression tests for pass-scoped diff and metadata caching in Elder lane checks.

Covers:
- Unchanged PR body/labels on a Living Hunt delta with 1 linked issue + 1 parent epic:
  post-inference lane checks make 0 calls to fetch_pr_diff, build_issue_details_fetcher
  and build_merged_siblings_fetcher, and read the engine:private chain once more.
- Mid-inference PR body edit linking a new issue triggers fresh _attach_linked_issue_context
  and _note_engine_private checks.
- Pre-inference linked-issue attachment failure retries post-inference and stays fail-closed
  if the retry fails (#2156).
- Monotonic engine_private=True short-circuit makes 0 calls to build_facts_fetcher.
- Mid-inference engine:private label addition, on the PR or on a linked ticket's epic,
  flips engine_private from False to True.
- _full_pr_lane_work_inputs preserves run.base_sha separation from living.prior_sha,
  preserves fallback to fetch_pr_diff when full_pr_diff is omitted, and reuses
  cached_file_changes when provided.
- Before/after API call & file_changes parse benchmark on a mocked Living Hunt re-review
  with 1 linked issue and 1 parent epic (expects 6-11 fewer GitHub API calls and 1 fewer
  file_changes parse).
"""
from __future__ import annotations

import functools
from typing import Any

from llm_client import LlmReviewResponse
from personas.code_reviewer import carry_forward, carry_verdict, dispatch as cr_dispatch
from personas.code_reviewer.diff_parser import file_changes, parse_diff
from personas.code_reviewer.persona import CodeReviewEvaluation
from personas.code_reviewer.repo_config import RepoConfig
from personas.tpm.dor_checks import IssueFacts

_BASE_SHA = "1111111111111111111111111111111111111111"
_PRIOR_SHA = "2222222222222222222222222222222222222222"
_HEAD_SHA = "3333333333333333333333333333333333333333"


def _issue_facts(
    number: int, *, parent_number: int | None = None, labels: tuple[str, ...] = (),
) -> IssueFacts:
    return IssueFacts(
        number=number,
        title=f"Issue {number}",
        body="",
        labels=labels,
        sub_issue_count=0,
        parent_number=parent_number,
        parent_repo="quadseven/grug" if parent_number else "",
    )

_DELTA_DIFF = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-def run(): return 1\n"
    "+def run(): return 2\n"
)

_FULL_DIFF = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-def run(): return 0\n"
    "+def run(): return 2\n"
    "diff --git a/src/other.py b/src/other.py\n"
    "--- a/src/other.py\n"
    "+++ b/src/other.py\n"
    "@@ -1,1 +1,2 @@\n"
    " def helper():\n"
    "+    return True\n"
)

_ISSUE_BODY = {
    "number": 42,
    "title": "Keep lane re-reviews fast",
    "state": "open",
    "body": "## Acceptance criteria\n- [ ] `run()` returns 2\n",
}

_PR_BODY = "## Why\nReuse cached diff and metadata.\n\nRefs #42\n"


def _living_payload(*, body: str = _PR_BODY, labels: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "action": "synchronize",
        "installation": {"id": 99},
        "repository": {
            "name": "grug",
            "full_name": "quadseven/grug",
            "owner": {"login": "quadseven"},
            "default_branch": "main",
            "private": False,
        },
        "pull_request": {
            "number": 77,
            "title": "Thread cached diff and metadata into lane checks",
            "body": body,
            "state": "open",
            "draft": False,
            "user": {"login": "contributor"},
            "labels": labels or [],
            "head": {"sha": _HEAD_SHA, "ref": "feature"},
            "base": {"sha": _BASE_SHA, "ref": "main"},
        },
    }


def _stub_living_hunt_pass(
    monkeypatch,
    *,
    refreshed_pr_details: tuple[str, str, list[str]] | None,
    phase: list[str],
    counters: dict[str, dict[str, int]],
    base_sha_calls: list[tuple[str, tuple[str, ...]]] | None = None,
) -> None:
    """Stub external I/O for a full `_review_pass` Living Hunt delta run."""
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _inst, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "check_review_job_cancelled", lambda: None)
    monkeypatch.setattr(cr_dispatch, "_stale_queued_review", lambda _run: None)
    monkeypatch.setattr(cr_dispatch, "_later_run_owns_verdict", lambda _run: None)
    monkeypatch.setattr(cr_dispatch, "_dismiss_superseded_reviews", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "_load_pr_repo_config", lambda *a, **kw: RepoConfig())
    monkeypatch.setattr(cr_dispatch, "pr_skip_rule", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "fast_lane_enabled", lambda: True)
    monkeypatch.setattr(cr_dispatch, "configured_engines", lambda: ())
    monkeypatch.setattr(cr_dispatch, "_cohort_resume", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "_load_repo_docs", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "build_runtime_context", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "build_ci_status_context", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *a, **kw: [])
    monkeypatch.setattr(cr_dispatch, "fetch_cross_file_context", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "_load_repo_ruff_policy", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {"id": 2})
    monkeypatch.setattr(cr_dispatch, "_read_prior_comments", lambda _run, comments: comments)
    monkeypatch.setattr(cr_dispatch, "_record_tier1_publication", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "_remember_review_baseline", lambda *a, **kw: None)
    monkeypatch.setattr(cr_dispatch, "_finish_tier1_review", lambda *a, **kw: None)
    monkeypatch.setattr(carry_verdict, "carry_if_unchanged", lambda *a, **kw: None)
    monkeypatch.setattr(carry_forward, "list_threads", lambda *a, **kw: [])
    monkeypatch.setattr(
        cr_dispatch, "_living_review_range",
        lambda _run: cr_dispatch._LivingRange(
            prior_review_head=_PRIOR_SHA,
            prior_sha=_PRIOR_SHA,
            range=f"{_PRIOR_SHA[:8]}..{_HEAD_SHA[:8]}",
        ),
    )

    def fake_fetch_pr_diff(_token, _owner, _repo, _pr, *, base_sha="", head_sha=""):
        counters["fetch_pr_diff"][phase[0]] += 1
        return _FULL_DIFF

    def fake_fetch_review_diff_raw(_run, living, _full_pr_diff):
        return _DELTA_DIFF, living

    def fake_fetch_file_contents(_token, _owner, _repo, paths, _sha):
        return {p: "def run(): return 2\n" for p in paths}

    def fake_fetch_base_contents(_inst, _owner, _repo, _pr, paths, sha):
        if base_sha_calls is not None:
            base_sha_calls.append((sha, tuple(paths)))
        return {p: "def run(): return 0\n" for p in paths}

    def fake_issue_details_fetcher(**_kw):
        counters["build_issue_details_fetcher"][phase[0]] += 1

        def _fetch(number: int) -> dict[str, Any]:
            counters["issue_get"][phase[0]] += 1
            return dict(_ISSUE_BODY, number=number)

        return _fetch

    def fake_siblings_fetcher(**_kw):
        counters["build_merged_siblings_fetcher"][phase[0]] += 1

        def _fetch(number: int) -> list[dict[str, Any]]:
            counters["siblings_graphql"][phase[0]] += 1
            return []

        return _fetch

    def fake_facts_fetcher(**_kw):
        counters["build_facts_fetcher"][phase[0]] += 1

        def _fetch(_owner: str, _repo: str, number: int) -> IssueFacts:
            counters["facts_get"][phase[0]] += 1
            # Linked issue #42 points to parent epic #100; parent epic has no parent.
            if number == 42:
                return _issue_facts(42, parent_number=100)
            return _issue_facts(number, parent_number=None)

        return _fetch

    def fake_review_diff(*_args, **_kwargs):
        # Transition from pre-inference to post-inference right as inference finishes.
        phase[0] = "post"
        return LlmReviewResponse(kind="reviewed", findings=())

    real_file_changes = file_changes

    def counting_file_changes(diff_text: str):
        counters["file_changes"][phase[0]] += 1
        return real_file_changes(diff_text)

    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", fake_fetch_pr_diff)
    monkeypatch.setattr(cr_dispatch, "_fetch_review_diff_raw", fake_fetch_review_diff_raw)
    monkeypatch.setattr(cr_dispatch, "fetch_file_contents", fake_fetch_file_contents)
    monkeypatch.setattr(cr_dispatch, "_fetch_base_contents", fake_fetch_base_contents)
    monkeypatch.setattr(cr_dispatch, "build_issue_details_fetcher", fake_issue_details_fetcher)
    monkeypatch.setattr(cr_dispatch, "build_merged_siblings_fetcher", fake_siblings_fetcher)
    monkeypatch.setattr(cr_dispatch, "build_facts_fetcher", fake_facts_fetcher)
    monkeypatch.setattr(cr_dispatch, "review_diff", fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "file_changes", counting_file_changes)
    monkeypatch.setattr(
        cr_dispatch, "_fetch_pr_title_and_body",
        lambda *_a, **_kw: refreshed_pr_details,
    )


def _new_counters() -> dict[str, dict[str, int]]:
    return {
        name: {"pre": 0, "post": 0}
        for name in (
            "fetch_pr_diff",
            "build_issue_details_fetcher",
            "build_merged_siblings_fetcher",
            "build_facts_fetcher",
            "issue_get",
            "siblings_graphql",
            "facts_get",
            "file_changes",
        )
    }


def test_living_hunt_unchanged_body_and_labels_skips_post_inference_refetches(monkeypatch):
    """Contract: when PR body and labels are unchanged on a Living Hunt delta with
    1 linked issue + 1 parent epic, post-inference lane checks make 0 calls to
    fetch_pr_diff, build_issue_details_fetcher and build_merged_siblings_fetcher,
    and parse full-PR file_changes 0 extra times. Only the engine:private chain
    is read again: one ticket and its epic."""
    phase = ["pre"]
    counters = _new_counters()
    base_sha_calls: list[tuple[str, tuple[str, ...]]] = []
    _stub_living_hunt_pass(
        monkeypatch,
        refreshed_pr_details=("Thread cached diff and metadata into lane checks", _PR_BODY, []),
        phase=phase,
        counters=counters,
        base_sha_calls=base_sha_calls,
    )

    out = cr_dispatch._review_pass(_living_payload(), blocking=True)

    assert out["persona"] == "code_reviewer"
    # Pre-inference populated the full-PR diff cache once in _decide_review_lane.
    assert counters["fetch_pr_diff"] == {"pre": 1, "post": 0}
    # Post-inference lane checks must not read the linked issue again.
    assert counters["build_issue_details_fetcher"]["post"] == 0
    assert counters["build_merged_siblings_fetcher"]["post"] == 0
    assert counters["issue_get"]["post"] == 0
    assert counters["siblings_graphql"]["post"] == 0
    # The engine:private mark can be set on the ticket or its epic meanwhile.
    assert counters["facts_get"]["post"] == 2
    # Post-inference lane checks reuse the cached full-PR file_changes from _decide_review_lane.
    assert counters["file_changes"]["post"] == 0
    # Base-file ref separation: _assemble_review_evidence used living.prior_sha,
    # while _full_pr_lane_work_inputs used run.base_sha.
    shas = [sha for sha, _ in base_sha_calls]
    assert _PRIOR_SHA in shas
    assert _BASE_SHA in shas


def test_mid_inference_pr_body_edit_triggers_fresh_linked_issue_and_engine_private(monkeypatch):
    """Contract: editing the PR body to link a new issue during inference must
    trigger a fresh _attach_linked_issue_context and _note_engine_private check."""
    phase = ["pre"]
    counters = _new_counters()
    edited_body = _PR_BODY + "\nRefs #43\n"
    _stub_living_hunt_pass(
        monkeypatch,
        refreshed_pr_details=("Updated title", edited_body, []),
        phase=phase,
        counters=counters,
    )

    cr_dispatch._review_pass(_living_payload(), blocking=True)

    # Full PR diff is still cached and not refetched.
    assert counters["fetch_pr_diff"] == {"pre": 1, "post": 0}
    # Because the body now links #43 in addition to #42, both metadata checks re-ran.
    assert counters["build_issue_details_fetcher"]["post"] == 1
    assert counters["build_merged_siblings_fetcher"]["post"] == 1
    assert counters["build_facts_fetcher"]["post"] == 1


def test_pre_inference_attach_failure_retries_and_stays_fail_closed_on_retry_failure(monkeypatch):
    """Contract (#2156): if pre-inference _attach_linked_issue_context returned
    False, post-inference must retry it and keep lane_work_measured empty if retry fails."""
    calls: list[str] = []

    def failing_attach(*_a, **_kw):
        calls.append("attach")
        return False

    monkeypatch.setattr(
        cr_dispatch, "_fetch_pr_title_and_body",
        lambda *_a, **_kw: ("Title", _PR_BODY, []),
    )
    monkeypatch.setattr(cr_dispatch, "_attach_linked_issue_context", failing_attach)
    monkeypatch.setattr(cr_dispatch, "_note_engine_private", lambda *_a, **_kw: None)

    pr_context: dict[str, Any] = {
        "repo": "quadseven/grug",
        "pr_number": 77,
        "installation_id": 99,
        "body": _PR_BODY,
        "linked_issue_context": "### Linked issue #42\n- [ ] `run()` returns 2\n",
    }
    snapshot = cr_dispatch._PassMetadataSnapshot(
        body=_PR_BODY, linked_attached=False,
    )
    cr_dispatch._merge_lane_work_for_pass(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        cr_dispatch._LaneWorkInputs(_DELTA_DIFF, parse_diff(_DELTA_DIFF), {}, {}),
        pr_context,
        living_range="",
        base_sha=_BASE_SHA,
        correctness_only=False,
        action="rerun",
        metadata_snapshot=snapshot,
    )

    assert calls == ["attach"]
    assert pr_context["lane_work_measured"] == frozenset()


def test_engine_private_already_true_short_circuits_build_facts_fetcher(monkeypatch):
    """Contract (monotonic engine_private): when pr_context['engine_private'] is
    already True, _merge_lane_work_for_pass makes 0 calls to build_facts_fetcher
    and preserves engine_private=True."""
    facts_calls: list[int] = []

    def forbidden_facts_fetcher(**_kw):
        facts_calls.append(1)
        raise AssertionError("build_facts_fetcher must not be called when engine_private is True")

    monkeypatch.setattr(
        cr_dispatch, "_fetch_pr_title_and_body",
        lambda *_a, **_kw: ("Title", _PR_BODY, []),
    )
    monkeypatch.setattr(cr_dispatch, "_attach_linked_issue_context", lambda *_a, **_kw: True)
    monkeypatch.setattr(cr_dispatch, "build_facts_fetcher", forbidden_facts_fetcher)

    pr_context: dict[str, Any] = {
        "repo": "quadseven/grug",
        "pr_number": 77,
        "installation_id": 99,
        "body": _PR_BODY,
        "engine_private": True,
    }
    cr_dispatch._merge_lane_work_for_pass(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        cr_dispatch._LaneWorkInputs(_DELTA_DIFF, parse_diff(_DELTA_DIFF), {}, {}),
        pr_context,
        living_range="",
        base_sha=_BASE_SHA,
        correctness_only=False,
        action="rerun",
    )

    assert facts_calls == []
    assert pr_context["engine_private"] is True


def test_mid_inference_engine_private_label_addition_flips_flag(monkeypatch):
    """Contract: adding the engine:private label during inference triggers
    _note_engine_private and flips pr_context['engine_private'] to True."""
    monkeypatch.setattr(
        cr_dispatch, "_fetch_pr_title_and_body",
        lambda *_a, **_kw: ("Title", _PR_BODY, ["engine:private"]),
    )
    monkeypatch.setattr(
        cr_dispatch, "build_facts_fetcher",
        lambda **_kw: lambda _o, _r, n: _issue_facts(n),
    )

    pr_context: dict[str, Any] = {
        "repo": "quadseven/grug",
        "pr_number": 77,
        "installation_id": 99,
        "body": _PR_BODY,
        "engine_private": False,
    }
    snapshot = cr_dispatch._PassMetadataSnapshot(
        body=_PR_BODY, linked_attached=True,
    )
    cr_dispatch._merge_lane_work_for_pass(
        CodeReviewEvaluation(findings=(), conclusion="success"),
        cr_dispatch._LaneWorkInputs(_DELTA_DIFF, parse_diff(_DELTA_DIFF), {}, {}),
        pr_context,
        living_range="",
        base_sha=_BASE_SHA,
        correctness_only=False,
        action="rerun",
        metadata_snapshot=snapshot,
    )

    assert pr_context["engine_private"] is True


def test_full_pr_lane_work_inputs_uses_base_sha_and_optional_caches(monkeypatch):
    """Contract: _full_pr_lane_work_inputs always calls _fetch_base_contents with
    run.base_sha (not living.prior_sha), reuses full_pr_diff/cached_file_changes
    when supplied, and falls back to fetch_pr_diff when omitted."""
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _inst, fn: fn("tok"))
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda _tok, _o, _r, paths, _sha: {p: "head" for p in paths},
    )

    seen_base_shas: list[str] = []
    monkeypatch.setattr(
        cr_dispatch, "_fetch_base_contents",
        lambda _inst, _o, _r, _pr, paths, sha: (seen_base_shas.append(sha) or {p: "base" for p in paths}),
    )

    fetch_pr_diff_calls: list[int] = []
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff",
        lambda *_a, **_kw: (fetch_pr_diff_calls.append(1) or _FULL_DIFF),
    )

    file_changes_calls: list[int] = []
    real_fc = file_changes
    monkeypatch.setattr(
        cr_dispatch, "file_changes",
        lambda text: (file_changes_calls.append(1) or real_fc(text)),
    )

    # 1. With cached callable and cached_file_changes: 0 fetch_pr_diff, 0 file_changes.
    precomputed_changes = real_fc(_FULL_DIFF)
    cached_callable = functools.cache(lambda: _FULL_DIFF)
    res_cached = cr_dispatch._full_pr_lane_work_inputs(
        99, "quadseven", "grug", 77,
        base_sha=_BASE_SHA,
        head_sha=_HEAD_SHA,
        known_contents={"src/app.py": "head"},
        full_pr_diff=cached_callable,
        cached_file_changes=precomputed_changes,
    )
    assert res_cached is not None
    assert fetch_pr_diff_calls == []
    assert file_changes_calls == []
    assert seen_base_shas == [_BASE_SHA]

    # 2. Fallback without full_pr_diff / cached_file_changes: calls fetch_pr_diff & file_changes.
    res_fallback = cr_dispatch._full_pr_lane_work_inputs(
        99, "quadseven", "grug", 77,
        base_sha=_BASE_SHA,
        head_sha=_HEAD_SHA,
        known_contents={"src/app.py": "head"},
    )
    assert res_fallback is not None
    assert fetch_pr_diff_calls == [1]
    assert file_changes_calls == [1]
    assert seen_base_shas == [_BASE_SHA, _BASE_SHA]


def test_a_linked_ticket_marked_during_inference_marks_the_review(monkeypatch):
    """The mark can sit on the linked ticket or its epic alone: the pull request's
    text and labels stay the same, so only a second read of the chain sees it."""
    phase = ["pre"]
    contexts: list[dict[str, Any]] = []
    _stub_living_hunt_pass(
        monkeypatch,
        refreshed_pr_details=("Title", _PR_BODY, []),
        phase=phase,
        counters=_new_counters(),
    )

    def facts_marked_later(**_kw):
        return lambda _o, _r, n: _issue_facts(
            n, parent_number=100 if n == 42 else None,
            labels=("engine:private",) if n == 100 and phase[0] == "post" else (),
        )

    real_merge = cr_dispatch._merge_lane_work_for_pass

    def merge_and_keep(evaluation, this_pass, pr_context, **kwargs):
        contexts.append(dict(pr_context))
        out = real_merge(evaluation, this_pass, pr_context, **kwargs)
        contexts.append(dict(pr_context))
        return out

    monkeypatch.setattr(cr_dispatch, "build_facts_fetcher", facts_marked_later)
    monkeypatch.setattr(cr_dispatch, "_merge_lane_work_for_pass", merge_and_keep)

    cr_dispatch._review_pass(_living_payload(), blocking=True)

    before, after = contexts
    assert before["engine_private"] is False
    assert after["engine_private"] is True


def test_benchmark_living_hunt_rereview_drops_6_to_11_api_calls_and_1_file_changes_parse(
    monkeypatch,
):
    """Benchmark (insight 180fb396-5d2b-4848-bc0f-1965f71fd6e2): compare uncached
    post-inference lane checks vs pass-scoped cached lane checks on a Living Hunt
    delta with 1 linked issue and 1 parent epic.

    Uncached post-inference calls on this shape:
      - fetch_pr_diff (2 REST GETs: PR metadata/diff)
      - _attach_linked_issue_context: 1 issue GET + 2 timeline/parent GETs + 1 GraphQL siblings
      - _note_engine_private: 1 issue GET + 1 parent-epic GET
      = 8 GitHub API calls + 1 redundant file_changes() parse.
    The last two stay: the engine:private chain is read again on purpose.
    Cached pass must drop 6-11 GitHub API calls and 1 file_changes() parse.
    """
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _inst, fn: fn("tok"))
    monkeypatch.setattr(
        cr_dispatch, "fetch_file_contents",
        lambda _tok, _o, _r, paths, _sha: {p: "def run(): return 2\n" for p in paths},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_base_contents",
        lambda _inst, _o, _r, _pr, paths, _sha: {p: "def run(): return 0\n" for p in paths},
    )
    monkeypatch.setattr(
        cr_dispatch, "_fetch_pr_title_and_body",
        lambda *_a, **_kw: ("Title", _PR_BODY, []),
    )

    api_calls: list[int] = [0]
    fc_calls: list[int] = [0]
    real_fc = file_changes

    def fake_fetch_pr_diff(*_a, **_kw):
        # review_publish.fetch_pr_diff issues 2 REST GETs (PR metadata + diff).
        api_calls[0] += 2
        return _FULL_DIFF

    def fake_issue_details_fetcher(**_kw):
        def _fetch(number: int) -> dict[str, Any]:
            # issue_fetcher issues 1 issue GET + 2 timeline GETs per linked issue.
            api_calls[0] += 3
            return dict(_ISSUE_BODY, number=number)
        return _fetch

    def fake_siblings_fetcher(**_kw):
        def _fetch(_number: int) -> list[dict[str, Any]]:
            # 1 GraphQL sibling query.
            api_calls[0] += 1
            return []
        return _fetch

    def fake_facts_fetcher(**_kw):
        def _fetch(_owner: str, _repo: str, number: int) -> IssueFacts:
            # 1 GET for ticket + 1 GET for parent epic = 2 GETs.
            api_calls[0] += 1
            if number == 42:
                return _issue_facts(42, parent_number=100)
            return _issue_facts(number, parent_number=None)
        return _fetch

    def counting_fc(diff_text: str):
        fc_calls[0] += 1
        return real_fc(diff_text)

    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", fake_fetch_pr_diff)
    monkeypatch.setattr(cr_dispatch, "build_issue_details_fetcher", fake_issue_details_fetcher)
    monkeypatch.setattr(cr_dispatch, "build_merged_siblings_fetcher", fake_siblings_fetcher)
    monkeypatch.setattr(cr_dispatch, "build_facts_fetcher", fake_facts_fetcher)
    monkeypatch.setattr(cr_dispatch, "file_changes", counting_fc)

    base_ctx: dict[str, Any] = {
        "repo": "quadseven/grug",
        "pr_number": 77,
        "installation_id": 99,
        "head_sha": _HEAD_SHA,
        "title": "Title",
        "body": _PR_BODY,
        "engine_private": False,
    }
    this_pass = cr_dispatch._LaneWorkInputs(
        _DELTA_DIFF, parse_diff(_DELTA_DIFF), {"src/app.py": "def run(): return 2\n"}, {},
    )
    clean_eval = CodeReviewEvaluation(findings=(), conclusion="success")

    # --- BEFORE (uncached standalone call: no full_pr_diff, diff_cache, or snapshot) ---
    uncached_ctx = dict(base_ctx)
    api_calls[0] = 0
    fc_calls[0] = 0
    cr_dispatch._merge_lane_work_for_pass(
        clean_eval, this_pass, uncached_ctx,
        living_range=f"{_PRIOR_SHA[:8]}..{_HEAD_SHA[:8]}",
        base_sha=_BASE_SHA,
        correctness_only=False,
        action="synchronize",
    )
    uncached_api_calls = api_calls[0]
    uncached_fc_calls = fc_calls[0]

    # --- AFTER (pass-scoped cached callable, diff_cache, and metadata_snapshot) ---
    cached_full_diff = functools.cache(lambda: fake_fetch_pr_diff())
    diff_cache = cr_dispatch._ParsedDiffCache()
    # Pre-inference _decide_review_lane populates full_pr_diff and diff_cache.file_changes.
    full_text = cached_full_diff()
    diff_cache.file_changes(full_text)
    snapshot = cr_dispatch._PassMetadataSnapshot(
        body=_PR_BODY, linked_attached=True,
    )

    cached_ctx = dict(base_ctx)
    cached_ctx["linked_issue_context"] = "### Linked issue #42\n- [ ] `run()` returns 2\n"
    api_calls[0] = 0
    fc_calls[0] = 0
    cr_dispatch._merge_lane_work_for_pass(
        clean_eval, this_pass, cached_ctx,
        living_range=f"{_PRIOR_SHA[:8]}..{_HEAD_SHA[:8]}",
        base_sha=_BASE_SHA,
        correctness_only=False,
        action="synchronize",
        full_pr_diff=cached_full_diff,
        diff_cache=diff_cache,
        metadata_snapshot=snapshot,
    )
    cached_api_calls = api_calls[0]
    cached_fc_calls = fc_calls[0]

    api_call_drop = uncached_api_calls - cached_api_calls
    fc_parse_drop = uncached_fc_calls - cached_fc_calls

    assert cached_api_calls == 2
    assert 6 <= api_call_drop <= 11, f"expected 6..11 API call drop, got {api_call_drop}"
    assert fc_parse_drop == 1, f"expected 1 fewer file_changes parse, got {fc_parse_drop}"
