"""Failing-first tests for one nudge per thread (grug#657, comment of 2026-12-25).

A nudge for a review body or an issue comment is posted as a new issue
comment. On the next run that comment is the root body of another thread,
never a reply of the thread it answered, so the search for an earlier nudge
must read every comment on the pull request.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

from personas.pulse.comment_nudge import (
    _MARKER_PREFIX,
    _STALE_HOURS,
    find_stale_threads,
    run_comment_nudge_for_install,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(hours=_STALE_HOURS + 5)).isoformat()
RECENT = (NOW - timedelta(minutes=15)).isoformat()


def _issue_thread(root_id, body, created):
    return {
        "root_id": root_id,
        "root_body": body,
        "root_created": created,
        "root_author": "grug-tribe[bot]",
        "pr_author": "author",
        "replies": [],
        "kind": "issue",
        "pr_number": 5,
    }


def _nudge_body(root_id):
    # Source: _nudge_body ends every nudge with its marker, built from the
    # answered thread's root id.
    return "Grug nudge - this thread\n\n" + _MARKER_PREFIX.format(comment_id=root_id)


def test_an_issue_thread_nudged_as_a_comment_is_not_stale_again():
    threads = [
        _issue_thread(501, "Please update the docs", OLD),
        _issue_thread(777, _nudge_body(501), RECENT),
    ]
    assert find_stale_threads(threads, now=NOW) == []


def test_a_marker_for_another_thread_does_not_hide_a_stale_thread():
    threads = [
        _issue_thread(501, "Please update the docs", OLD),
        _issue_thread(777, _nudge_body(502), RECENT),
    ]
    out = find_stale_threads(threads, now=NOW)
    assert [t["root_id"] for t in out] == [501]


def test_an_old_nudge_comment_is_never_nudged_itself():
    threads = [_issue_thread(777, _nudge_body(777), OLD)]
    assert find_stale_threads(threads, now=NOW) == []


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


class _FakeGH:
    """The comment surfaces of one pull request. A posted nudge becomes an
    issue comment that the next run reads back."""

    def __init__(self):
        self.posts = []
        self.issue_comments = [
            {
                "id": 501,
                "body": "Please update the docs",
                "created_at": OLD,
                "user": {"login": "grug-tribe[bot]"},
            }
        ]

    def get(self, url, headers=None, params=None, timeout=None):
        if url.endswith("/pulls"):
            return _Resp([{"number": 5, "title": "t", "user": {"login": "author"}}])
        if "/issues/5/comments" in url:
            return _Resp(list(self.issue_comments))
        return _Resp([])

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        comment_id = 900 + len(self.posts)
        self.issue_comments.append(
            {
                "id": comment_id,
                "body": json["body"],
                "created_at": RECENT,
                "user": {"login": "grug-tribe[bot]"},
            }
        )
        return _Resp({"id": comment_id})


def test_two_runs_post_one_nudge_for_an_issue_comment():
    # Source: the reading on grug#657 (2026-12-25) found a new nudge at every
    # run on one item; the rule of the persona is one suggested-fix reply
    # per thread.
    gh = _FakeGH()

    def run():
        repos = [{"id": 1, "full_name": "o/r"}]
        return run_comment_nudge_for_install("tok", 1, repos, http_client=gh, now=NOW)

    assert [run(), run()] == [1, 0]
    assert len(gh.posts) == 1


class _PagedGH(_FakeGH):
    """The issue comments as the listing serves them: oldest first, by page."""

    def get(self, url, headers=None, params=None, timeout=None):
        if "/issues/5/comments" in url:
            params = params or {}
            per_page = int(params.get("per_page", 30))
            first = (int(params.get("page", 1)) - 1) * per_page
            return _Resp(self.issue_comments[first:first + per_page])
        return _FakeGH.get(self, url, headers=headers, params=params, timeout=timeout)


def test_two_runs_post_one_nudge_past_one_page_of_issue_comments():
    # Source: the pre-review of 2026-12-28 on grug#657 at d93a402: the listing
    # gives its first page only, and the first nudge is the newest comment,
    # so it lands past that page; the rule stays one nudge per thread.
    gh = _PagedGH()
    for number in range(502, 601):
        gh.issue_comments.append(
            {
                "id": number,
                "body": "an ordinary remark",
                "created_at": RECENT,
                "user": {"login": "someone-else"},
            }
        )
    assert len(gh.issue_comments) == 100

    def run():
        repos = [{"id": 1, "full_name": "o/r"}]
        return run_comment_nudge_for_install("tok", 1, repos, http_client=gh, now=NOW)

    assert [run(), run()] == [1, 0]
    assert len(gh.posts) == 1


class _UnreadListingGH(_PagedGH):
    """One stale review body beside the old issue comment, and a listing
    that fails from the moment `listing_fails` is set."""

    listing_fails = False

    def get(self, url, headers=None, params=None, timeout=None):
        if "/pulls/5/reviews" in url:
            return _Resp(
                [
                    {
                        "id": 61,
                        "body": "Please explain this line",
                        "submitted_at": OLD,
                        "user": {"login": "grug-tribe[bot]"},
                    }
                ]
            )
        if "/issues/5/comments" in url and self.listing_fails:
            raise httpx.ConnectError("the listing did not answer")
        return _PagedGH.get(self, url, headers=headers, params=params, timeout=timeout)


def _runs(gh):
    repos = [{"id": 1, "full_name": "o/r"}]

    def run():
        return run_comment_nudge_for_install("tok", 1, repos, http_client=gh, now=NOW)

    return run


def test_two_runs_post_one_nudge_each_when_the_listing_fails_in_the_second_run():
    # Source: the reading of 2026-12-28 on grug#657 at adf33f91 (merge-1,
    # 04:19Z): the marker of a nudge for a review body or an issue comment
    # stands only in the issue comments, so when their listing fails none of
    # those threads is nudged in that run. The first run finds two stale
    # threads and posts one nudge for each.
    gh = _UnreadListingGH()
    run = _runs(gh)
    assert run() == 2
    gh.listing_fails = True
    assert run() == 0
    assert len(gh.posts) == 2


def test_two_runs_post_no_nudge_when_comments_pass_the_page_cap():
    # Source: the same reading: past the page cap the newest comments, where
    # a marker stands, are not read, so no review body or issue comment is
    # nudged in either run. The rule of the persona is five pages of one
    # hundred; here the old root stands behind five full pages.
    gh = _UnreadListingGH()
    for number in range(502, 1003):
        gh.issue_comments.append(
            {
                "id": number,
                "body": "an ordinary remark",
                "created_at": RECENT,
                "user": {"login": "someone-else"},
            }
        )
    assert len(gh.issue_comments) == 502
    run = _runs(gh)
    assert [run(), run()] == [0, 0]
    assert gh.posts == []
