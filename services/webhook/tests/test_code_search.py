"""Code search waits out GitHub's limit once, for both callers.

The limit is 10 requests a minute for an installation, and the refusal names
its reset. Without the wait a review lost its neighbour files, and the same
review with them kept no cohort of the one without."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from personas.code_reviewer import code_search, cross_file, removed_files

NOW = 1_800_000_000.0


class GitHub:
    """GitHub behind `httpx.get`, with a clock that only sleeping moves.
    `answers` are the code-search answers in turn; the last one repeats."""

    def __init__(self, monkeypatch, *answers: httpx.Response) -> None:
        self.answers, self.searched, self.slept, self.mono = list(answers), [], [], 0.0
        self._lock = threading.Lock()
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx.Client, "get", lambda _self, url, **kw: self.get(url, **kw))
        monkeypatch.setattr(code_search.time, "sleep", self.sleep)
        monkeypatch.setattr(code_search.time, "time", lambda: NOW + sum(self.slept))
        monkeypatch.setattr(code_search.time, "monotonic", lambda: self.mono)

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.slept.append(seconds)
            self.mono += seconds

    def get(self, url, *, params=None, **_kw) -> httpx.Response:
        if "/search/code" not in url:
            return _answer(200, text="def caller():\n    fetch_user(1)\n")
        with self._lock:
            self.searched.append(params["q"])
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def _answer(status: int, **kw) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", "https://api.github.com/x"), **kw)


def _hits(*paths: str) -> httpx.Response:
    return _answer(200, json={"total_count": len(paths), "items": [{"path": p} for p in paths]})


def _limited(seconds: float) -> httpx.Response:
    return _answer(403, headers={
        "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW + seconds)),
    })


def _context(*symbols: str) -> dict[str, str]:
    return cross_file.fetch_cross_file_context(
        "t", "o", "r", symbols, head_sha="abc", exclude_paths=frozenset(),
    )


def test_a_review_that_meets_the_limit_still_gets_its_neighbour_files(monkeypatch):
    """The wait is longer than the step's own 8 seconds and not counted."""
    github = GitHub(monkeypatch, _limited(42), _hits("src/caller.py"))

    assert list(_context("fetch_user")) == ["src/caller.py"]
    assert github.slept == [43.0]
    assert github.searched == ['"fetch_user" repo:o/r'] * 2


def test_the_limit_is_waited_out_once_for_one_review(monkeypatch):
    monkeypatch.setattr(cross_file, "_SEARCH_MAX_WORKERS", 1)
    github = GitHub(monkeypatch, _limited(5), _hits("src/caller.py"), _limited(50))

    assert list(_context("fetch_user", "other", "third")) == ["src/caller.py"]
    assert github.slept == [6.0]
    assert len(github.searched) == 3, "the second refusal ends the search"


@pytest.mark.parametrize(("refusal", "slept"), [
    (_answer(429, headers={"Retry-After": "7"}), [8.0]),
    (_limited(60), [60.0]),
    (_limited(-3), [1.0]),
    (_limited(61), []),
    (_answer(429, headers={"Retry-After": "3600"}), []),
    (_answer(403), []),
    (_answer(403, headers={"X-RateLimit-Remaining": "4", "X-RateLimit-Reset": str(int(NOW + 9))}), []),
    (_answer(500), []),
], ids=[
    "retry-after", "a-whole-window", "already-over", "over-a-window", "an-hour",
    "no-permission", "budget-left", "server-error",
])
def test_only_a_limit_that_ends_within_a_minute_is_waited_out(monkeypatch, refusal, slept):
    github = GitHub(monkeypatch, refusal, _hits("src/caller.py"))

    assert bool(_context("fetch_user")) is bool(slept)
    assert github.slept == slept


def test_the_search_for_removed_files_waits_the_same_way(monkeypatch):
    github = GitHub(monkeypatch, _limited(20), _hits("docs/a.md"))

    assert removed_files.find_referrer_candidates("t", "o", "r", ("scripts/x.py",)) == ("docs/a.md",)
    assert github.slept == [21.0]


def test_a_limit_that_stays_leaves_the_removed_file_check_incomplete(monkeypatch):
    github = GitHub(monkeypatch, _limited(20), _limited(50))

    with pytest.raises(removed_files.RemovedReferenceCheckIncomplete):
        removed_files.find_referrer_candidates("t", "o", "r", ("scripts/x.py",))
    assert github.slept == [21.0]


def _limited_until_waited(monkeypatch, limited_from: int, *, workers: int = 4):
    """GitHub refuses from search number `limited_from` on until somebody has slept."""
    lock, seen, slept = threading.Lock(), [], []
    all_entered = threading.Event()

    def get(url, **kwargs):
        with lock:
            seen.append(kwargs["params"]["q"])
            limited = not slept and len(seen) >= limited_from
            if len(seen) >= workers:
                all_entered.set()
        request = httpx.Request("GET", url)
        if limited:
            return httpx.Response(429, headers={"retry-after": "5"}, request=request)
        return httpx.Response(200, json={"items": []}, request=request)

    def sleep(seconds):
        all_entered.wait(timeout=5.0)
        slept.append(seconds)

    monkeypatch.setattr(code_search.httpx, "get", get)
    monkeypatch.setattr(code_search.time, "sleep", sleep)
    return seen, slept


@pytest.mark.parametrize("limited_from", [1, 3])
def test_searches_side_by_side_share_the_one_wait(monkeypatch, limited_from):
    """All of them find their files, and the limit is waited out once, not once each."""
    seen, slept = _limited_until_waited(monkeypatch, limited_from)
    search = code_search.CodeSearch("t", "o", "r", per_page=5)
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(lambda n: search.search(f"name_{n}", timeout=5), range(4)))
    assert [a.status_code for a in answers] == [200] * 4
    assert slept == [6.0]
    assert search.waited == 6.0
    assert len(seen) == 4 + (4 - limited_from + 1)


def test_a_search_sent_after_the_wait_is_not_waited_for_again(monkeypatch):
    slept = []
    refuse = lambda url, **_kw: httpx.Response(429, headers={"retry-after": "5"}, request=httpx.Request("GET", url))
    monkeypatch.setattr(code_search.httpx, "get", refuse)
    monkeypatch.setattr(code_search.time, "sleep", slept.append)
    search = code_search.CodeSearch("t", "o", "r", per_page=5)
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            search.search("name", timeout=5)
    assert slept == [6.0]
