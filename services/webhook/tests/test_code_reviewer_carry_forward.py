"""Elder's check must account for its own earlier findings that still stand.

A delta review of a push that touches other lines finds nothing, but the
earlier inline threads on untouched code are still open. Without carrying
them, the check went green over unaddressed blocking findings.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from llm_client import Backend, Finding as LlmFinding, LlmReviewResponse
from review_pipeline import ReviewCoverage
from personas.code_reviewer import carry_forward as cf
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.dedup import rule_marker
from personas.code_reviewer.persona import Finding

_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
"""


def _comment(*, severity="🔥 high", rule="null-deref", path="a.py", line=10,
             author="grug-tribe", minimized=False, url="https://example.test/t1",
             message="x"):
    return {
        "id": "C1", "databaseId": 1, "isMinimized": minimized, "url": url,
        "author": {"login": author}, "path": path, "line": line,
        "originalLine": line, "originalCommit": {"oid": "c0ffee"},
        "body": f"{severity} | _correctness_ | `{rule}`\n\n**What Elder sees**\n\n{message}\n\n"
                f"**Why it matters**\n\nwhy\n\n" + rule_marker(rule),
    }


def _thread(*, outdated=False, resolved=False, comments=None, tid="T1", **kw):
    nodes = comments if comments is not None else [_comment(**kw)]
    return {
        "id": tid, "isResolved": resolved, "isOutdated": outdated,
        "comments": {"totalCount": len(nodes), "nodes": nodes},
    }


def _finding(file="a.py", line=10, rule="null-deref") -> Finding:
    return Finding(file=file, line=line, severity="high", rule_name=rule,
                   message="m", suggestion=None)


# --- pure selection -------------------------------------------------------

def test_open_unchanged_high_thread_is_carried_with_parsed_severity():
    out = cf.select_carried([_thread()], ())
    assert [(c.path, c.line, c.rule, c.severity, c.blocking) for c in out] == [
        ("a.py", 10, "null-deref", "high", True)]
    assert out[0].url == "https://example.test/t1"


@pytest.mark.parametrize("chip,sev", [
    ("💀 critical", "critical"), ("🟠 medium", "medium"), ("👁 low", "low"),
])
def test_severity_is_read_from_every_chip(chip, sev):
    assert cf.select_carried([_thread(severity=chip)], ())[0].severity == sev


@pytest.mark.parametrize("thread", [
    _thread(outdated=True),
    _thread(resolved=True),
    _thread(minimized=True),
    _thread(comments=[_comment(), _comment(author="alice")]),
    _thread(author="alice"),
    _thread(severity="mystery"),
])
def test_threads_that_no_longer_stand_are_not_carried(thread):
    assert cf.select_carried([thread], ()) == ()


def _wrapped(state):
    """A thread whose Elder comment living review (#1187) has annotated."""
    from personas.code_reviewer import living_review as lr

    t = _thread()
    root = t["comments"]["nodes"][0]
    root["body"] = lr.render(root["body"], state)
    return t


def test_dismissed_finding_is_not_carried():
    """#1187: a maintainer's thumbs-down dismissed it; it no longer stands."""
    from personas.code_reviewer import living_review as lr

    assert cf.select_carried([_wrapped(lr.DISMISSED)], ()) == ()


def test_annotated_body_still_reads_its_severity():
    """A stale Resolved chip on a thread a person reopened is still an open
    finding: the severity comes from the preserved original header."""
    from personas.code_reviewer import living_review as lr

    [c] = cf.select_carried([_wrapped(lr.RESOLVED)], ())
    assert c.severity == "high"


def test_thread_resolved_by_a_person_is_not_carried_without_the_flag():
    """#1440: a thread a person resolved carries its resolver in the
    listing (`resolvedBy`) even when the `isResolved` flag itself is not
    in the thread dict the listing hands over. Reading the thread state
    first means that thread is left out, not carried as still open."""
    thread = _thread()
    del thread["isResolved"]
    thread["resolvedBy"] = {"login": "a-reviewer"}
    assert cf.select_carried([thread], ()) == ()


def test_reopened_thread_with_no_resolver_is_carried_again():
    """#1440: a resolved thread a person reopens counts as open again:
    the flag is false and no resolver remains on the thread."""
    thread = _thread(resolved=False)
    thread["resolvedBy"] = None
    assert len(cf.select_carried([thread], ())) == 1


def test_reraised_finding_is_not_double_counted():
    assert cf.select_carried([_thread()], (_finding(line=14),)) == ()
    # a different rule, a different file, or a far line is a separate finding
    assert len(cf.select_carried([_thread()], (_finding(rule="other"),))) == 1
    assert len(cf.select_carried([_thread()], (_finding(file="b.py"),))) == 1
    assert len(cf.select_carried([_thread()], (_finding(line=90),))) == 1


# --- filter_findings_against_resolved_threads (#1457) --------------------

_UNSET = object()


