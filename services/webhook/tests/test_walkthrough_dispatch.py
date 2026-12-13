"""Teller dispatch tests (#554): fetch (incl. phase-tagged failure logging),
LLM-summary fallback, upsert-by-marker (PATCH-else-POST, incl. scan-cap-
exhaustion warning), and the honest degrade-comment path (incl. the
summary_degraded gauge). Network mocked."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx

from personas.walkthrough import dispatch as wt_dispatch

def _payload(pull_number: int = 7, head_sha: str = "a" * 40) -> dict:
    return {
        "action": "opened",
        "pull_request": {"number": pull_number, "head": {"sha": head_sha}},
        "repository": {"owner": {"login": "o"}, "name": "r"},
        "installation": {"id": 1},
    }


def _files_response(files: list[dict]) -> httpx.Response:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=files)
    return r


def _diff_response(text: str = "diff --git a/x.py b/x.py\n") -> httpx.Response:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = text
    return r


def _empty_comments_response() -> httpx.Response:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=[])
    return r


def _check_run_response(run_id: int) -> httpx.Response:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 201
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value={"id": run_id})
    return r


def _marker_comment_response(comment_id: int) -> httpx.Response:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=[{
        "id": comment_id, "body": "<!-- grug-teller:walkthrough -->",
        "performed_via_github_app": {"id": 1, "slug": "grug"},
    }])
    return r


def test_dispatch_posts_no_new_comment_when_no_marker_exists(monkeypatch):
    """T1432: with no Teller comment on the PR, the one POST is the Teller
    check run, never a new comment."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    posted = {}

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([
                {"filename": "x.py", "additions": 3, "deletions": 1},
            ])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    def fake_post(url, **kwargs):
        posted["url"] = url
        posted["json"] = kwargs["json"]
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        return r

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=None):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "degraded"}
    assert posted["url"].endswith("/check-runs")
    assert posted["json"]["name"] == "Grug - Teller"
    assert "x.py" in posted["json"]["output"]["summary"]
    mock_rcv.assert_called_once()
    assert mock_rcv.call_args.kwargs["conclusion"] == "success"


def test_dispatch_records_the_walkthrough_in_the_canonical_review_session(monkeypatch):
    """#1207: the published summary and related hunts also land in the PR's
    review session, which the Hunt Board renders."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    recorded = []

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([
                {"filename": "x.py", "additions": 3, "deletions": 1},
            ])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    def fake_post(url, **kwargs):
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        return r

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch.object(
             wt_dispatch.hunt_recorder, "record_walkthrough",
             side_effect=lambda ref, **kw: recorded.append((ref, kw)),
         ), \
         patch("llm_client.summarize_pr", return_value=None):
        wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    [(ref, kw)] = recorded
    assert (ref.install_id, ref.owner, ref.repo, ref.pr_number) == (1, "o", "r", 7)
    assert kw["head_sha"] == "a" * 40 and kw["trigger"] == "opened"
    assert "x.py" in kw["text"] or "file(s) changed" in kw["text"]
    assert kw["model"] == "deterministic-fallback"


def test_dispatch_publishes_no_walkthrough_when_the_pr_closed_before_publish(monkeypatch):
    """A lane pull request got its walkthrough 6.5 minutes after the merge
    (2026-10-18), one more email with nothing left to review. The in-progress
    placeholder (grug#695) is settled as skipped, never left walking."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "x.py", "additions": 3, "deletions": 1}])
        if "/comments" in url:
            return _empty_comments_response()
        if kwargs["headers"]["Accept"] == "application/vnd.github+json":
            r = MagicMock(spec=httpx.Response)
            r.raise_for_status = MagicMock()
            r.json = MagicMock(return_value={"state": "closed", "merged": True})
            return r
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", return_value=_check_run_response(4242)) as mock_post, \
         patch("httpx.patch", return_value=_check_run_response(4242)) as mock_patch, \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=None):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "skipped_closed"}
    [post_call] = mock_post.call_args_list
    assert post_call.kwargs["json"]["status"] == "in_progress"
    [patch_call] = mock_patch.call_args_list
    assert patch_call.args[0].endswith("/check-runs/4242")
    assert patch_call.kwargs["json"]["conclusion"] == "skipped"
    mock_rcv.assert_not_called()


def test_dispatch_still_posts_when_the_state_read_fails(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    posted = {}

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "x.py", "additions": 3, "deletions": 1}])
        if "/comments" in url:
            return _empty_comments_response()
        if kwargs["headers"]["Accept"] == "application/vnd.github+json":
            raise httpx.ConnectError("down")
        return _diff_response()

    def fake_post(url, **kwargs):
        posted["json"] = kwargs["json"]
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        return r

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=None):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "degraded"}
    assert posted["json"]["name"] == "Grug - Teller"


