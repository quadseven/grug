"""Tests for personas/code_reviewer/thread_resolver.py (#1102).

On a new Elder review, Elder resolves ITS OWN inline threads whose code a
later push changed and which the new review does not re-raise, replying
"fixed in <sha>" first. Anyone else's thread, and any thread a person
replied to, is never touched.
"""
from __future__ import annotations

import httpx
import pytest
from personas import board_client as bc
from personas.code_reviewer import thread_resolver as tr
from personas.code_reviewer.dedup import rule_marker
from personas.code_reviewer.persona import Finding

HEAD = "abcdef1234567890abcdef1234567890abcdef12"


def _finding(file="a.py", line=10, rule="null-deref") -> Finding:
    return Finding(
        file=file, line=line, severity="high", rule_name=rule,
        message="m", suggestion=None,
    )


def _comment(author="grug-tribe", rule="null-deref", oid="c0ffee", db_id=1):
    body = "finding\n\n" + (rule_marker(rule) if rule else "")
    return {
        "databaseId": db_id, "author": {"login": author}, "body": body,
        "path": "a.py", "line": None, "originalLine": 10,
        "originalCommit": {"oid": oid} if oid else None,
    }


def _thread(tid="T1", *, outdated=True, resolved=False, comments=None,
            total=None):
    nodes = comments if comments is not None else [_comment()]
    return {
        "id": tid, "isResolved": resolved, "isOutdated": outdated,
        "comments": {"totalCount": total if total is not None else len(nodes),
                     "nodes": nodes},
    }