def _thread_for_filter(*, resolved=False, dismissed=False, outdated=False,
                       rule="weakened-test", path="tests/test_foo.py", line=20,
                       author="grug-tribe", reply=None, resolved_by=_UNSET):
    """Thread helper for filter tests."""
    from personas.code_reviewer import living_review as lr
    nodes = [_comment(severity="🔥 high", rule=rule, path=path, line=line, author=author)]
    if reply is not None:
        nodes.append({
            "id": "C2", "databaseId": 2, "isMinimized": False, "url": "https://example.test/t1#c2",
            "author": {"login": "human-reviewer"}, "path": path, "line": line,
            "originalLine": line, "originalCommit": {"oid": "c0ffee"},
            "body": reply,
        })
    t = {
        "id": "T1", "isResolved": resolved, "isOutdated": outdated,
        "comments": {"totalCount": len(nodes), "nodes": nodes},
    }
    if resolved_by is _UNSET:
        if resolved:
            t["resolvedBy"] = {"login": "maintainer"}
    elif resolved_by is not None:
        t["resolvedBy"] = resolved_by
    if dismissed:
        root = t["comments"]["nodes"][0]
        root["body"] = lr.render(root["body"], lr.DISMISSED)
    return t


def test_filter_removes_finding_matching_resolved_thread():
    """A lane-work finding matching a resolved thread is filtered out."""
    thread = _thread_for_filter(resolved=True)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == ()


def test_filter_removes_finding_matching_dismissed_thread():
    """A lane-work finding matching a dismissed thread is filtered out."""
    thread = _thread_for_filter(dismissed=True)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == ()


def test_filter_keeps_finding_with_no_matching_thread():
    """A lane-work finding with no matching resolved/dismissed thread is kept."""
    thread = _thread_for_filter(resolved=True, rule="other-rule")
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_filter_keeps_finding_far_from_thread_line():
    """A finding far from the thread's anchor line is kept (different location)."""
    thread = _thread_for_filter(resolved=True, line=20)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=90)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_filter_keeps_finding_different_file():
    """A finding in a different file is kept."""
    thread = _thread_for_filter(resolved=True, path="tests/test_bar.py")
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_filter_keeps_open_thread():
    """A finding matching an OPEN (not resolved/dismissed) thread is kept."""
    thread = _thread_for_filter(resolved=False)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_filter_with_none_threads_returns_original():
    """When threads is None (listing failure), original findings are returned."""
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=None, pr_author="alice",
    )
    assert filtered == (finding,)


def test_filter_multiple_findings_mixed():
    """Multiple findings: some filtered, some kept."""
    thread = _thread_for_filter(resolved=True, rule="weakened-test", line=20)
    finding1 = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    finding2 = _finding(rule="weakened-test", file="tests/test_foo.py", line=90)
    finding3 = _finding(rule="null-deref", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding1, finding2, finding3), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding2, finding3)


def test_filter_reraises_finding_when_code_changed_with_reply_explanation():
    """#1457: When the code changed (outdated=True), finding is re-raised and
    explains what changed since the earlier answer."""
    thread = _thread_for_filter(
        resolved=True, outdated=True, reply="Removed because feature deprecated",
    )
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    (reraised,) = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert reraised.rule_name == "weakened-test"
    assert "changed since earlier answer" in reraised.message
    assert "Removed because feature deprecated" in reraised.message


def test_filter_reraises_finding_when_code_changed_without_reply():
    """#1457: When code changed (outdated=True) but no reply text, finding
    is re-raised stating code changed since earlier answer."""
    thread = _thread_for_filter(resolved=True, outdated=True)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    (reraised,) = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert reraised.rule_name == "weakened-test"
    assert "changed since earlier answer" in reraised.message


def test_finding_resolved_with_reply_is_not_raised_unless_code_changed():
    """#1457: A finding whose thread a person resolved with a reply is not raised
    again on a later review of the same pull request unless the code it points at changed."""
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)

    # When code did not change (outdated=False): finding is suppressed
    thread_unchanged = _thread_for_filter(
        resolved=True, outdated=False, reply="Removed because feature was deprecated",
    )
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread_unchanged], pr_author="alice",
    )
    assert filtered == ()

    # When code changed (outdated=True): finding is re-raised with explanation
    thread_changed = _thread_for_filter(
        resolved=True, outdated=True, reply="Removed because feature was deprecated",
    )
    (reraised,) = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread_changed], pr_author="alice",
    )
    assert reraised.rule_name == "weakened-test"
    assert "changed since earlier answer" in reraised.message


def test_thread_resolved_by_pr_author_does_not_hide_finding():
    """#1582: A thread resolved by the PR author must not hide the matching finding."""
    thread = _thread_for_filter(
        resolved=True, resolved_by={"login": "alice"}, rule="weakened-test", line=20,
    )
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


@pytest.mark.parametrize("bot_resolver", [
    {"login": "loom-lanes[bot]"},
    {"login": "some-agent[bot]"},
    {"login": "loom-brain", "__typename": "Bot"},
    {"login": "grug-tribe"},
])
def test_thread_resolved_by_app_does_not_hide_finding(bot_resolver):
    """#1582: A thread resolved by an App/Bot must not hide the matching finding."""
    thread = _thread_for_filter(
        resolved=True, resolved_by=bot_resolver, rule="weakened-test", line=20,
    )
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_thread_resolved_by_another_maintainer_hides_finding():
    """#1582: A thread resolved by another maintainer behaves as it does today (hidden)."""
    thread = _thread_for_filter(
        resolved=True, resolved_by={"login": "bob-maintainer"}, rule="weakened-test", line=20,
    )
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == ()