def test_dispatch_leaves_an_existing_teller_comment_untouched(monkeypatch):
    """T1432: a comment an older Teller left is neither edited (no edit storm)
    nor deleted, and no new one is created."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "y.py", "additions": 1, "deletions": 0}])
        if "/comments" in url:
            return _marker_comment_response(999)
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.patch") as mock_patch, \
         patch("httpx.delete") as mock_delete, \
         patch("httpx.post", return_value=MagicMock(raise_for_status=MagicMock())) as mock_post, \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=None):
        wt_dispatch.dispatch_walkthrough_review(_payload(head_sha="b" * 40), blocking=False)

    mock_patch.assert_not_called()
    mock_delete.assert_not_called()
    assert all(c.args[0].endswith("/check-runs") for c in mock_post.call_args_list)


def test_dispatch_uses_llm_summary_and_per_file_blurbs(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    from llm_client import WalkthroughSummary

    posted = {}

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "x.py", "additions": 1, "deletions": 0}])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    def fake_post(url, **kwargs):
        posted["json"] = kwargs["json"]
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        return r

    llm_summary = WalkthroughSummary(
        summary="Adds a null guard to x.py.",
        file_summaries={"x.py": "added guard clause"},
        effort="quick",
    )
    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=llm_summary):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "pass"}
    summary = posted["json"]["output"]["summary"]
    assert "Adds a null guard to x.py." in summary
    assert "added guard clause" in summary
    assert "quick" in summary


def test_dispatch_fetch_failure_returns_failed_without_posting(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    with patch("httpx.get", side_effect=httpx.ConnectError("dns down")), \
         patch("httpx.post") as mock_post, \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_post.assert_not_called()
    mock_rcv.assert_not_called()


def test_dispatch_publish_failure_does_not_record_activity(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=httpx.ConnectError("dns down")), \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=None):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "publish_failed"}
    mock_rcv.assert_not_called()


def test_dispatch_diff_fetch_failure_is_phase_tagged(monkeypatch, caplog):
    """#554 audit stage 2: a diff-fetch failure and a files-fetch failure
    must be distinguishable in logs (not both a bare 'HTTPStatusError')."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        raise httpx.ConnectError("dns down")

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post") as mock_post, \
         caplog.at_level("WARNING", logger="grug.persona.walkthrough"):
        wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    mock_post.assert_not_called()
    assert any(
        getattr(r, "phase", None) == "diff" for r in caplog.records
    ), "expected a phase='diff' fetch-failure log line"


def test_dispatch_files_fetch_failure_is_phase_tagged(monkeypatch, caplog):
    """The diff fetch succeeds, then the files fetch fails - must log
    phase='files', not the same undifferentiated message as a diff outage."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            raise httpx.ConnectError("dns down")
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post") as mock_post, \
         caplog.at_level("WARNING", logger="grug.persona.walkthrough"):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_post.assert_not_called()
    assert any(
        getattr(r, "phase", None) == "files" for r in caplog.records
    ), "expected a phase='files' fetch-failure log line"


def test_dispatch_degraded_summary_notes_it_and_emits_gauge(monkeypatch):
    """#554 audit stage 2: the Activity-feed summary text must disclose a
    degraded LLM call (conclusion stays 'success' - the comment DID post -
    but the summary + a best-effort gauge carry the honest signal)."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "x.py", "additions": 1, "deletions": 0}])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    gauges = []
    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", return_value=MagicMock(raise_for_status=MagicMock())), \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=None), \
         patch("observability.emit_gauge", side_effect=lambda name, val: gauges.append((name, val)), create=True):
        wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    summary = mock_rcv.call_args.kwargs["summary"]
    assert "degraded to fallback" in summary
    assert mock_rcv.call_args.kwargs["conclusion"] == "success"
    assert gauges == [("grug.teller.summary_degraded", 1)]


