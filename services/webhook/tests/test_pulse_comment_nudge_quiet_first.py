"""Failing-first test for which pull requests the comment nudge reads.

grug#657, comment of 2026-12-25. The listing of open pull requests gives the
newest ones first by default. The nudge reads one page of twenty, so on a
repository with more open pull requests the quiet ones, the ones this pass
is for, were never reached.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from personas.pulse.comment_nudge import (
    _MAX_PRS_PER_REPO,
    _STALE_HOURS,
    run_comment_nudge_for_install,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(hours=_STALE_HOURS + 5)).isoformat()
QUIET = (NOW - timedelta(days=10)).isoformat()
TOUCHED = (NOW - timedelta(hours=1)).isoformat()


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


class _ListingGH:
    """Open pull requests as the listing serves them: sorted by the field the
    request names and cut to the page it asks for. The quietest three hold one
    stale inline thread each."""

    def __init__(self, count: int):
        self.prs = [
            {
                "number": number,
                "title": "a change",
                "user": {"login": "author"},
                "created_at": (NOW - timedelta(days=30 - number)).isoformat(),
                "updated_at": QUIET if number <= 3 else TOUCHED,
            }
            for number in range(1, count + 1)
        ]
        self.listing_params: dict[str, object] = {}
        self.nudged: list[int] = []

    def get(self, url, headers=None, params=None, timeout=None):
        if url.endswith("/pulls"):
            self.listing_params = dict(params or {})
            # Source: the listing's documented order: by the time it was created,
            # newest first, unless the request names another sort.
            sort = str(self.listing_params.get("sort") or "created")
            newest_first = str(self.listing_params.get("direction") or "desc") == "desc"
            rows = sorted(self.prs, key=lambda pr: pr[sort + "_at"], reverse=newest_first)
            per_page = int(self.listing_params.get("per_page") or 30)
            return _Resp(rows[:per_page])
        if "/pulls/" in url and url.endswith("/comments"):
            number = int(url.split("/pulls/")[1].split("/")[0])
            if number <= 3:
                return _Resp(
                    [
                        {
                            "id": 1000 + number,
                            "body": "Please explain this line",
                            "created_at": OLD,
                            "user": {"login": "grug-tribe[bot]"},
                            "in_reply_to_id": None,
                        }
                    ]
                )
        return _Resp([])

    def post(self, url, headers=None, json=None, timeout=None):
        self.nudged.append(int(url.split("/pulls/")[1].split("/")[0]))
        return _Resp({"id": 1})


def test_the_quietest_pull_requests_are_nudged_on_a_repository_with_more_than_one_page():
    # Source: the reading on grug#657 (2026-12-25): with more open pull requests
    # than one page the quiet ones were never reached. The listing is asked
    # for the least recently updated first; one page holds _MAX_PRS_PER_REPO.
    gh = _ListingGH(_MAX_PRS_PER_REPO + 5)
    repos = [{"id": 1, "full_name": "o/r"}]
    posted = run_comment_nudge_for_install("tok", 1, repos, http_client=gh, now=NOW)
    assert posted == 3
    assert gh.nudged == [1, 2, 3]
    assert gh.listing_params["sort"] == "updated"
    assert gh.listing_params["direction"] == "asc"