def test_seeded_security_finding_is_never_dropped_by_resolved_thread():
    """#1582: A seeded security/SAST finding is never dropped by a thread resolve alone,
    even if resolved by another maintainer. A thread resolve is not evidence of a fix."""
    sec_finding = Finding(
        file="services/auth.py", line=42, severity="high",
        rule_name="cleartext-secret-log",
        message="Logging plaintext token", suggestion=None,
        category="security",
    )
    # Even if another maintainer resolved the thread:
    thread_maintainer = _thread_for_filter(
        resolved=True, resolved_by={"login": "bob-maintainer"},
        rule="cleartext-secret-log", path="services/auth.py", line=42,
    )
    filtered = cf.filter_findings_against_resolved_threads(
        (sec_finding,), 1, "o", "r", 2, threads=[thread_maintainer], pr_author="alice",
    )
    assert filtered == (sec_finding,)

    # If resolved by PR author or App:
    thread_author = _thread_for_filter(
        resolved=True, resolved_by={"login": "alice"},
        rule="cleartext-secret-log", path="services/auth.py", line=42,
    )
    filtered_author = cf.filter_findings_against_resolved_threads(
        (sec_finding,), 1, "o", "r", 2, threads=[thread_author], pr_author="alice",
    )
    assert filtered_author == (sec_finding,)


def test_seeded_security_finding_dismissed_via_living_review_is_dropped():
    """#1582: A seeded security finding dismissed via living review (thumbs-down) is
    dropped as a maintainer-confirmed false positive."""
    sec_finding = Finding(
        file="services/auth.py", line=42, severity="high",
        rule_name="cleartext-secret-log",
        message="Logging plaintext token", suggestion=None,
        category="security",
    )
    thread_dismissed = _thread_for_filter(
        dismissed=True, rule="cleartext-secret-log", path="services/auth.py", line=42,
    )
    filtered = cf.filter_findings_against_resolved_threads(
        (sec_finding,), 1, "o", "r", 2, threads=[thread_dismissed], pr_author="alice",
    )
    assert filtered == ()


def test_thread_resolved_without_resolver_does_not_hide_finding():
    """#1582: A thread resolved without a resolver recorded does not hide finding."""
    thread = _thread_for_filter(resolved=True, resolved_by=None, rule="weakened-test", line=20)
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == (finding,)


def test_thread_resolved_with_empty_pr_author_does_not_hide_finding():
    """#1582: If pr_author is empty, fail-closed: do not hide finding."""
    thread = _thread_for_filter(
        resolved=True, resolved_by={"login": "maintainer"}, rule="weakened-test", line=20,
    )
    finding = _finding(rule="weakened-test", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="",
    )
    assert filtered == (finding,)


def test_non_security_grug_rule_is_hidden_by_maintainer_resolve():
    """#1582: A non-security rule prefixed with grug- (e.g. grug-format) is hidden
    when resolved by another maintainer."""
    thread = _thread_for_filter(
        resolved=True, resolved_by={"login": "bob-maintainer"}, rule="grug-format", line=20,
    )
    finding = _finding(rule="grug-format", file="tests/test_foo.py", line=20)
    filtered = cf.filter_findings_against_resolved_threads(
        (finding,), 1, "o", "r", 2, threads=[thread], pr_author="alice",
    )
    assert filtered == ()


# --- verdict plumbing -----------------------------------------------------

def _carried(*sevs):
    return tuple(cf.CarriedFinding("a.py", i + 1, "r", s, "") for i, s in enumerate(sevs))


def test_high_carried_in_blocking_mode_fails_a_clean_title_and_lists_it():
    concl, title, summary = cf.apply_to_check(
        _carried("high", "low"), conclusion="success",
        title="Living Hunt aaa..bbb - Elder clear - no markings",
        summary="## Markings Board\n\nLiving Hunt: reviewing `aaa..bbb`",
        blocking_mode=True)
    assert concl == "failure"
    assert title == ("Living Hunt aaa..bbb - Elder: 2 earlier finding(s) "
                     "still open (1 high/critical)")
    assert "Living Hunt: reviewing `aaa..bbb`" in summary
    assert "`a.py:1` `r` high" in summary


def test_medium_and_low_carried_never_change_the_conclusion():
    concl, title, _ = cf.apply_to_check(
        _carried("medium", "low"), conclusion="success",
        title="Elder clear - no markings", summary="s", blocking_mode=True)
    assert concl == "success"
    assert title == "Elder: 2 earlier finding(s) still open (0 high/critical)"


def test_advisory_mode_keeps_its_conclusion():
    concl, _, _ = cf.apply_to_check(
        _carried("critical"), conclusion="neutral", title="t", summary="s",
        blocking_mode=False)
    assert concl == "neutral"


def test_fresh_findings_title_gets_a_suffix():
    _, title, _ = cf.apply_to_check(
        _carried("high"), conclusion="failure",
        title="Elder markings - 1 blocking, 1 total", summary="s",
        blocking_mode=True)
    assert title == ("Elder markings - 1 blocking, 1 total; 1 earlier "
                     "finding(s) still open (1 high/critical)")


def test_summary_list_is_bounded_to_ten_lines():
    _, _, summary = cf.apply_to_check(
        _carried(*["high"] * 14), conclusion="success", title="Elder clear - x",
        summary="s", blocking_mode=True)
    assert summary.count("\n- `a.py:") == 10
    assert "and 4 more" in summary


