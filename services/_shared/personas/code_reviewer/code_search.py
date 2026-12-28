"""One way to ask GitHub's code search, which waits out its limit once.

Code search has a limit of its own: 10 requests a minute for an App
installation, shared by every review of that installation. A review asks up to
five times, so three reviews in one minute meet the limit. The refusal names
the moment the limit resets. A review that gave up there ran without its
neighbour files, and, because those files are part of what a kept cohort is
keyed by (`cohort_resume`), a later pass that did get them kept nothing.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import httpx

from github_app_auth import primary_rate_limit_reset_epoch
from retry_after import parse_retry_after

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.code_search")

# The limit's window is a minute, so a longer wait is some other refusal.
MAX_WAIT_SECONDS = 60.0


def _named_wait(resp: httpx.Response) -> float | None:
    """Seconds until the moment a rate-limit refusal names, or None when the
    response is no such refusal or names none. A plain 403 is never waited on."""
    if resp.status_code not in (403, 429):
        return None
    seconds = parse_retry_after(resp.headers.get("Retry-After"))
    if seconds is not None:
        return max(float(seconds), 0.0)
    reset = primary_rate_limit_reset_epoch(resp)
    return max(reset - time.time(), 0.0) if reset else None


class CodeSearch:
    """The code searches of one review step. The first refusal for the limit
    is waited out and asked again; a second one is raised like any error.
    Searches that run side by side share that one wait: each one refused before
    it is over sits it out and asks again.
    `waited` is the time spent, so a caller can keep it out of its budget."""

    def __init__(
        self,
        install_token: str,
        owner: str,
        repo: str,
        *,
        per_page: int,
        client: httpx.Client | None = None,
    ) -> None:
        self._token, self._repo, self._per_page = install_token, f"{owner}/{repo}", per_page
        self._client = client
        self._lock = threading.Lock()
        self._wait_lock = threading.Lock()
        self._waited = 0.0
        self._wait_over = False

    @property
    def waited(self) -> float:
        with self._lock:
            return self._waited

    def _get(self, term: str, timeout: float) -> httpx.Response:
        getter = self._client.get if self._client is not None else httpx.get
        return getter(
            "https://api.github.com/search/code",
            params={"q": f'"{term}" repo:{self._repo}', "per_page": self._per_page},
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=timeout,
        )

    def search(self, term: str, *, timeout: float) -> httpx.Response:
        """The answer for the quoted `term`. Raises what httpx raises."""
        sent_before_wait_ended = not self._wait_over
        resp = self._get(term, timeout)
        named = _named_wait(resp)
        if sent_before_wait_ended and named is not None and named <= MAX_WAIT_SECONDS:
            self._wait_once(named)
            resp = self._get(term, timeout)
        resp.raise_for_status()
        return resp

    def _wait_once(self, named: float) -> None:
        """Sleep out the limit, or hold until the search that already does has done so."""
        with self._wait_lock:
            if self._wait_over:
                return
            # One second more: the stamp has whole seconds.
            wait = min(named + 1.0, MAX_WAIT_SECONDS)
            log.info("code_search_limit_waited", extra={"repo": self._repo, "seconds": round(wait, 1)})
            time.sleep(wait)
            with self._lock:
                self._waited += wait
            self._wait_over = True
