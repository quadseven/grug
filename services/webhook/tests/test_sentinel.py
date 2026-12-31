"""Sentinel persona tests (grug#721 follow-up, epic #707) - flags PRs
closed while Elder's last review verdict was still blocking. Mirrors the
Warder/Pulse test shape (test_warder_pulse.py): dispatch-gate tests via a
built PullRequestContext, monkeypatched I/O.
"""
from __future__ import annotations

import httpx

from personas.sentinel import webhook_dispatch as sentinel


def _ctx(payload, *, head_sha="headsha"):
    from personas.registry import PullRequestContext

    return PullRequestContext(
        installation_id=1, owner="o", repo_name="r", head_sha=head_sha,
        pr_number=5, pr_body="", payload=payload, delivery_id="d", blocking=False,
    )


def _verdict(*, blocking, findings_count=2, summary="secret-in-log-or-trace"):
    return {
        "persona": "elder", "repo": "o/r", "pr_number": 5, "head_sha": "headsha",
        "conclusion": "failure" if blocking else "success", "summary": summary,
        "findings_count": findings_count, "blocking": blocking,
        "verdict": "block" if blocking else "pass", "created_at": "2026-07-21T00:00:00Z",
    }


def _no_candidates(monkeypatch):
    """No high/critical CommentRecords for this PR - the abandoned-finding
    check has nothing to look at, matching v1 behavior exactly."""
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [])


def test_skips_when_elder_never_reviewed(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: None)
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: (_ for _ in ()).throw(AssertionError("no GitHub call expected")),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": False}}))
    assert out == {"persona": "sentinel", "result": "skipped"}


def test_skips_when_last_verdict_not_blocking_and_no_high_severity_records(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: (_ for _ in ()).throw(AssertionError("no GitHub call expected")),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))
    assert out == {"persona": "sentinel", "result": "skipped"}


def test_skips_merge_over_advisory_findings_in_a_blocking_mode_repo(monkeypatch):
    """Live 2026-09-22: repo in blocking MODE (stored
    `blocking=True`), but the check concluded `success` because the only
    finding was a medium advisory. Nothing gated the merge, so there is no
    "blocking check still failing" to report."""
    verdict = {**_verdict(blocking=True, findings_count=1), "conclusion": "success", "verdict": "warn"}
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: verdict)
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: (_ for _ in ()).throw(AssertionError("no GitHub call expected")),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))
    assert out == {"persona": "sentinel", "result": "skipped"}


def test_flags_unmerged_close_with_blocking_verdict(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    posted = []
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: posted.append(kw["json"]["body"]) or httpx.Response(
            201, request=httpx.Request("POST", url), json={},
        ),
    )
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    verdicts = []
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: verdicts.append(kw))

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": False}}))

    assert out == {"persona": "sentinel", "result": "flagged"}
    assert len(posted) == 1
    assert sentinel.MARKER in posted[0]
    assert "closed without merging" in posted[0]
    assert "secret-in-log-or-trace" in posted[0]
    assert verdicts[0]["persona_key"] == "sentinel"
    assert verdicts[0]["blocking"] is False  # advisory only, never gates
    assert verdicts[0]["findings_count"] == 2


def test_flags_merge_with_blocking_verdict_as_shipped(monkeypatch):
    """A merge despite a failing non-required check is the WORSE outcome
    (the finding shipped) - the comment must say so, distinct wording
    from the unmerged-close case."""
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    posted = []
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: posted.append(kw["json"]["body"]) or httpx.Response(
            201, request=httpx.Request("POST", url), json={},
        ),
    )
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: None)

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "flagged"}
    assert "SHIPPED" in posted[0]


def test_already_flagged_posts_nothing_twice(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: 999)
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: (_ for _ in ()).throw(AssertionError("no POST expected")),
    )
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    verdicts = []
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: verdicts.append(kw))

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": False}}))

    assert out == {"persona": "sentinel", "result": "already_flagged"}
    assert verdicts == []  # no duplicate Activity-feed row either