def test_nothing_carried_changes_nothing():
    assert cf.apply_to_check((), conclusion="success", title="t", summary="s",
                             blocking_mode=True) == ("success", "t", "s")


def test_listing_failure_fails_open_and_logs(monkeypatch, caplog):
    def boom(*a, **kw):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(cf, "with_install_token_retry", boom)
    with caplog.at_level("WARNING"):
        assert cf.list_threads(1, "o", "r", 2) is None
    rec = [r for r in caplog.records if r.message == "elder_carry_forward_failed"]
    assert rec and rec[0].kind == "ConnectError"


# --- through dispatch_code_review -----------------------------------------

def _payload(action="synchronize"):
    return {
        "action": action, "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7, "head": {"sha": "abcd1234efgh"},
            "base": {"sha": "base5678ijkl"}, "title": "t", "body": "b",
            "user": {"login": "alice"},
        },
    }


def _run(monkeypatch, *, blocking, threads, action="synchronize", llm=None,
         reviews=None, resolver=None):
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry",
        lambda install_id, fn: fn("tok"))
    monkeypatch.setattr(
        review_publish, "with_install_token_retry",
        lambda install_id, fn: fn("tok"))
    llm = llm or LlmReviewResponse(kind="reviewed", findings=(),
                                   backend_used=Backend.POOLSIDE)
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    from personas.code_reviewer import thread_resolver
    monkeypatch.setattr(thread_resolver, "with_install_token_retry", lambda _i, fn: fn("tok"))
    checks: list = []
    monkeypatch.setattr(cr_dispatch, "post_check_run",
                        lambda tok, o, r, res, **kw: checks.append(res) or {})
    posted = reviews if reviews is not None else []
    monkeypatch.setattr(cr_dispatch, "post_review",
                        lambda *a, **kw: posted.append(kw["result"]) or {})
    listings: list = []

    def list_threads(*a, **kw):
        listings.append(a)
        if isinstance(threads, Exception):
            raise threads
        return threads
    monkeypatch.setattr(cr_dispatch.carry_forward, "list_threads", list_threads)
    seen: list = []
    monkeypatch.setattr(cr_dispatch, "resolve_fixed_threads",
                        resolver or (lambda *a, **kw: seen.append(kw) or 0))

    def get(url, **kw):
        if "/compare/c0ffee..." in url:
            response = MagicMock(spec=httpx.Response)
            response.status_code = 200
            response.json.return_value = {"status": "ahead", "files": [
                {"filename": "a.py", "patch": "@@ -10 +10 @@\n-old\n+new"},
            ]}
            return response
        if "/comments" in url:
            r = MagicMock(spec=httpx.Response)
            r.status_code = 200
            r.raise_for_status = MagicMock()
            r.json = MagicMock(return_value=[])
            return r
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.text = _DIFF
        return r

    with patch("httpx.get", side_effect=get):
        cr_dispatch.dispatch_code_review(_payload(action), blocking=blocking)
    return checks[-1], listings, seen


def test_clean_delta_over_open_high_thread_fails_in_blocking_mode(monkeypatch):
    check, listings, _ = _run(monkeypatch, blocking=True, threads=[_thread()])
    assert check.conclusion == "failure"
    assert check.title == "Elder: 1 earlier finding(s) still open (1 high/critical)"
    assert "`a.py:10` `null-deref` high" in check.summary
    assert "https://example.test/t1" in check.summary
    assert len(listings) == 1


def test_advisory_mode_keeps_neutral_but_still_reports(monkeypatch):
    check, _, _ = _run(monkeypatch, blocking=False, threads=[_thread()])
    assert check.conclusion == "neutral"
    assert "1 earlier finding(s) still open" in check.title


def test_medium_carried_leaves_a_clean_check_green(monkeypatch):
    check, _, _ = _run(monkeypatch, blocking=True,
                       threads=[_thread(severity="🟠 medium")])
    assert check.conclusion == "success"


def test_resolved_high_thread_does_not_block_a_clean_delta(monkeypatch):
    """#1440: a delta review with one resolved high finding and no new
    markings concludes success. The resolved thread is the incident
    shape: Elder's root comment plus answers from other authors."""
    thread = _thread(resolved=True, comments=[
        _comment(),
        _comment(author="other-bot"),
        _comment(author="another-bot"),
    ])
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread])
    assert check.conclusion == "success"
    assert "Elder clear" in check.title
    assert "earlier finding" not in check.title


def test_thread_resolved_by_a_person_does_not_block_a_clean_delta(monkeypatch):
    """#1440, through dispatch: the listing hands over the thread's
    resolver and no `isResolved` flag; the check still concludes success."""
    thread = _thread()
    del thread["isResolved"]
    thread["resolvedBy"] = {"login": "a-reviewer"}
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread])
    assert check.conclusion == "success"
    assert "Elder clear" in check.title


def test_outdated_thread_does_not_block(monkeypatch):
    check, _, _ = _run(monkeypatch, blocking=True, threads=[_thread(outdated=True)])
    assert check.conclusion == "success"
    assert "Elder clear" in check.title


def test_listing_failure_publishes_as_before(monkeypatch):
    # list_threads itself swallows errors; simulate its documented None.
    check, listings, seen = _run(monkeypatch, blocking=True, threads=None)
    assert check.conclusion == "success"
    assert "Elder clear" in check.title
    assert seen[0]["threads"] is None