def test_emit_degraded_metric_failure_is_logged_not_swallowed_silently(caplog):
    """FLINT: a bare except-pass on the gauge emit would hide a real
    import/signature bug in observability.emit_gauge indefinitely."""
    with patch("observability.emit_gauge", side_effect=RuntimeError("boom"), create=True), \
         caplog.at_level("DEBUG", logger="grug.persona.walkthrough"):
        wt_dispatch._emit_degraded_metric(True)

    assert "walkthrough_emit_degraded_metric_failed" in caplog.text


def test_dispatch_truncated_and_degraded_hedges_the_check_run_summary(monkeypatch):
    """FLINT: record_check_verdict's summary must hedge 'at least N'
    the same way the posted summary does - the Checks tab shouldn't show
    a capped count as exact when the comment body already says otherwise."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([
                {"filename": f"f{i}.py", "additions": 1, "deletions": 0}
                for i in range(100)
            ])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", return_value=MagicMock(raise_for_status=MagicMock())), \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=None):
        wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert "at least 500" in mock_rcv.call_args.kwargs["summary"]


def test_dispatch_token_exchange_runtime_error_degrades_not_raises(monkeypatch):
    """#554 audit stage 6: get_install_token can raise a bare RuntimeError
    on a malformed token-exchange response (github_app_auth), which the
    original except (HTTPStatusError, RequestError) tuple did NOT catch -
    Smasher's sibling dispatch already guards this exact case. Must
    degrade to fetch_failed, never escape as a wire-level exception."""
    def raising_retry(inst_id, fn):
        raise RuntimeError("GitHub token exchange returned no token")

    monkeypatch.setattr(wt_dispatch, "with_install_token_retry", raising_retry)
    with patch("httpx.post") as mock_post, \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_post.assert_not_called()
    mock_rcv.assert_not_called()


def test_fetch_pr_files_signals_truncation_at_the_page_cap():
    """#554 audit stage 8: GitHub's own /files cap (3000) is far above our
    _MAX_FILE_PAGES bound (500) - a monorepo migration or generated-file
    dump can legitimately exceed it. The fetch must SIGNAL truncation, not
    silently return a partial list that looks complete."""
    def full_page(url, **kwargs):
        return _files_response([
            {"filename": f"f{i}.py", "additions": 1, "deletions": 0}
            for i in range(100)
        ])

    with patch("httpx.get", side_effect=full_page):
        files, truncated = wt_dispatch._fetch_pr_files("tok", "o", "r", 1)

    assert len(files) == 500  # _MAX_FILE_PAGES x 100
    assert truncated is True


def test_fetch_pr_files_not_truncated_under_the_cap():
    def small_page(url, **kwargs):
        return _files_response([{"filename": "x.py", "additions": 1, "deletions": 0}])

    with patch("httpx.get", side_effect=small_page):
        files, truncated = wt_dispatch._fetch_pr_files("tok", "o", "r", 1)

    assert len(files) == 1
    assert truncated is False


def test_dispatch_truncated_files_logs_warning_and_hedges_the_check_run(monkeypatch, caplog):
    """The truncation signal must reach BOTH the log (operator visibility)
    and the posted comment (author visibility) - never silently present a
    partial count as exact in either surface."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    posted = {}

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([
                {"filename": f"f{i}.py", "additions": 1, "deletions": 0}
                for i in range(100)
            ])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    def fake_post(url, **kwargs):
        posted["json"] = kwargs["json"]
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        return r

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=None), \
         caplog.at_level("WARNING", logger="grug.persona.walkthrough"):
        wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert "walkthrough_file_fetch_capped" in caplog.text
    summary = posted["json"]["output"]["summary"]
    assert "File list is partial" in summary
    assert "first 500" in summary