def test_publish_failure_degrades_without_raising(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: (_ for _ in ()).throw(httpx.ConnectTimeout("gh down", request=None)),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": False}}))
    assert out == {"persona": "sentinel", "result": "publish_failed"}


# --- grug#743 extension: abandoned high/critical findings from an EARLIER --
# --- Living Hunt pass, even when the LAST verdict is clean ------------------


def _record(comment_id=1, severity="high"):
    return {
        "comment_id": comment_id, "repo": "o/r", "pr_number": 5,
        "review_span_context": None, "finding_tags": {"severity": severity},
    }


def test_flags_abandoned_finding_even_when_last_verdict_clean(monkeypatch):
    """The exact grug#679 pattern: last verdict is clean (a later push's
    delta didn't touch the flagged lines again), but an EARLIER
    high-severity finding never got a human reply."""
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False))
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [_record()])
    monkeypatch.setattr(sentinel, "_replied_to_comment_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "_resolved_thread_root_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    posted = []
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: posted.append(kw["json"]["body"]) or httpx.Response(
            201, request=httpx.Request("POST", url), json={},
        ),
    )
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    verdicts = []
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: verdicts.append(kw))

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "flagged"}
    assert "Living Hunt" in posted[0]
    assert "never got a reply" in posted[0]
    assert verdicts[0]["findings_count"] == 1


def test_skips_when_high_severity_finding_has_a_human_reply(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False))
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [_record()])
    monkeypatch.setattr(sentinel, "_replied_to_comment_ids", lambda token, o, r, pr: {1})
    monkeypatch.setattr(sentinel, "_resolved_thread_root_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: (_ for _ in ()).throw(AssertionError("no POST expected")),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))
    assert out == {"persona": "sentinel", "result": "skipped"}


def test_reply_scan_failure_falls_back_to_last_verdict_only(monkeypatch):
    """A GitHub hiccup on the reply-scan must not sink a genuine
    last-verdict-blocking flag - best-effort, degrades gracefully."""
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [_record()])

    calls = {"n": 0}

    def _retry(iid, fn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectTimeout("gh down", request=None)
        return fn("tok")

    monkeypatch.setattr(sentinel, "with_install_token_retry", _retry)
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    posted = []
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: posted.append(kw["json"]["body"]) or httpx.Response(
            201, request=httpx.Request("POST", url), json={},
        ),
    )
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: None)

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": False}}))
    assert out == {"persona": "sentinel", "result": "flagged"}
    assert "closed without merging" in posted[0]  # last-verdict wording, not abandoned_only


def test_anchors_on_pr_head_sha_not_merge_commit(monkeypatch):
    """Unlike Warder (which anchors on merge_commit_sha for its own
    release-changelog purpose), Sentinel must look up Elder's verdict by
    the PR HEAD sha - that's what Elder actually reviewed."""
    seen = {}

    def fake_get_check_verdict(iid, sha, persona):
        seen["sha"] = sha
        seen["persona"] = persona
        return None

    monkeypatch.setattr(sentinel, "get_check_verdict", fake_get_check_verdict)
    _no_candidates(monkeypatch)
    sentinel.dispatch_pull_request(_ctx(
        {"pull_request": {"merged": True, "merge_commit_sha": "mergesha"}},
        head_sha="reviewedsha",
    ))
    assert seen == {"sha": "reviewedsha", "persona": "elder"}


# ── Registry: sentinel action seam ─────────────────────────────────────