def test_first_review_does_not_list(monkeypatch):
    check, listings, _ = _run(monkeypatch, blocking=True, threads=[_thread()],
                              action="opened")
    assert listings == []
    assert check.conclusion == "success"


def test_the_one_listing_is_shared_with_the_resolver(monkeypatch):
    threads = [_thread()]
    _, listings, seen = _run(monkeypatch, blocking=True, threads=threads)
    assert len(listings) == 1
    assert seen[0]["threads"] is threads


def test_reraised_finding_counts_once(monkeypatch):
    llm = LlmReviewResponse(
        kind="reviewed", backend_used=Backend.POOLSIDE,
        findings=(LlmFinding(path="src/x.py", line=2, rule="null-deref",
                             severity="high", message="m"),))  # type: ignore[arg-type]
    thread = _thread(path="src/x.py", line=2)
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread], llm=llm)
    assert check.conclusion == "failure"
    assert "earlier finding" not in check.title


def test_merge_lane_work_reads_review_time_title_and_criteria_making_removal_non_blocking():
    """#1457: _merge_lane_work_for_pass reads PR title and linked criteria at review time;
    a removal they name produces medium severity (not blocking)."""
    from personas.code_reviewer.diff_parser import parse_diff
    from personas.code_reviewer.dispatch import _LaneWorkInputs, _merge_lane_work_for_pass
    from personas.code_reviewer.persona import CodeReviewEvaluation

    diff = (
        "diff --git a/tests/test_x.py b/tests/test_x.py\n"
        "--- a/tests/test_x.py\n"
        "+++ b/tests/test_x.py\n"
        "@@ -1,6 +1,2 @@\n"
        "-def test_alpha():\n"
        "-    assert True\n"
        "-def test_beta():\n"
        "-    assert True\n"
        "+def test_gamma():\n"
        "+    pass\n"
    )
    hunks = parse_diff(diff)
    inputs = _LaneWorkInputs(diff, hunks, {}, {})
    clean_eval = CodeReviewEvaluation(findings=(), conclusion="success")

    pr_context = {
        "installation_id": 11,
        "repo": "owner/repo",
        "pr_number": 7,
        "head_sha": "abc1234",
        "title": "Initial title without removal",
        "body": "Closes #9",
    }

    with (
        patch(
            "personas.code_reviewer.dispatch._fetch_pr_title_and_body",
            return_value=("Retire the reaction-only acknowledgment and remove tests", "Closes #9", []),
        ),
        patch("personas.code_reviewer.dispatch._full_pr_lane_work_inputs", return_value=inputs),
        patch("personas.code_reviewer.dispatch._attach_linked_issue_context") as mock_attach,
    ):
        def _set_criteria(ctx, **kw):
            ctx["linked_issue_context"] = "### Linked issue 9\n\n- [ ] Remove the reaction-only acknowledgment\n"
        mock_attach.side_effect = _set_criteria

        merged = _merge_lane_work_for_pass(
            clean_eval, inputs, pr_context, living_range="p1..p2", base_sha="b0",
            correctness_only=False, action="synchronize",
        )

    wv = [f for f in merged.findings if f.rule_name == "weakened-test"]
    assert len(wv) == 1
    assert wv[0].severity == "medium"

    # Contrast: without review-time removal in title or criteria, finding is high (blocking)
    pr_context_unnamed = {
        "installation_id": 11, "repo": "owner/repo", "pr_number": 7,
        "head_sha": "abc1234", "title": "Normal title", "body": "Closes #9",
    }
    with (
        patch(
            "personas.code_reviewer.dispatch._fetch_pr_title_and_body",
            return_value=("Normal title", "Closes #9", []),
        ),
        patch("personas.code_reviewer.dispatch._full_pr_lane_work_inputs", return_value=inputs),
        patch("personas.code_reviewer.dispatch._attach_linked_issue_context"),
    ):
        merged_high = _merge_lane_work_for_pass(
            clean_eval, inputs, pr_context_unnamed, living_range="p1..p2", base_sha="b0",
            correctness_only=False, action="synchronize",
        )
    wv_high = [f for f in merged_high.findings if f.rule_name == "weakened-test"]
    assert len(wv_high) == 1
    assert wv_high[0].severity == "high"


def test_fetch_pr_title_and_body_handles_http_errors_and_propagates_unexpected():
    from personas.code_reviewer.dispatch import _fetch_pr_title_and_body

    # Short-circuits on falsy inputs
    assert _fetch_pr_title_and_body(0, "owner", "repo", 1) is None

    # Expected HTTPStatusError returns None
    with patch("personas.code_reviewer.dispatch.with_install_token_retry") as mock_retry:
        req = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/1")
        resp = httpx.Response(404, request=req)
        mock_retry.side_effect = httpx.HTTPStatusError("not found", request=req, response=resp)
        assert _fetch_pr_title_and_body(11, "owner", "repo", 1) is None

    # Expected RequestError returns None
    with patch("personas.code_reviewer.dispatch.with_install_token_retry") as mock_retry:
        req = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/1")
        mock_retry.side_effect = httpx.RequestError("connect fail", request=req)
        assert _fetch_pr_title_and_body(11, "owner", "repo", 1) is None

    # Expected ValueError (e.g. invalid json) returns None
    with patch("personas.code_reviewer.dispatch.with_install_token_retry") as mock_retry:
        mock_retry.side_effect = ValueError("bad json")
        assert _fetch_pr_title_and_body(11, "owner", "repo", 1) is None

    # Bug like TypeError is not swallowed (#1457)
    with patch("personas.code_reviewer.dispatch.with_install_token_retry") as mock_retry:
        mock_retry.side_effect = TypeError("bug in code")
        with pytest.raises(TypeError, match="bug in code"):
            _fetch_pr_title_and_body(11, "owner", "repo", 1)