class _Gh:
    """Fake GraphQL endpoint recording replies/resolves."""

    def __init__(self, threads, *, resolve_error=None, board=None):
        self.threads = threads
        self.replies: list[tuple[str, str]] = []
        self.resolved: list[str] = []
        self.resolve_error = resolve_error
        self.board = board
        self.edited: list[tuple[str, str]] = []
        self.minimized: list[str] = []

    def post(self, url, json=None, headers=None, timeout=None):
        q, v = json["query"], json["variables"]
        if "reviewThreads" in q:
            data = {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": self.threads}}}}
        elif "addPullRequestReviewThreadReply" in q:
            self.replies.append((v["thread"], v["body"]))
            data = {"addPullRequestReviewThreadReply": {"comment": {"id": "x"}}}
        elif "resolveReviewThread" in q:
            if self.resolve_error:
                return _Resp({"errors": [{"message": self.resolve_error}]})
            self.resolved.append(v["thread"])
            for t in self.threads:
                if t.get("id") == v["thread"]:
                    t["isResolved"] = True
            data = {"resolveReviewThread": {"thread": {"isResolved": True}}}
        elif "updatePullRequestReviewComment" in q:
            self.edited.append((v["comment"], v["body"]))
            data = {"updatePullRequestReviewComment": {
                "pullRequestReviewComment": {"id": v["comment"]}}}
        elif "minimizeComment" in q:
            self.minimized.append(v["subject"])
            for t in self.threads:
                for c in (t.get("comments") or {}).get("nodes") or []:
                    if c.get("id") == v["subject"]:
                        c["isMinimized"] = True
            data = {"minimizeComment": {"minimizedComment": {
                "isMinimized": True, "minimizedReason": "outdated"}}}
        else:  # pragma: no cover
            raise AssertionError(q)
        return _Resp({"data": data})

    def get(self, url, headers=None, timeout=None, params=None):
        if "/compare/" in url:
            return _Resp({"status": "ahead", "files": [
                {"filename": "a.py", "patch": "@@ -10 +10 @@\n-old\n+new"},
            ]})
        if self.board is not None and "/comments" in url:
            return _Resp([{"id": 42, "body": self.board}])
        return _Resp([])

    def patch(self, url, json=None, headers=None, timeout=None):
        if self.board is not None and "/comments" in url and json and "body" in json:
            self.board = json["body"]
        return _Resp({})


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _reply(author="alice", body=f"Fixed in {HEAD[:7]}", db_id=2):
    return {
        "databaseId": db_id, "author": {"login": author}, "body": body,
        "path": "a.py", "line": None, "originalLine": 10,
        "originalCommit": {"oid": "c0ffee"},
    }


@pytest.fixture
def run(monkeypatch):
    def _run(gh, findings=(), pr_author=None):
        monkeypatch.setattr(tr.httpx, "post", gh.post)
        monkeypatch.setattr(bc.httpx, "get", gh.get)
        monkeypatch.setattr(bc.httpx, "patch", gh.patch)
        monkeypatch.setattr(
            tr, "with_install_token_retry", lambda iid, fn, **_: fn("tok"),
        )
        return tr.resolve_fixed_threads(
            1, "o", "r", 5, head_sha=HEAD, findings=tuple(findings),
            pr_author=pr_author,
        )
    return _run


def test_fixed_thread_resolves_without_reply_comment(run):
    """A pass whose findings no longer include a thread's finding resolves
    that thread and posts no reply comment."""
    gh = _Gh([_thread()])
    assert run(gh) == 1
    assert gh.resolved == ["T1"]
    assert gh.replies == []


def test_refused_resolve_edits_root_comment_and_collapses_without_reply(run):
    """When the resolve call is refused, the root comment is edited to start
    with 'Fixed in <sha>' and collapsed, and no reply is posted."""
    gh = _GhForbiddenResolve([_with_node_id(_thread())])
    assert run(gh) == 0
    assert gh.resolved == []
    assert gh.replies == []
    assert gh.minimized == ["C1"]
    assert len(gh.edited) == 1
    assert gh.edited[0][0] == "C1"
    assert gh.edited[0][1].startswith(f"Fixed in {HEAD[:7]}")


def test_board_lists_closed_thread_with_fixing_sha_and_is_idempotent(run):
    """The board lists the closed thread with the fixing sha, and running
    the same pass twice changes nothing and adds no line twice."""
    initial_board = (
        "<!-- grug-board -->\n"
        "### Grug review.\n"
        "<!-- /grug-header -->\n\n"
        "<!-- grug-sec:elder -->\n"
        "**Required fixes**\n"
        "<!-- /grug-sec:elder -->"
    )
    gh = _Gh([_thread()], board=initial_board)
    assert run(gh) == 1
    assert gh.resolved == ["T1"]
    assert gh.board is not None
    assert f"Fixed in {HEAD[:7]}" in gh.board
    assert "T1" in gh.board
    first_pass_board = gh.board

    # Second pass: touches nothing twice and adds no line twice.
    assert run(gh) == 0
    assert gh.board == first_pass_board
    assert gh.board.count(f"Fixed in {HEAD[:7]}") == 1
    assert gh.board.count("T1") == 1



def test_changed_but_reraised_nearby_stays_open(run):
    gh = _Gh([_thread()])
    assert run(gh, [_finding(line=12)]) == 0
    assert gh.resolved == [] and gh.replies == []


def test_same_file_other_rule_does_not_count_as_reraise(run):
    gh = _Gh([_thread()])
    assert run(gh, [_finding(rule="other-rule")]) == 1


def test_same_rule_far_away_does_not_count_as_reraise(run):
    gh = _Gh([_thread()])
    assert run(gh, [_finding(line=500)]) == 1


def test_untouched_code_stays_open(run):
    gh = _Gh([_thread(outdated=False)])
    assert run(gh) == 0
    assert gh.resolved == [] and gh.replies == []


def test_fixed_reply_resolves_an_unchanged_anchor_on_a_new_head(run):
    gh = _Gh([_thread(outdated=False, comments=[
        _comment(), _reply(author="pr-author"),
    ])])
    assert run(gh, pr_author="pr-author") == 1
    assert gh.resolved == ["T1"]


def test_same_head_never_resolves_a_thread_even_after_a_fix_reply(run):
    gh = _Gh([_thread(comments=[
        _comment(oid=HEAD), _reply(author="pr-author"),
    ])])
    assert run(gh, pr_author="pr-author") == 0
    assert gh.resolved == []


def test_reported_again_stays_open_even_after_a_fix_reply(run):
    gh = _Gh([_thread(outdated=False, comments=[
        _comment(), _reply(author="pr-author"),
    ])])
    assert run(gh, [_finding()], pr_author="pr-author") == 0
    assert gh.resolved == []


def test_human_thread_with_a_fix_reply_stays_open(run):
    gh = _Gh([_thread(comments=[
        _comment(author="human-reviewer"), _reply(author="pr-author"),
    ])])
    assert run(gh, pr_author="pr-author") == 0
    assert gh.resolved == []


def test_already_resolved_is_skipped(run):
    gh = _Gh([_thread(resolved=True)])
    assert run(gh) == 0 and gh.replies == []


def test_human_thread_never_resolved(run):
    gh = _Gh([_thread(comments=[_comment(author="alice")])])
    assert run(gh) == 0
    assert gh.resolved == [] and gh.replies == []


def test_thread_without_grug_marker_never_resolved(run):
    gh = _Gh([_thread(comments=[_comment(rule=None)])])
    assert run(gh) == 0 and gh.resolved == []


def test_human_reply_in_grug_thread_blocks_resolution(run):
    gh = _Gh([_thread(comments=[_comment(), _comment(author="alice", db_id=2)])])
    assert run(gh) == 0
    assert gh.resolved == [] and gh.replies == []


def test_grug_own_followup_reply_does_not_block(run):
    gh = _Gh([_thread(comments=[_comment(), _comment(db_id=2)])])
    assert run(gh) == 1


def test_author_fixed_in_reply_does_not_block_resolution(run):
    """When the PR author has already replied 'Fixed in <sha>', Elder can
    still resolve the thread without posting a second reply."""
    gh = _Gh([_thread(comments=[_comment(), _reply(author="alice")])])
    assert run(gh, pr_author="alice") == 1
    assert gh.resolved == ["T1"]
    assert gh.replies == []


def test_non_author_fixed_in_reply_blocks_resolution(run):
    """A non-author 'Fixed in' reply is treated as a person disagreeing."""
    gh = _Gh([_thread(comments=[_comment(), _reply(author="bob")])])
    assert run(gh, pr_author="alice") == 0
    assert gh.resolved == [] and gh.replies == []


def test_author_disagreeing_reply_blocks_resolution(run):
    """A reply from the PR author that does not start with 'Fixed in' keeps
    the thread open - the author may be pushing back."""
    gh = _Gh([_thread(comments=[_comment(), _reply(author="alice", body="I disagree")])])
    assert run(gh, pr_author="alice") == 0
    assert gh.resolved == [] and gh.replies == []


def test_deleted_account_fixed_in_reply_blocks_resolution_without_author(run):
    """A deleted account's comment has no login. With no PR author known it
    must not pass as the author's reply (None == None)."""
    ghost = _reply()
    ghost["author"] = None
    gh = _Gh([_thread(comments=[_comment(), ghost])])
    assert run(gh) == 0
    assert gh.resolved == [] and gh.replies == []


def test_author_fixed_in_reply_is_not_answered_twice(run):
    """The author's own "Fixed in" counts as the answer: Elder resolves the
    thread without adding its own reply on top."""
    gh = _Gh([_thread(comments=[_comment(), _reply(author="alice", body=f"fixed in {HEAD[:7]}: done")])])
    assert run(gh, pr_author="alice") == 1
    assert gh.resolved == ["T1"] and gh.replies == []


def test_author_fixed_in_reply_for_old_head_is_resolved_without_reply(run):
    gh = _Gh([_thread(comments=[_comment(), _reply(author="alice", body="Fixed in 1234567: done")])])
    assert run(gh, pr_author="alice") == 1
    assert gh.resolved == ["T1"]
    assert gh.replies == []


def test_author_reply_with_null_body_blocks_resolution_without_raising(run):
    """GitHub may send a null comment body. The author's reply then is not
    a "Fixed in" and keeps the thread open, with no crash on `.lower()`."""
    gh = _Gh([_thread(comments=[_comment(), _reply(author="alice", body=None)])])
    assert run(gh, pr_author="alice") == 0
    assert gh.resolved == [] and gh.replies == []


def test_truncated_comment_list_is_treated_as_touched(run):
    gh = _Gh([_thread(total=40)])
    assert run(gh) == 0 and gh.resolved == []


def test_gone_original_commit_is_skipped(run):
    gh = _Gh([_thread(comments=[_comment(oid=None)])])
    assert run(gh) == 0 and gh.resolved == []


def test_bot_suffix_login_also_matches(run):
    gh = _Gh([_thread(comments=[_comment(author="grug-tribe[bot]")])])
    assert run(gh) == 1


def test_resolve_failure_is_logged_with_kind_and_never_raises(run, caplog):
    gh = _Gh([_thread(), _thread(tid="T2")], resolve_error="boom")
    with caplog.at_level("WARNING"):
        assert run(gh) == 0
    kinds = [getattr(r, "kind", None) for r in caplog.records
             if r.getMessage() == "elder_thread_resolve_failed"]
    assert kinds == ["GraphQLError", "GraphQLError"]  # second thread still tried


def test_list_failure_never_raises(monkeypatch, caplog):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(tr.httpx, "post", boom)
    monkeypatch.setattr(tr, "with_install_token_retry", lambda iid, fn, **_: fn("t"))
    with caplog.at_level("WARNING"):
        assert tr.resolve_fixed_threads(
            1, "o", "r", 5, head_sha=HEAD, findings=(),
        ) == 0
    assert any(getattr(r, "kind", None) == "ConnectError" for r in caplog.records)


def test_a_thread_already_answered_fixed_is_resolved_without_a_second_reply(run):
    """If an earlier pass posted "Fixed in" but its resolve call failed, the
    thread is still wholly Elder's and outdated. The next pass must resolve
    it without stacking a second "Fixed in" reply."""
    earlier = _comment(rule=None, db_id=2)
    earlier["body"] = f"Fixed in {HEAD[:7]}: the flagged code changed and this review does not raise it again."
    gh = _Gh([_thread(comments=[_comment(), earlier])])
    assert run(gh) == 1
    assert gh.replies == []
    assert gh.resolved == ["T1"]


class _GhForbiddenResolve(_Gh):
    """GitHub's live answer for an app without permission to resolve:
    `FORBIDDEN: Resource not accessible by integration` (2026-10-05)."""

    def __init__(self, threads):
        super().__init__(threads)
        self.minimized: list[str] = []

    def post(self, url, json=None, headers=None, timeout=None):
        q, v = json["query"], json["variables"]
        if "resolveReviewThread" in q:
            return _Resp({"errors": [{"type": "FORBIDDEN",
                                      "message": "Resource not accessible by integration"}]})
        if "minimizeComment" in q:
            self.minimized.append(v["subject"])
            return _Resp({"data": {"minimizeComment": {"minimizedComment": {
                "isMinimized": True, "minimizedReason": "outdated"}}}})
        return super().post(url, json=json, headers=headers, timeout=timeout)


def _with_node_id(thread, node_id="C1", minimized=False):
    thread["comments"]["nodes"][0]["id"] = node_id
    thread["comments"]["nodes"][0]["isMinimized"] = minimized
    return thread


def test_forbidden_resolve_falls_back_to_collapsing_the_comment(run):
    """The app cannot resolve threads without broader permission, but it can
    collapse its own comment as outdated. That is the fallback."""
    gh = _GhForbiddenResolve([_with_node_id(_thread())])
    assert run(gh) == 0
    assert gh.replies == []
    assert gh.resolved == []
    assert gh.minimized == ["C1"]


def test_an_already_collapsed_comment_is_left_alone(run):
    """Once collapsed, later pushes must not reply or collapse again."""
    gh = _GhForbiddenResolve([_with_node_id(_thread(), minimized=True)])
    assert run(gh) == 0
    assert gh.replies == [] and gh.minimized == []


def test_structured_log_carries_resolution_counts(run, caplog):
    """Every pass emits one line with resolved, collapsed, and skip counts."""
    gh = _Gh([
        _thread(),
        _thread(tid="T2", comments=[_comment(), _reply(author="alice")]),
        _thread(tid="T3", comments=[_comment(), _comment(author="bob", rule=None, db_id=2)]),
        _thread(tid="T4", comments=[_comment(), _reply(author="alice", body="I disagree")]),
    ])
    with caplog.at_level("INFO"):
        assert run(gh, pr_author="alice") == 2
    log_records = [r for r in caplog.records if r.getMessage() == "elder_threads_resolved"]
    assert len(log_records) == 1
    extra = log_records[0].__dict__
    assert extra["resolved"] == 2
    assert extra["collapsed"] == 0
    assert extra["skipped_person"] == 2
    assert extra["skipped_reraised"] == 0
    assert extra["candidates"] == 2


def test_rewritten_finding_names_reply_that_settles_it():
    """#2297 requires the resolved chip to identify the reply, not a bare resolve."""
    from personas.code_reviewer import living_review as lr

    root = _comment()
    reply = _reply(author="pr-author", db_id=2)
    thread = _thread(resolved=True, outdated=False, comments=[root, reply])
    [edit] = lr.plan([thread], {}, None)
    assert "Resolved" in edit.body
    assert "reply" in edit.body.lower()
    assert "comment ID 2" in edit.body.partition(lr.ORIGINAL_MARK)[0]


def test_rewritten_finding_names_changed_anchor_that_settles_it():
    """#2297: the Addressed chip identifies the original changed line and fixing head."""
    from personas.code_reviewer import living_review as lr

    [edit] = lr.plan([_thread()], {}, lr.ReviewEvidence(HEAD, ()))
    chip = edit.body.partition(lr.ORIGINAL_MARK)[0]
    assert f"Addressed in {HEAD[:7]}" in chip
    assert "`a.py:10`" in chip



@pytest.mark.parametrize("removed,expected", [({30}, False), ({10}, True), ({10, 20}, True)])
def test_grouped_outdated_thread_requires_evidence_for_any_line(monkeypatch, removed, expected):
    """The ticket says any changed flagged line is evidence; lines 10 and 20 are flagged."""
    from personas.code_reviewer.dedup import lines_marker

    root = _comment()
    root["body"] += "\n" + lines_marker((10, 20))
    thread = _thread(comments=[root])
    monkeypatch.setattr(tr, "with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr(tr, "_compare_removed_lines", lambda *args: {"a.py": removed})
    [listed] = tr.verify_outdated_threads(1, "o", "r", HEAD, [thread])
    assert listed["isOutdated"] is expected


def test_compare_failure_leaves_anchor_unverified(monkeypatch):
    """#2297: an unread comparison supplies no evidence that code changed."""
    def failed(*args):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(tr, "with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr(tr, "_compare_removed_lines", failed)
    [listed] = tr.verify_outdated_threads(1, "o", "r", HEAD, [_thread()])
    assert not listed["isOutdated"]


@pytest.mark.parametrize("old,new,expected", [
    ("before", "after", True),
    ("same", "same", False),
    (None, "after", False),
])
def test_diverged_compare_checks_original_and_head_blobs(monkeypatch, old, new, expected):
    """Ticket #2297: a rebase must change the flagged line; absent history stays open."""
    monkeypatch.setattr(tr, "with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr(tr.httpx, "get", lambda *a, **kw: _Resp({"status": "diverged"}))
    blobs = {"c0ffee": old, HEAD: new}
    reads = []

    def fetch(token, owner, repo, paths, ref):
        reads.append((paths, ref))
        text = blobs[ref]
        return {"a.py": "\n".join([f"context {i}" for i in range(9)] + [text])} if text is not None else {}

    monkeypatch.setattr(tr.review_publish, "fetch_file_contents", fetch)
    [listed] = tr.verify_outdated_threads(1, "o", "r", HEAD, [_thread()])
    assert listed["isOutdated"] is expected
    assert reads == [(("a.py",), "c0ffee"), (("a.py",), HEAD)]