def test_sentinel_registered_on_closed_action_enabled_by_default():
    """Safety net, not an opt-in tracer (unlike Warder/Pulse/Smasher) -
    enabled_default=True + missing_repo_policy='enabled', same stance as
    Elder, and non-blocking since the PR is already closed by the time
    this fires."""
    from personas import registry

    spec = registry.by_key("sentinel")
    assert spec.actions == ("closed",)
    assert spec.enabled_default is True
    assert spec.missing_repo_policy == "enabled"
    assert spec.blocking_flag is None
    # Renamed 2026-07-30: Warder/Pulse/Sentinel were three near-synonyms for
    # "watcher" and read sci-fi rather than tribe. The persona KEY is unchanged
    # (ADR-0002: key is historical, canonical is the display identity), so no
    # flag, module, or store row moved.
    assert spec.check_run_name == "Grug - Haunt"
    assert spec.canonical == "haunt"
    assert spec.key == "sentinel"


# --- evidence gate: never warn about zero findings ---------------------------

def test_blocking_verdict_with_zero_findings_does_not_warn(monkeypatch):
    """`blocking` is the stored flag, independent of the count - it is also
    True when Elder's judge HELD BACK weak findings, and when a degraded
    review fails closed. Nothing was published, so nothing can have shipped.

    Observed live on a private app repo: "merged ... (0 finding(s), severity
    high/critical). This means the finding(s) below may have SHIPPED", whose
    own quoted evidence read "Elder clear - weak markings held back"."""
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "get_check_verdict",
        lambda iid, sha, persona: _verdict(
            blocking=True, findings_count=0,
            summary="Elder clear - weak markings held back"),
    )
    posted = []
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda t, o, r, pr: None)
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: posted.append("wrote") or None,
    )
    out = sentinel.dispatch_pull_request(_ctx({"action": "closed",
                                               "pull_request": {"merged": True}}))
    assert out["result"] == "skipped"
    assert posted == []          # no comment, therefore no email