# --- whole-PR lane-work rules are measured again on every review (#2156) ---
#
# Recorded shape: a skill-file PR. Its first head drew the criteria check's
# high intent-mismatch and an unbacked-claim, both anchored on a line no
# later push changed. Every later `/grug improve` ran both rules over the
# full PR, raised neither, and still requested changes on the carried high,
# in a body that read "0 finding(s)".

_UNMET = (
    "No hunk in this diff can satisfy #1178 criterion 3 \"The rule cites "
    "#4242 and the follow-up PR as the measured examples.\"."
)
_UNBACKED = (
    "The PR body ticks 1 box for a check of a live system, host or "
    "measurement: #1178 criterion 1: \"standard-testing gains a rule\"."
)


def _lane_thread(rule, message, *, severity="🔥 high", tid="T9"):
    t = _thread(rule=rule, severity=severity, path="skills/x/SKILL.md", line=3,
                tid=tid)
    root = t["comments"]["nodes"][0]
    root["body"] = (
        f"{severity} | _general_ | `{rule}` | 🪨 heavy lift | "
        f"`skills/x/SKILL.md:3` | {message}\n\n" + rule_marker(rule)
    )
    return t


def _recorded_threads():
    return [
        _lane_thread("intent-mismatch", _UNMET),
        _lane_thread("unbacked-claim", _UNBACKED,
                     severity="🟠 medium", tid="T10"),
    ]


def test_an_unbacked_claim_thread_without_the_checks_wording_stays_carried():
    # Provenance, not the rule name: a thread labelled unbacked-claim that
    # the lane check did not write is never cleared by its re-measure.
    other = _lane_thread("unbacked-claim", "This box claims a deploy that never ran",
                         severity="🔥 high", tid="T11")
    measured = frozenset({"criteria-coverage", "unbacked-claims"})
    out = cf.select_carried([other], (), remeasured=measured)
    assert [c.rule for c in out] == ["unbacked-claim"]
    # The lane check's own wording clears on the same clean re-measure.
    ours = _lane_thread("unbacked-claim", _UNBACKED, severity="🔥 high", tid="T12")
    assert cf.select_carried([ours], (), remeasured=measured) == ()


def test_clean_remeasure_drops_the_lane_work_threads():
    out = cf.select_carried(
        _recorded_threads(), (),
        remeasured=frozenset({"criteria-coverage", "unbacked-claims"}),
    )
    assert out == ()


def test_without_a_remeasure_the_lane_work_threads_are_still_carried():
    out = cf.select_carried(_recorded_threads(), ())
    assert [(c.rule, c.severity) for c in out] == [
        ("intent-mismatch", "high"), ("unbacked-claim", "medium")]


def test_a_failed_rule_keeps_only_its_own_threads_carried():
    from personas.code_reviewer.lane_work import measured_cleanly

    measured = measured_cleanly(
        [("criteria-coverage", "ValueError")], inputs_complete=True, has_criteria=True,
    )
    assert measured == frozenset({"unbacked-claims"})
    out = cf.select_carried(_recorded_threads(), (), remeasured=measured)
    assert [c.rule for c in out] == ["intent-mismatch"]


def test_a_model_intent_mismatch_is_carried_after_a_remeasure():
    # The model writes intent-mismatch too, about lines a delta may not
    # show again; only the criteria check's own wording is re-measured.
    model = _lane_thread("intent-mismatch", "The diff adds the forbidden retry")
    # The bare opening words, without the `#N criterion K "` reference the
    # check renders, are not the check's sentence either.
    prefix_only = _lane_thread(
        "intent-mismatch", "No hunk in this diff can satisfy the retry criterion",
        tid="T13",
    )
    out = cf.select_carried(
        [model, prefix_only], (),
        remeasured=frozenset({"criteria-coverage", "unbacked-claims"}),
    )
    assert [c.rule for c in out] == ["intent-mismatch", "intent-mismatch"]


def test_review_note_names_only_the_blocking_carried_findings():
    carried = cf.select_carried(_recorded_threads(), ())
    note = cf.review_note(carried)
    assert note.startswith("Changes requested for 1 earlier finding(s) still open")
    assert "`skills/x/SKILL.md:3` `intent-mismatch` high" in note
    assert "unbacked-claim" not in note
    assert cf.review_note(carried[1:]) == ""


def _run_capturing_reviews(monkeypatch, threads):
    real_pass = cr_dispatch._merge_lane_work_for_pass

    def lane_pass(evaluation, this_pass, pr_context, **kw):
        out = real_pass(evaluation, this_pass, pr_context, **kw)
        # The stubbed fetches give this pass no ticket to read, so it records
        # nothing; record what a complete pass records (that path has its
        # own tests in test_lane_rule_isolation.py).
        pr_context["lane_work_measured"] = frozenset(
            {"criteria-coverage", "unbacked-claims"},
        )
        return out
    monkeypatch.setattr(cr_dispatch, "_merge_lane_work_for_pass", lane_pass)
    reviews: list = []
    check, _, _ = _run(monkeypatch, blocking=True, threads=threads, reviews=reviews)
    return check, reviews