def test_dispatch_diff_fetch_failure_enqueues_self_recovery(monkeypatch):
    """#554 peer review (codex/poolside/spark, CONFIRMED 3x): _run_job
    claims the head-SHA idempotency key BEFORE calling dispatch. Teller
    never publishes anything on fetch_failed, so without a durable retry
    the SHA would be permanently suppressed - one silent skip forever.
    Must enqueue exactly one rerun via the SAME lane Elder/Guard/Smasher
    use for an unhandled dispatch error."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    with patch("httpx.get", side_effect=httpx.ConnectError("dns down")), \
         patch("rerun.enqueue_rerun") as mock_rerun:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_rerun.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=7, persona="walkthrough",
    )


def test_dispatch_files_fetch_failure_enqueues_self_recovery(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            raise httpx.ConnectError("dns down")
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("rerun.enqueue_rerun") as mock_rerun:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_rerun.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=7, persona="walkthrough",
    )


def test_dispatch_publish_failure_enqueues_self_recovery(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=httpx.ConnectError("dns down")), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=None), \
         patch("rerun.enqueue_rerun") as mock_rerun:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "publish_failed"}
    mock_rerun.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=7, persona="walkthrough",
    )


def test_self_recover_failure_is_swallowed_never_escalates(monkeypatch, caplog):
    """The self-recovery enqueue is itself best-effort - if the rerun
    queue isn't configured (RuntimeError) or the import fails, that must
    log and never turn a degrade path into an unhandled exception."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def raising_rerun(**kwargs):
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")

    with patch("httpx.get", side_effect=httpx.ConnectError("dns down")), \
         patch("rerun.enqueue_rerun", side_effect=raising_rerun), \
         caplog.at_level("WARNING", logger="grug.persona.walkthrough"):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    assert "walkthrough_self_recover_failed" in caplog.text