def test_skips_merged_pr_when_elder_fixed_reply_is_latest(monkeypatch):
    """Elder's own Fixed in reply is evidence the finding was handled."""
    rec = _record()
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False))
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [rec])
    monkeypatch.setattr(sentinel, "_replied_to_comment_ids", lambda token, o, r, pr: {1})
    monkeypatch.setattr(sentinel, "_resolved_thread_root_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: (_ for _ in ()).throw(AssertionError("no Haunt notice expected")),
    )

    out = sentinel.dispatch_pull_request(_ctx({"action": "closed", "pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "skipped"}


def test_unresolved_or_unreplied_high_finding_still_warns(monkeypatch):
    """No reply remains the conservative behavior for unresolved findings."""
    rec = _record()
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False))
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [rec])
    monkeypatch.setattr(sentinel, "_replied_to_comment_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "_resolved_thread_root_ids", lambda token, o, r, pr: set())
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: None)
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: httpx.Response(201, request=httpx.Request("POST", url), json={}),
    )

    out = sentinel.dispatch_pull_request(_ctx({"action": "closed", "pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "flagged"}


def test_reply_scan_counts_latest_own_app_fixed_in_but_not_other_bot(monkeypatch):
    monkeypatch.setattr(sentinel, "get_app_id", lambda: "42")
    comments = [
        {"id": 1, "in_reply_to_id": None, "user": {"type": "Bot"}},
        {"id": 2, "in_reply_to_id": 1, "user": {"type": "Bot"},
         "body": "Fixed in abc123", "performed_via_github_app": {"id": 42}},
        {"id": 3, "in_reply_to_id": None, "user": {"type": "Bot"}},
        {"id": 4, "in_reply_to_id": 3, "user": {"type": "Bot"},
         "body": "Fixed in abc123", "performed_via_github_app": {"id": 99}},
        {"id": 5, "in_reply_to_id": 4, "user": {"type": "Bot"},
         "body": "Follow-up", "performed_via_github_app": {"id": 42}},
    ]

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return comments

    monkeypatch.setattr(sentinel.httpx, "get", lambda *args, **kwargs: _Response())

    assert sentinel._replied_to_comment_ids("tok", "owner", "repo", 5) == {1}


def test_reply_scan_counts_elder_fixed_in_from_real_rest_payload(monkeypatch):
    """grug#1162: the REST pulls/N/comments payload carries NO
    performed_via_github_app key, so keying "Elder's own reply" on the app
    id never matched and every Elder-answered finding still drew a Haunt
    notice (a lane PR in the factory repo: 3 high threads, each with Elder's Fixed in as the
    newest reply). Shapes below are trimmed from that PR's real REST
    payload: the author is identified only by user.login + user.type."""
    monkeypatch.setattr(sentinel, "get_app_id", lambda: "42")
    elder = {"login": "grug-tribe[bot]", "type": "Bot"}
    other_bot = {"login": "some-other-app[bot]", "type": "Bot"}
    impostor = {"login": "grug-tribe", "type": "Bot"}  # not the [bot] login
    finding = "high | _general_ | `lint-security`"
    fixed = "Fixed in 1359413: the flagged code changed and this finding no longer applies."
    comments = [
        # Elder answered its own finding: handled.
        {"id": 4263832298, "in_reply_to_id": None, "user": elder, "body": finding},
        {"id": 4264259749, "in_reply_to_id": 4263832298, "user": elder, "body": fixed},
        # Another app's Fixed in is not Elder's: unhandled.
        {"id": 4263832304, "in_reply_to_id": None, "user": elder, "body": finding},
        {"id": 4264260126, "in_reply_to_id": 4263832304, "user": other_bot, "body": fixed},
        # Elder's Fixed in followed by a newer Elder comment: unhandled.
        {"id": 4263832318, "in_reply_to_id": None, "user": elder, "body": finding},
        {"id": 4264260605, "in_reply_to_id": 4263832318, "user": elder, "body": fixed},
        {"id": 4264260700, "in_reply_to_id": 4264260605, "user": elder, "body": "Still open."},
        # A bot whose login only resembles Elder's: unhandled.
        {"id": 4263832400, "in_reply_to_id": None, "user": elder, "body": finding},
        {"id": 4264260800, "in_reply_to_id": 4263832400, "user": impostor, "body": fixed},
    ]
    assert not any("performed_via_github_app" in c for c in comments)

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return comments

    monkeypatch.setattr(sentinel.httpx, "get", lambda *args, **kwargs: _Response())

    assert sentinel._replied_to_comment_ids("tok", "owner", "repo", 207) == {4263832298}


def test_blocking_verdict_with_real_findings_still_warns(monkeypatch):
    """The grug#721 case this persona exists for - a critical finding that
    genuinely shipped - must keep firing. The gate removes noise, not the
    safety net."""
    _no_candidates(monkeypatch)
    monkeypatch.setattr(
        sentinel, "get_check_verdict",
        lambda iid, sha, persona: _verdict(blocking=True, findings_count=2),
    )
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda t, o, r, pr: None)
    captured = {}
    def _run(iid, fn):
        captured["ran"] = True
        return None
    monkeypatch.setattr(sentinel, "with_install_token_retry", _run)
    out = sentinel.dispatch_pull_request(_ctx({"action": "closed",
                                               "pull_request": {"merged": True}}))
    assert out["result"] != "skipped"
    assert captured.get("ran") is True


def test_abandoned_findings_warn_even_when_verdict_is_clean(monkeypatch):
    """The grug#679 Living-Hunt blind spot: a high finding from an EARLIER
    pass that nobody replied to, while the last verdict came back clean.
    Evidence exists (the abandoned records), so it must still fire."""
    rec = {"comment_id": 1, "severity": "high", "rule_name": "ssrf"}
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [rec])
    monkeypatch.setattr(
        sentinel, "get_check_verdict",
        lambda iid, sha, persona: _verdict(blocking=False),
    )
    monkeypatch.setattr(sentinel, "_abandoned_findings", lambda t, o, r, pr, c: [rec])
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda t, o, r, pr: None)
    calls = []
    monkeypatch.setattr(
        sentinel, "with_install_token_retry",
        lambda iid, fn: calls.append(1) or (fn("tok") if len(calls) == 1 else None),
    )
    out = sentinel.dispatch_pull_request(_ctx({"action": "closed",
                                               "pull_request": {"merged": True}}))
    assert out["result"] != "skipped"