def test_recorded_shape_clean_remeasure_does_not_fail_the_check(monkeypatch):
    check, reviews = _run_capturing_reviews(monkeypatch, _recorded_threads())
    assert check.conclusion == "success"
    assert "earlier finding" not in check.title
    assert all(r.event != "REQUEST_CHANGES" for r in reviews)


def test_a_carried_high_names_itself_in_the_request_changes_body(monkeypatch):
    check, reviews = _run_capturing_reviews(monkeypatch, [_thread()])
    assert check.conclusion == "failure"
    (review,) = [r for r in reviews if r.event == "REQUEST_CHANGES"]
    assert "0 finding(s)" in review.body
    assert "Changes requested for 1 earlier finding(s) still open" in review.body
    assert "`a.py:10` `null-deref` high [thread](https://example.test/t1)" in review.body
    # The note sits above the machine-read tags.
    assert review.body.index("Changes requested for") < review.body.index(
        "<!-- grug:review persona=")


# --- re-verification of a carried blocking finding (grug#2179) -------------

_PHANTOM = (
    "The private helper `_claim_once` reads the shared flag without the lock, "
    "so a second worker can claim the job once it is done."
)
_ANCHORED = "def run(job):\n    done = job.claim()\n    return done\n"


def _phantom_carried(message=_PHANTOM, severity="🔥 high"):
    return cf.select_carried(
        [_thread(severity=severity, message=message, path="svc/run.py")], (),
    )


def test_a_carried_finding_keeps_the_finding_text():
    (c,) = _phantom_carried()
    assert c.message == _PHANTOM


def test_a_carried_blocking_finding_naming_an_absent_helper_becomes_a_note():
    carried = _phantom_carried()

    (out,) = cf.reverify_carried(carried, {"svc/run.py": _ANCHORED}, {}, {})

    assert (out.severity, out.blocking) == ("low", False)
    assert out.reverified == ("_claim_once",)
    conclusion, _title, summary = cf.apply_to_check(
        (out,), conclusion="success", title="Elder clear - x", summary="s",
        blocking_mode=True,
    )
    assert conclusion == "success"
    assert "`_claim_once`" in summary


def test_a_carried_finding_naming_a_helper_that_resolves_stays_blocking():
    carried = _phantom_carried()
    head = {"svc/run.py": _ANCHORED, "svc/other.py": "def _claim_once(): ...\n"}

    assert cf.reverify_carried(carried, head, {}, {}) == carried


def test_a_carried_finding_naming_a_symbol_in_its_anchored_file_stays_blocking():
    carried = _phantom_carried()
    head = {"svc/run.py": _ANCHORED + "def _claim_once(): ...\n"}

    assert cf.reverify_carried(carried, head, {}, {}) == carried


def test_a_carried_finding_with_an_unread_anchored_file_stays_blocking():
    carried = _phantom_carried()

    assert cf.reverify_carried(carried, {}, {}, {}) == carried


def test_a_carried_name_found_in_base_or_cross_file_text_stays_blocking():
    carried = _phantom_carried()
    head = {"svc/run.py": _ANCHORED}

    assert cf.reverify_carried(carried, head, {"x.py": "_claim_once = 1"}, {}) == carried
    assert cf.reverify_carried(carried, head, {}, {"y.py": "_claim_once = 1"}) == carried


def test_a_carried_finding_that_says_the_helper_is_missing_stays_blocking():
    carried = _phantom_carried(
        "The helper `_claim_once` is missing, so the second worker can claim the job.",
    )

    assert cf.reverify_carried(carried, {"svc/run.py": _ANCHORED}, {}, {}) == carried


def test_a_carried_non_blocking_finding_is_not_judged():
    carried = _phantom_carried(severity="🟠 medium")

    assert cf.reverify_carried(carried, {"svc/run.py": _ANCHORED}, {}, {}) == carried


def test_head_with_anchors_reads_only_the_anchored_files_the_review_lacks(monkeypatch):
    carried = _phantom_carried()
    asked = []
    monkeypatch.setattr(
        cf, "with_install_token_retry", lambda i, fn: fn("tok"),
    )
    monkeypatch.setattr(
        review_publish, "fetch_file_contents",
        lambda tok, o, r, paths, ref, **k: asked.append((paths, ref)) or {p: _ANCHORED for p in paths},
    )

    head = cf.head_with_anchors(
        carried, {"other.py": "x"}, installation_id=1, owner="o", repo="r", head_sha="h1",
    )

    assert asked == [(("svc/run.py",), "h1")]
    assert head == {"other.py": "x", "svc/run.py": _ANCHORED}
    asked.clear()
    cf.head_with_anchors(carried, head, installation_id=1, owner="o", repo="r", head_sha="h1")
    assert asked == []