def _run_capturing(monkeypatch, *, llm_summary):
    """One dispatch with every write captured: -> (comment POSTs, final
    check-run JSON bodies, review-session recordings, dispatch result). The
    Teller placeholder (grug#695) is created in_progress and PATCHed in place,
    so the final check-run body is the PATCH, not a second POST."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    comments: list[dict] = []
    checks: list[dict] = []
    recorded: list[dict] = []

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([{"filename": "x.py", "additions": 3, "deletions": 1}])
        if "/comments" in url:
            return _empty_comments_response()
        return _diff_response()

    def fake_post(url, **kwargs):
        if url.endswith("/check-runs"):
            if kwargs["json"]["status"] == "completed":
                checks.append(kwargs["json"])
            return _check_run_response(4242)
        comments.append(kwargs["json"])
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value={})
        return r

    def fake_patch(url, **kwargs):
        assert url.endswith("/check-runs/4242"), url
        checks.append(kwargs["json"])
        return _check_run_response(4242)

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("httpx.patch", side_effect=fake_patch), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch.object(
             wt_dispatch.hunt_recorder, "record_walkthrough",
             side_effect=lambda ref, **kw: recorded.append(kw),
         ), \
         patch("llm_client.summarize_pr", return_value=llm_summary):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)
    return comments, checks, recorded, out


def _llm_summary():
    from llm_client import WalkthroughSummary

    return WalkthroughSummary(
        summary="Adds a null guard to x.py.",
        file_summaries={"x.py": "added guard clause"},
        effort="quick",
    )


def test_walkthrough_posts_no_comment_and_the_board_holds_its_text(monkeypatch):
    comments, checks, recorded, out = _run_capturing(
        monkeypatch, llm_summary=_llm_summary(),
    )

    assert out == {"persona": "walkthrough", "result": "pass"}
    assert comments == []
    [kw] = recorded
    assert "Adds a null guard to x.py." in kw["text"]
    assert "grug-teller:walkthrough" not in kw["text"]
    [check] = checks
    assert check["name"] == "Grug - Teller"
    assert check["conclusion"] == "success"


def test_teller_check_run_summary_carries_effort_and_files_without_an_edgeless_diagram(
    monkeypatch,
):
    _, checks, recorded, _ = _run_capturing(monkeypatch, llm_summary=_llm_summary())

    summary = checks[0]["output"]["summary"]
    assert "Review effort" in summary
    assert "- `x.py` (+3/-1) - added guard clause" in summary
    assert "mermaid" not in summary
    assert "Shape of the change" not in summary
    assert "Review effort" in recorded[0]["text"]


def test_deterministic_fallback_renders_no_quiet_sentence_on_board_or_check(monkeypatch):
    comments, checks, recorded, out = _run_capturing(monkeypatch, llm_summary=None)

    assert out == {"persona": "walkthrough", "result": "degraded"}
    assert comments == []
    for text in (checks[0]["output"]["summary"], recorded[0]["text"]):
        assert "teller-voice was quiet" not in text
        assert "x.py" in text  # the file table alone survives


def test_related_hunts_go_to_the_check_run_and_not_twice_on_the_board(monkeypatch):
    """#675: the check run lists related hunts in the walkthrough; the board
    renders its own Related context list, so its walkthrough text leaves
    them out."""
    from personas.walkthrough.related import RelatedPR

    related = [RelatedPR(number=101, title="Fix the thing", reason="touched x.py")]
    monkeypatch.setattr(
        "personas.walkthrough.related.find_related_prs",
        lambda *a, **kw: related,
    )
    _, checks, recorded, _ = _run_capturing(monkeypatch, llm_summary=_llm_summary())

    assert "Possibly related hunts" in checks[0]["output"]["summary"]
    assert "#101 Fix the thing" in checks[0]["output"]["summary"]
    assert "Possibly related hunts" not in recorded[0]["text"]
    assert recorded[0]["related"] == ("#101 Fix the thing (touched x.py)",)


# grug#695 criterion 1: Teller shows an in-progress placeholder within seconds,
# then the same check run is updated in place to the final walkthrough.


def _single_file_get(url, **kwargs):
    if url.endswith("/files"):
        return _files_response([{"filename": "x.py", "additions": 3, "deletions": 1}])
    if "/comments" in url:
        return _empty_comments_response()
    return _diff_response()


def test_teller_placeholder_posts_before_the_summary_call_and_is_patched_in_place(monkeypatch):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    events: list[tuple] = []

    def fake_post(url, **kwargs):
        events.append(("post", url, kwargs["json"]))
        return _check_run_response(4242)

    def fake_patch(url, **kwargs):
        events.append(("patch", url, kwargs["json"]))
        return _check_run_response(4242)

    def fake_summarize(*a, **kw):
        events.append(("summarize",))
        return _llm_summary()

    with patch("httpx.get", side_effect=_single_file_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("httpx.patch", side_effect=fake_patch), \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", side_effect=fake_summarize):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "pass"}
    assert [e[0] for e in events] == ["post", "summarize", "patch"]
    _, post_url, placeholder = events[0]
    assert post_url.endswith("/check-runs")
    assert placeholder["name"] == "Grug - Teller"
    assert placeholder["status"] == "in_progress"
    assert "conclusion" not in placeholder
    assert placeholder["external_id"] == "grug-teller:o/r#7:" + "a" * 40
    _, patch_url, final = events[2]
    assert patch_url.endswith("/repos/o/r/check-runs/4242")
    assert final["status"] == "completed" and final["conclusion"] == "success"
    assert "Adds a null guard to x.py." in final["output"]["summary"]


def test_teller_placeholder_failure_still_publishes_by_creating_the_run(monkeypatch, caplog):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    posts: list[dict] = []

    def fake_post(url, **kwargs):
        posts.append(kwargs["json"])
        if kwargs["json"]["status"] == "in_progress":
            raise httpx.ConnectError("blip")
        return _check_run_response(5151)

    with patch("httpx.get", side_effect=_single_file_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("httpx.patch") as mock_patch, \
         patch("personas.walkthrough.dispatch.record_check_verdict"), \
         patch("llm_client.summarize_pr", return_value=_llm_summary()), \
         caplog.at_level("WARNING", logger="grug.persona.walkthrough"):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "pass"}
    assert [p["status"] for p in posts] == ["in_progress", "completed"]
    assert posts[1]["conclusion"] == "success"
    mock_patch.assert_not_called()
    assert "walkthrough_placeholder_failed" in caplog.text


def test_teller_publish_failure_settles_the_placeholder_instead_of_leaving_it_walking(
    monkeypatch,
):
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    patches: list[dict] = []

    def fake_patch(url, **kwargs):
        patches.append(kwargs["json"])
        if kwargs["json"]["conclusion"] == "success":
            raise httpx.ConnectError("dns down")
        return _check_run_response(4242)

    with patch("httpx.get", side_effect=_single_file_get), \
         patch("httpx.post", return_value=_check_run_response(4242)) as mock_post, \
         patch("httpx.patch", side_effect=fake_patch), \
         patch("rerun.enqueue_rerun") as mock_rerun, \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("llm_client.summarize_pr", return_value=_llm_summary()):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "publish_failed"}
    assert mock_post.call_count == 1  # the placeholder only; no second run
    assert [p["conclusion"] for p in patches] == ["success", "neutral"]
    assert "retry is queued" in patches[1]["output"]["summary"]
    mock_rerun.assert_called_once()
    mock_rcv.assert_not_called()


_TOO_LARGE_406_BODY = (
    '{"message":"Sorry, the diff exceeded the maximum number of lines (20000)",'
    '"errors":[{"resource":"PullRequest","field":"diff","code":"too_large"}],'
    '"status":"406"}'
)


def _status_error(status: int, body: str = "") -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://api.github.com/repos/o/r/pulls/7")
    resp = httpx.Response(status, text=body, request=req)
    return httpx.HTTPStatusError(str(status), request=req, response=resp)


def test_dispatch_degrades_to_file_list_on_diff_406_too_large(monkeypatch, caplog):
    """When GitHub returns HTTP 406 too_large for the PR diff, Teller skips
    summarize_pr and _self_recover, fetches /files, publishes the Grug - Teller
    check run, and returns degraded."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )
    posted: list[dict] = []

    def fake_get(url, **kwargs):
        if url.endswith("/files"):
            return _files_response([
                {"filename": "big.py", "additions": 25000, "deletions": 10},
            ])
        if "/comments" in url:
            return _empty_comments_response()
        if kwargs.get("headers", {}).get("Accept") == "application/vnd.github.diff":
            raise _status_error(406, _TOO_LARGE_406_BODY)
        return _diff_response()

    def fake_post(url, **kwargs):
        posted.append({"url": url, "json": kwargs["json"]})
        r = MagicMock(spec=httpx.Response)
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value={"id": 99})
        return r

    with patch("httpx.get", side_effect=fake_get), \
         patch("httpx.post", side_effect=fake_post), \
         patch("httpx.patch", return_value=_check_run_response(99)) as mock_patch, \
         patch("personas.walkthrough.dispatch.record_check_verdict") as mock_rcv, \
         patch("personas.walkthrough.dispatch._self_recover") as mock_recover, \
         patch("llm_client.summarize_pr") as mock_summarize, \
         caplog.at_level("INFO", logger="grug.persona.walkthrough"):
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "degraded"}
    mock_summarize.assert_not_called()
    mock_recover.assert_not_called()
    mock_rcv.assert_called_once()
    assert "walkthrough_diff_too_large_degrading" in caplog.text
    assert posted[0]["json"]["name"] == "Grug - Teller"
    assert "big.py" in mock_patch.call_args.kwargs["json"]["output"]["summary"]


def test_dispatch_still_retries_on_non_too_large_406(monkeypatch):
    """A 406 without GitHub's errors[].code == 'too_large' (e.g. proxy or
    media-type error) keeps the existing fetch_failed + _self_recover path."""
    monkeypatch.setattr(
        wt_dispatch, "with_install_token_retry",
        lambda inst_id, fn: fn("tok"),
    )

    def fake_get(url, **kwargs):
        if kwargs.get("headers", {}).get("Accept") == "application/vnd.github.diff":
            raise _status_error(406, '{"message":"Unsupported media type","errors":[]}')
        return _files_response([])

    with patch("httpx.get", side_effect=fake_get), \
         patch("personas.walkthrough.dispatch._self_recover") as mock_recover:
        out = wt_dispatch.dispatch_walkthrough_review(_payload(), blocking=False)

    assert out == {"persona": "walkthrough", "result": "fetch_failed"}
    mock_recover.assert_called_once()