# --- #775: never claim a severity this path does not know --------------------

def test_verdict_path_does_not_assert_high_critical():
    """`findings_count` here is the VERDICT's total - any severity. Claiming
    high/critical made one comment say both "0 blocking, 1 total" (quoted
    from Elder in the same comment) and "still blocking, severity
    high/critical" about the same review. A private case, where the finding was
    `low | dead-code`."""
    body = sentinel._build_comment(
        merged=True, findings_count=1,
        elder_summary="Elder markings - 0 blocking, 1 total",
        abandoned_only=False,
    )
    assert "severity high/critical" not in body
    assert "1 finding(s)" in body
    assert "see Elder's summary for severity" in body
    # the real signal must stay loud
    assert "may have SHIPPED" in body


def test_abandoned_path_may_still_say_high_critical():
    """That path counts `_high_severity_records` specifically, so the claim
    is true there - the fix is about the path that does not know."""
    body = sentinel._build_comment(
        merged=True, findings_count=2, elder_summary="clean",
        abandoned_only=True,
    )
    assert "high/critical" in body


def test_comment_never_contradicts_the_summary_it_quotes():
    """The property behind #775: whatever the notice asserts must be
    consistent with the Elder summary embedded in the same comment."""
    summary = "Elder markings - 0 blocking, 1 total"
    body = sentinel._build_comment(
        merged=True, findings_count=1, elder_summary=summary, abandoned_only=False,
    )
    assert summary in body
    assert not ("0 blocking" in body and "severity high/critical" in body)


def test_reply_scan_counts_configured_agent_bot_as_handled(monkeypatch):
    """A reply from a configured agent bot counts as handled finding."""
    monkeypatch.setattr(sentinel, "get_app_id", lambda: "42")
    # Simulate GRUG_AGENT_REPLY_BOTS environment variable
    configured_bots = ["loom-lanes[bot]", "loom-station[bot]"]
    monkeypatch.setattr(sentinel, "_AGENT_REPLY_BOTS", configured_bots)

    comments = [
        # Finding with a configured agent bot reply
        {"id": 1, "in_reply_to_id": None, "user": {"login": "Elder[bot]", "type": "Bot"}},
        {"id": 2, "in_reply_to_id": 1, "user": {"login": "loom-lanes[bot]", "type": "Bot"}},
        # Finding with an unconfigured bot reply (should NOT be handled)
        {"id": 3, "in_reply_to_id": None, "user": {"login": "Elder[bot]", "type": "Bot"}},
        {"id": 4, "in_reply_to_id": 3, "user": {"login": "some-other-app[bot]", "type": "Bot"}},
    ]

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return comments

    monkeypatch.setattr(sentinel.httpx, "get", lambda *args, **kwargs: _Response())

    # The finding with the configured agent bot should be marked as handled
    assert sentinel._replied_to_comment_ids("tok", "owner", "repo", 5) == {1}
    monkeypatch.setattr(sentinel, "_resolved_thread_root_ids", lambda t, o, r, pr: set())
    candidates = [
        {"comment_id": 1, "severity": "high", "rule_name": "configured-bot"},
        {"comment_id": 3, "severity": "high", "rule_name": "other-bot"},
    ]
    assert sentinel._abandoned_findings("tok", "owner", "repo", 5, candidates) == [candidates[1]]