def test_head_with_anchors_returns_what_it_has_when_the_fetch_fails(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(cf, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(review_publish, "fetch_file_contents", boom)

    head = cf.head_with_anchors(
        _phantom_carried(), {"o.py": "x"}, installation_id=1, owner="o", repo="r", head_sha="h",
    )

    assert head == {"o.py": "x"}


def test_a_re_review_carries_a_phantom_blocking_thread_as_a_note(monkeypatch):
    from personas.code_reviewer.persona import CodeReviewEvaluation

    monkeypatch.setattr(cf, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(
        review_publish, "fetch_file_contents",
        lambda tok, o, r, paths, ref, **k: {p: _ANCHORED for p in paths},
    )
    threads = [_thread(message=_PHANTOM, path="svc/run.py")]
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")

    def fold(threads_in, head_files=None):
        return cr_dispatch._carry_into_check(
            action="review", evaluation=evaluation, mode="blocking",
            installation_id=1, owner="o", repo_name="r", pull_number=5,
            head_sha="h1", conclusion="success", title="Elder clear - x",
            summary="s", threads=threads_in, head_files=head_files,
        )

    conclusion, title, summary, _listed, carried = fold(threads)

    assert conclusion == "success"
    assert not any(c.blocking for c in carried)
    assert "0 high/critical" in title
    assert "`_claim_once`" in summary

    real = [_thread(message=_PHANTOM, path="svc/run.py")]
    conclusion, *_rest, carried = fold(
        real, {"svc/run.py": _ANCHORED + "def _claim_once(): ...\n"},
    )
    assert conclusion == "failure"
    assert any(c.blocking for c in carried)


def test_author_app_resolve_without_reply_keeps_dead_code_finding_live(monkeypatch):
    """#2297: the author App resolved a low duplicate-branch finding without a reply."""
    thread = _thread(resolved=True, severity="👁 low", rule="dead-code",
                     message="The same condition appears twice in a row.")
    thread["resolvedBy"] = {"login": "author-app", "__typename": "Bot"}
    reviews = []
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread], reviews=reviews)
    # The ticket requires this unresolved finding to remain live and prevent approval.
    assert "1 earlier finding(s) still open" in check.title
    assert check.conclusion == "failure"
    assert reviews[-1].event != "APPROVE"



def test_one_improve_after_author_fix_reply_approves(monkeypatch):
    """Ticket #2297: a prior-head finding answered by the author settles in one improve."""
    from personas.code_reviewer import thread_resolver

    reply = _comment(author="alice")
    reply["body"] = "Fixed in abcd1234"
    thread = _thread(comments=[_comment(), reply])
    reviews = []
    resolved = []

    def resolve(installation_id, thread_id, comment_id, **kwargs):
        assert not reviews, "The author reply must settle before the verdict is posted"
        resolved.append(thread_id)
        return "resolved"

    monkeypatch.setattr(thread_resolver, "_resolve_or_collapse", resolve)
    monkeypatch.setattr(thread_resolver, "_update_board_closed_threads", lambda *a: None)
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread], action="rerun",
                       reviews=reviews, resolver=thread_resolver.resolve_fixed_threads)
    assert resolved == ["T1"]
    assert thread["isResolved"]
    assert check.conclusion == "success"
    assert reviews[-1].event == "APPROVE"


@pytest.mark.parametrize("incomplete", [
    LlmReviewResponse(kind="reviewed", error="low confidence: incomplete answer"),
    LlmReviewResponse(kind="reviewed", error="partial review: failed cohort",
                      coverage=ReviewCoverage(2, 1, (1,), ("first", "second"))),
    LlmReviewResponse(kind="reviewed", coverage=ReviewCoverage(2, 1, (1,), ("first", "second"))),
    LlmReviewResponse(kind="reviewed", coverage=ReviewCoverage(1, 1, (), ("first",), capped_cohorts=(0,))),
    LlmReviewResponse(kind="parse_failed"),
])
def test_incomplete_review_carries_author_fix_until_complete_review(monkeypatch, incomplete):
    """#2297: a reply needs a complete review before it settles the finding."""
    from personas.code_reviewer import thread_resolver

    reply = _comment(author="alice")
    reply["body"] = "Fixed in abcd1234"
    thread = _thread(comments=[_comment(), reply])
    reviews = []
    resolved = []

    def resolve(installation_id, thread_id, comment_id, **kwargs):
        assert not reviews, "The author reply must settle before the verdict is posted"
        resolved.append(thread_id)
        return "resolved"

    monkeypatch.setattr(thread_resolver, "_resolve_or_collapse", resolve)
    monkeypatch.setattr(thread_resolver, "_update_board_closed_threads", lambda *a: None)
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread], action="rerun",
                       llm=incomplete, reviews=reviews,
                       resolver=thread_resolver.resolve_fixed_threads)
    # A partial or failed review has no authority to settle the fixture's finding.
    assert resolved == []
    assert not thread["isResolved"]
    assert "`a.py:10` `null-deref` high" in check.summary
    assert check.conclusion == "failure"
    assert all(review.event != "APPROVE" for review in reviews)

    reviews.clear()
    check, _, _ = _run(monkeypatch, blocking=True, threads=[thread], action="rerun",
                       llm=LlmReviewResponse(kind="reviewed", coverage=ReviewCoverage(1, 1, (), ("first",))),
                       reviews=reviews, resolver=thread_resolver.resolve_fixed_threads)
    # A complete clean review may now settle the same reply and approve.
    assert resolved == ["T1"]
    assert thread["isResolved"]
    assert check.conclusion == "success"
    assert reviews[-1].event == "APPROVE"
