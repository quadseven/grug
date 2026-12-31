"""Guard's weekly reports refresh the open report, however many entries were opened after it.

Oracle: the rule both reports state themselves, one open report per repository that is
refreshed and never doubled, and GitHub's list endpoint, which gives newest first, counts
pull requests as issues and holds at most 100 entries a page.
"""
import httpx
import pytest

from personas.guard import dep_watch, hygiene_watch, report_issue

WATCHES = [dep_watch, hygiene_watch]


def _repo_with(monkeypatch, entries):
    """Serve `entries`, newest first, the way GitHub pages them; returns the pages asked for."""
    asked = []

    def get(url, params=None, **_kw):
        page, size = params.get("page", 1), min(params["per_page"], 100)
        asked.append(page)
        return httpx.Response(
            200, json=entries[(page - 1) * size: page * size], request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(report_issue.httpx, "get", get)
    return asked


def _newer(count):
    return [{"number": 1000 - i, "body": "someone else's"} for i in range(count)]


@pytest.mark.parametrize("watch", WATCHES)
def test_a_report_behind_many_newer_entries_is_found(monkeypatch, watch):
    _repo_with(monkeypatch, [*_newer(130), {"number": 7, "body": f"rows\n{watch._REPORT_MARKER}"}])
    assert watch._existing_report("tok", "o", "r") == 7


@pytest.mark.parametrize("watch", WATCHES)
def test_a_pull_request_that_quotes_the_marker_is_not_the_report(monkeypatch, watch):
    quoting = {"number": 9, "body": watch._REPORT_MARKER, "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/9"}}
    _repo_with(monkeypatch, [quoting, *_newer(3)])
    assert watch._existing_report("tok", "o", "r") is None


def test_a_full_last_page_ends_at_the_empty_one(monkeypatch):
    asked = _repo_with(monkeypatch, _newer(100))
    assert dep_watch._existing_report("tok", "o", "r") is None
    assert asked == [1, 2]


@pytest.mark.parametrize("watch", WATCHES)
def test_a_list_too_long_to_read_is_a_failure_and_not_a_missing_report(monkeypatch, watch):
    """`None` would file a second report; both runs count a ValueError as a failed repository."""
    monkeypatch.setattr(report_issue, "_MAX_PAGES", 2)
    _repo_with(monkeypatch, _newer(300))
    with pytest.raises(ValueError, match="o/r"):
        watch._existing_report("tok", "o", "r")