def test_reply_scan_excludes_unconfigured_bot_replies(monkeypatch):
    """A reply from an unconfigured bot is NOT counted as a handled finding."""
    monkeypatch.setattr(sentinel, "get_app_id", lambda: "42")
    # No configured bots
    configured_bots = []
    monkeypatch.setattr(sentinel, "_AGENT_REPLY_BOTS", configured_bots)

    comments = [
        # Finding with an unconfigured bot reply
        {"id": 1, "in_reply_to_id": None, "user": {"login": "Elder[bot]", "type": "Bot"}},
        {"id": 2, "in_reply_to_id": 1, "user": {"login": "some-other-app[bot]", "type": "Bot"}},
        # Finding with a human reply
        {"id": 3, "in_reply_to_id": None, "user": {"login": "reviewer", "type": "User"}},
        {"id": 4, "in_reply_to_id": 3, "user": {"login": "reviewer", "type": "User"}},
    ]

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return comments

    monkeypatch.setattr(sentinel.httpx, "get", lambda *args, **kwargs: _Response())

    # Only the finding with the human reply should be handled
    assert sentinel._replied_to_comment_ids("tok", "owner", "repo", 5) == {3}


def _closed_payload(closer, head_ref):
    return {
        "sender": {"login": closer},
        "pull_request": {"merged": False, "head": {"ref": head_ref}},
    }


def _arm_blocking_flag(monkeypatch):
    monkeypatch.setattr(sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=True))
    _no_candidates(monkeypatch)
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda token, o, r, pr: None)
    posted = []
    monkeypatch.setattr(
        sentinel.httpx, "post",
        lambda url, **kw: posted.append(kw["json"]["body"]) or httpx.Response(
            201, request=httpx.Request("POST", url), json={},
        ),
    )
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: None)
    monkeypatch.setattr(sentinel, "_LOOM_APP_LOGINS", frozenset(("loom-station[bot]",)))
    return posted


def test_skips_lane_pr_closed_by_configured_loom_app(monkeypatch):
    posted = _arm_blocking_flag(monkeypatch)

    out = sentinel.dispatch_pull_request(
        _ctx(_closed_payload("loom-station[bot]", "loom/1403-some-ticket")),
    )

    assert out == {"persona": "sentinel", "result": "skipped"}
    assert posted == []


def test_flags_lane_pr_closed_by_a_person(monkeypatch):
    posted = _arm_blocking_flag(monkeypatch)

    out = sentinel.dispatch_pull_request(
        _ctx(_closed_payload("a-person", "loom/1403-some-ticket")),
    )

    assert out == {"persona": "sentinel", "result": "flagged"}
    assert len(posted) == 1


def test_flags_non_lane_pr_closed_by_loom_app(monkeypatch):
    posted = _arm_blocking_flag(monkeypatch)

    out = sentinel.dispatch_pull_request(
        _ctx(_closed_payload("loom-station[bot]", "feature/x")),
    )

    assert out["result"] == "flagged"
    assert len(posted) == 1


# --- grug#1559: a resolved thread is handled, whoever replied -----------------

_HIGH_REC = {"comment_id": 11, "finding_tags": {"severity": "high"}, "rule_name": "ssrf"}


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _threads_payload(*threads):
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [
            {"isResolved": resolved, "comments": {"nodes": [{"databaseId": root}]}}
            for root, resolved in threads
        ],
    }}}}}


def _arm_clean_verdict_with_high_finding(monkeypatch, *, rest_comments, graphql):
    """Last verdict clean, one high finding (comment 11) on record. REST
    serves `rest_comments`; the GraphQL endpoint answers via `graphql`.
    Returns the list of notice bodies posted."""
    monkeypatch.setattr(sentinel, "get_app_id", lambda: "42")
    monkeypatch.setattr(sentinel, "_high_severity_records", lambda iid, o, r, pr: [_HIGH_REC])
    monkeypatch.setattr(
        sentinel, "get_check_verdict", lambda iid, sha, persona: _verdict(blocking=False),
    )
    monkeypatch.setattr(sentinel, "_find_marker_comment", lambda t, o, r, pr: None)
    monkeypatch.setattr(sentinel, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(sentinel, "record_check_verdict", lambda **kw: None)
    monkeypatch.setattr(sentinel.httpx, "get", lambda *a, **kw: _Resp(rest_comments))
    posted = []

    def _post(url, **kw):
        if url.endswith("/graphql"):
            return graphql(kw)
        posted.append(kw["json"]["body"])
        return httpx.Response(201, request=httpx.Request("POST", url), json={})

    monkeypatch.setattr(sentinel.httpx, "post", _post)
    return posted


def test_resolved_thread_with_only_an_app_reply_raises_no_notice(monkeypatch):
    """The 49-notice false alarm: the finding's thread is resolved and its
    only reply came from an App outside any list. Resolved means handled."""
    elder = {"login": "grug-tribe[bot]", "type": "Bot"}
    app = {"login": "some-unlisted-app[bot]", "type": "Bot"}
    posted = _arm_clean_verdict_with_high_finding(
        monkeypatch,
        rest_comments=[
            {"id": 11, "in_reply_to_id": None, "user": elder, "body": "high | x"},
            {"id": 12, "in_reply_to_id": 11, "user": app, "body": "Addressed."},
        ],
        graphql=lambda kw: _Resp(_threads_payload((11, True))),
    )

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "skipped"}
    assert posted == []


def test_unresolved_high_finding_with_no_reply_still_raises_notice(monkeypatch):
    elder = {"login": "grug-tribe[bot]", "type": "Bot"}
    posted = _arm_clean_verdict_with_high_finding(
        monkeypatch,
        rest_comments=[{"id": 11, "in_reply_to_id": None, "user": elder, "body": "high | x"}],
        graphql=lambda kw: _Resp(_threads_payload((11, False))),
    )

    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))

    assert out == {"persona": "sentinel", "result": "flagged"}
    assert len(posted) == 1
    assert "never got a reply" in posted[0]


def test_graphql_failure_falls_back_to_rest_reply_rules(monkeypatch):
    """A GraphQL error must not crash Haunt or hide the REST answer: a
    human reply still counts, and an unanswered finding still raises."""
    human = {"login": "a-reviewer", "type": "User"}
    elder = {"login": "grug-tribe[bot]", "type": "Bot"}

    def _boom(kw):
        raise httpx.ConnectError("down")

    posted = _arm_clean_verdict_with_high_finding(
        monkeypatch,
        rest_comments=[
            {"id": 11, "in_reply_to_id": None, "user": elder, "body": "high | x"},
            {"id": 12, "in_reply_to_id": 11, "user": human, "body": "Intended."},
        ],
        graphql=_boom,
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))
    assert out == {"persona": "sentinel", "result": "skipped"}
    assert posted == []

    posted = _arm_clean_verdict_with_high_finding(
        monkeypatch,
        rest_comments=[{"id": 11, "in_reply_to_id": None, "user": elder, "body": "high | x"}],
        graphql=lambda kw: _Resp({"errors": [{"type": "FORBIDDEN"}]}),
    )
    out = sentinel.dispatch_pull_request(_ctx({"pull_request": {"merged": True}}))
    assert out == {"persona": "sentinel", "result": "flagged"}
    assert len(posted) == 1


def test_fleet_agent_apps_count_as_replies_by_default():
    """The fleet's Apps are a tested constant, not an empty env default;
    the env var only adds logins."""
    default = sentinel._agent_reply_bots("")
    for login in (
        "loom-brain[bot]", "loom-station[bot]", "loom-lanes[bot]",
        "agent-anthropic-claude-code[bot]", "agent-meta-muse[bot]",
        "agent-openai-dot[bot]", "agent-xai-grok[bot]", "agent-zai-glm[bot]",
        "agent-nvidia-spark[bot]",
        "agent-openai-codex[bot]",
    ):
        assert login in default
    assert "some-unlisted-app[bot]" not in default
    # The merge gate gives this App's answer no weight, so Haunt does not either.
    assert "agent-google-gemini[bot]" not in default
    extended = sentinel._agent_reply_bots("extra-app[bot]  another[bot]")
    assert {"extra-app[bot]", "another[bot]"} <= extended
    assert default <= extended
