"""Operator alert for an unusable LLM backend (grug#818, grug#2301).

`llm_backend_unusable` is logged when a backend answers with a status that
means a bad key, an unpaid bill or a removed model. Nothing consumed that log
line once the hosted monitor it fed was turned off, so a dead backend reached
no operator. This module turns it into one GitHub issue per backend per UTC
day on the operator repo named by `GRUG_OPERATOR_ALERT_REPO` (`owner/name`),
labelled `loom:factory`.

One such answer is not proof. A free model route answered 404 for over an hour
on 2026-12-22 and then answered normally, with nothing changed. So the alert
needs a streak:

- At least `STREAK_MIN_ANSWERS` unusable answers, the last at least
  `STREAK_MIN_SECONDS` after the first, and no good answer from that backend
  in between.
- Unusable is 401, 402, 403 or 404, as `classify_backend_failure` decides. A
  2xx from any model of the backend ends the streak: the key works and the
  backend serves. A 429, a 5xx, another 4xx or a transport error proves
  neither, so it does nothing.
- The time is what tells a flake from a dead backend. The flake above lasted
  under an hour and a half, so three hours is twice that, and a dead backend
  still raises the day it dies. The count only stops two stray answers hours
  apart from raising. It must stay low: after a 401 the provider breaker lets
  about one call an hour through, and after three 404s the model bench holds
  calls for an hour, then two.
- The streak lives in Postgres, shared by every pod. A pod sees only its share
  of the answers, and a rollout would restart a count kept in memory.

And the alert closes its own issue:

- The first good answer after an alert closes every open alert issue for that
  backend and frees the day's claim, so a real failure later the same day
  opens a new one. A failed close is retried on a later good answer.

The same streak, issue and close serve one more alert, `UNLISTED_MODEL`
(grug#2350): the self-hosted path is answered by a model that is on neither
`GRUG_CAVE_TRUSTED_EMPTY_MODELS` nor `GRUG_CAVE_SECOND_LOOK_MODELS`. Its empty
answers then never count, so a clean private pull request on a sensitive path
is never approved. A reply from a listed model closes it.

`UNSEEN_REPOS` (#2362) shares the issue and the close, but not the day:
the poller finds repos that left the App's list, which can wait days for a
person, so one outage keeps one issue however long it lasts.

- Unset `GRUG_OPERATOR_ALERT_REPO` turns the alert off; the log line stays.
- Later events that day refresh the same issue, at most once per
  `_REFRESH_SECONDS` per process.
- The body holds the backend name, the status code and the streak. The
  provider's error text never leaves the log: it can carry account details.
- The work runs on a daemon thread and never raises, so a GitHub or store
  outage cannot slow or fail the LLM call that started it.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
import public_text

log = logging.getLogger("grug.operator_alert")

ALERT_REPO_ENV = "GRUG_OPERATOR_ALERT_REPO"
ALERT_LABEL = "loom:factory"
# Stands where a backend name does; no backend has this name.
UNLISTED_MODEL = "self-hosted-model-not-listed"
UNSEEN_REPOS = "repos-the-app-cannot-see"
_GH_API = "https://api.github.com"
_TIMEOUT = 10
_REFRESH_SECONDS = 3600
_CLAIM_TTL_SECONDS = 2 * 86400
STREAK_MIN_ANSWERS = 3
STREAK_MIN_SECONDS = 3 * 3600
# A good answer is the normal case, so each process reports one to the store
# at most this often, and at once after an unusable answer of its own.
_GOOD_REPORT_SECONDS = 300

_lock = threading.Lock()
# (backend, day) -> monotonic time of the last write attempt
_seen: dict[tuple[str, str], float] = {}
# backend -> monotonic time of the last good answer reported to the store
_good_reported: dict[str, float] = {}


_MARKER_RE = re.compile(r"<!-- grug-operator-alert backend=(\S+) day=(\S+) -->")


def _marker(backend: str, day: str) -> str:
    return f"<!-- grug-operator-alert backend={backend} day={day} -->"


def _claim_key(backend: str, day: str) -> str:
    return f"llm_backend_unusable:{backend}:{day}"


def _title(backend: str, day: str) -> str:
    if backend == UNLISTED_MODEL:
        return f"[grug] The self-hosted review model is on no list ({day})"
    if backend == UNSEEN_REPOS:
        return f"[grug] The App can no longer see some repos (since {day})"
    return f"[grug] LLM backend unusable: {backend} ({day})"


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _body(backend: str, status: int, day: str, last_seen: str, streak: dict[str, Any]) -> str:
    since = _utc(streak["since"])
    if backend == UNLISTED_MODEL:
        return "\n".join([
            f"Every self-hosted review answer since {since} ({streak['count']} in a row, last seen {last_seen}) names a model that is on neither `GRUG_CAVE_TRUSTED_EMPTY_MODELS` nor `GRUG_CAVE_SECOND_LOOK_MODELS`. Its empty answers never count, so a clean private pull request on a sensitive path cannot be approved.",
            "",
            "Measure how often the model answers empty on a real fault before its name goes on a list (#2350). The name is in the consumer log under `llm_cave_model_not_listed`; it is not copied here. Grug closes this issue when a listed model answers again.",
            "",
            _marker(backend, day),
        ])
    if backend == UNSEEN_REPOS:
        return "\n".join([
            f"The App's own repository list has not named these repos for a day or longer (last checked {last_seen}). Grug gets no event from them, so their pull requests get no check and no review (#2362).",
            "",
            "| Repo id | Missing since (UTC) |",
            "|---|---|",
            *(f"| {r['id']} | {_utc(r['since'])} |" for r in streak["repos"]),
            "",
            "Put each repo back under the App's repository access, or add its id to `GRUG_REPOS_OFF_ON_PURPOSE` when it was taken off on purpose. The ids stand here without names because a repo may be private. Grug closes this issue when none is left.",
            "",
            _marker(backend, day),
        ])
    return "\n".join([
        f"Grug's `{backend}` LLM backend has given only unusable answers (HTTP 401, 402, 403 or 404: key, billing or model removed) since {since}, with no good answer in between.",
        "",
        "| Backend | Last status | Unusable answers in a row | Day (UTC) | Last seen (UTC) |",
        "|---|---|---|---|---|",
        f"| `{backend}` | {status} | {streak['count']} | {day} | {last_seen} |",
        "",
        "Fix the backend's key, billing or model configuration. The provider's error text is in the consumer log under `llm_backend_unusable`; it is not copied here. One issue per backend per day; later events refresh this one, and Grug closes it when the backend answers again.",
        "",
        _marker(backend, day),
    ])


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _repo_installation(owner: str, repo: str) -> int:
    from github_app_auth import get_app_jwt

    resp = httpx.get(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/installation",
        headers=_headers(get_app_jwt()),
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return int(resp.json()["id"])


_MAX_PAGES = 10


class _ListCutShort(Exception):
    """More open issues carry the label than `_MAX_PAGES` pages hold, so an
    alert issue may sit past the end of the list."""


def _issues_url(owner: str, repo: str) -> str:
    return f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues"


def _open_alert_issues(token: str, owner: str, repo: str) -> Iterator[tuple[dict, str, str]]:
    """Every open alert issue with the backend and day its marker names,
    walking every page of the label's open issues, newest first. Raises
    `_ListCutShort` at `_MAX_PAGES`, so a caller cannot take a part for all."""
    for page in range(1, _MAX_PAGES + 1):
        resp = httpx.get(
            _issues_url(owner, repo),
            params={"state": "open", "labels": ALERT_LABEL, "per_page": 100, "page": page},
            headers=_headers(token),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        issues = resp.json() or []
        for issue in issues:
            found = _MARKER_RE.search(issue.get("body") or "")
            if found and not issue.get("pull_request"):
                yield issue, found[1], found[2]
        if len(issues) < 100:
            return
    raise _ListCutShort


def _find_issue(token: str, owner: str, repo: str, backend: str, day: str) -> dict | None:
    try:
        for issue, *key in _open_alert_issues(token, owner, repo):
            if key == [backend, day]:
                return issue
    except _ListCutShort:
        # Today's issue would be among the newest, so it is not there. A dead
        # backend must still raise, however many other issues are open.
        return None
    return None


def _close_issues(token: str, owner: str, repo: str, backend: str, now: datetime) -> int:
    """Close every open alert issue for `backend`, whatever its day, and free
    each day's claim. The reason goes in the body: a comment would send a
    second notification for one event."""
    from adapters.install_store import release_operator_alert

    mine: list[tuple[dict, str]] = []
    cut_short: _ListCutShort | None = None
    # Listed before the first close: closing while paging shifts later pages.
    try:
        for issue, name, day in _open_alert_issues(token, owner, repo):
            if name == backend:
                mine.append((issue, day))
    except _ListCutShort as e:
        cut_short = e
    for issue, day in mine:
        note = f"Closed by Grug: `{backend}` answered again at {now.strftime('%Y-%m-%d %H:%M:%SZ')}."
        resp = httpx.patch(
            f"{_issues_url(owner, repo)}/{int(issue['number'])}",
            json={
                "state": "closed", "state_reason": "completed",
                "body": f"{note}\n\n{issue['body']}",
            },
            headers=_headers(token), timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        release_operator_alert(_claim_key(backend, day))
    if cut_short is not None:
        # Close what was found, but do not report the alert as fully closed.
        raise cut_short
    return len(mine)


def _alert_repo() -> tuple[str, str] | None:
    owner, _, repo = os.environ.get(ALERT_REPO_ENV, "").strip().partition("/")
    return (owner, repo) if owner and repo else None


def _count_unusable(backend: str, now: datetime) -> dict[str, Any]:
    from adapters.install_store import note_backend_failure_streak

    with _lock:
        # This process's next good answer ends the streak at once.
        _good_reported.pop(backend, None)
    return note_backend_failure_streak(
        backend, now=now.timestamp(), min_answers=STREAK_MIN_ANSWERS,
        min_seconds=STREAK_MIN_SECONDS,
    )


def _streak_is_long_enough(streak: dict[str, Any], now: datetime) -> bool:
    return (
        streak["count"] >= STREAK_MIN_ANSWERS
        and now.timestamp() - streak["since"] >= STREAK_MIN_SECONDS
    )


def raise_backend_unusable(backend: str, status: int, *, now: datetime | None = None) -> str:
    """Count one unusable answer and, once the streak is long enough, open or
    refresh the day's alert issue for `backend`. Synchronous and never raises;
    returns what it did, for logs and tests: `disabled`, `counted`,
    `throttled`, `opened`, `refreshed`, `skipped`, `recovered` or `failed`."""
    target = _alert_repo()
    if target is None:
        return "disabled"
    now = now or datetime.now(timezone.utc)
    try:
        streak = _count_unusable(backend, now)
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        _log_failed(backend, e, status=status, step="count")
        return "failed"
    if not _streak_is_long_enough(streak, now):
        return "counted"
    day = now.strftime("%Y-%m-%d")
    key = (backend, day)
    with _lock:
        # Keep only today's keys: the map never outgrows one entry per backend.
        for stale in [k for k in _seen if k[1] != day]:
            del _seen[stale]
        last = _seen.get(key)
        if last is not None and time.monotonic() - last < _REFRESH_SECONDS:
            return "throttled"
        # Marked before the write on purpose: it stops a second event from
        # starting a parallel write while this one is in flight. A failed
        # write clears it below, so the next event retries at once.
        _seen[key] = time.monotonic()
    try:
        outcome = _write_issue(target, backend, status, now, streak)
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        _log_failed(backend, e, status=status, step="write")
        with _lock:
            # Let the next event try again instead of waiting out the hour.
            _seen.pop(key, None)
        return "failed"
    log.info(
        "operator_alert_raised",
        extra={"backend": backend, "status": status, "outcome": outcome},
    )
    return outcome


def raise_repos_unseen(repos: list[dict[str, Any]], *, now: datetime) -> str:
    """Open or refresh the one issue that lists `repos` (`{"id", "since"}`),
    each already missing long enough. Synchronous and never raises; returns
    `disabled`, `opened`, `refreshed`, `skipped`, `recovered` or `failed`."""
    target = _alert_repo()
    if target is None:
        return "disabled"
    try:
        from adapters.install_store import note_backend_failure_streak

        def note() -> dict[str, Any]:
            return note_backend_failure_streak(
                UNSEEN_REPOS, now=now.timestamp(), min_answers=2, min_seconds=0,
            )

        # The store marks a streak as alerted from its second answer on at the
        # earliest, and only a marked one gets its issue closed.
        streak = note()
        if not streak["alerted"]:
            streak = note()
        return _write_issue(target, UNSEEN_REPOS, 0, now, {**streak, "repos": repos})
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        _log_failed(UNSEEN_REPOS, e, step="write")
        return "failed"


def _write_issue(
    target: tuple[str, str], backend: str, status: int, now: datetime, streak: dict[str, Any],
) -> str:
    from adapters.install_store import (
        backend_streak_is_over, claim_operator_alert, release_operator_alert,
    )
    from github_app_auth import with_install_token_retry

    owner, repo = target
    # Repos wait for a person: one issue per outage, not one per day.
    day = _utc(streak["since"])[:10] if backend == UNSEEN_REPOS else now.strftime("%Y-%m-%d")
    claim_key = _claim_key(backend, day)
    body = _body(backend, status, day, now.strftime("%H:%M:%SZ"), streak)
    claimed = False

    def write(token: str) -> str:
        nonlocal claimed
        said = public_text.for_post(body, token=token, owner=owner, repo=repo)
        existing = _find_issue(token, owner, repo, backend, day)
        if existing:
            resp = httpx.patch(
                f"{_issues_url(owner, repo)}/{int(existing['number'])}",
                json={"body": said}, headers=_headers(token), timeout=_TIMEOUT,
            )
            resp.raise_for_status()
            return "refreshed"
        # A retried attempt (5xx) already holds the claim from the first.
        if not claimed:
            if not claim_operator_alert(claim_key, _CLAIM_TTL_SECONDS):
                # Another pod holds the day's claim and opens the issue.
                return "skipped"
            claimed = True
        resp = httpx.post(
            _issues_url(owner, repo),
            json={"title": _title(backend, day), "body": said, "labels": [ALERT_LABEL]},
            headers=_headers(token), timeout=_TIMEOUT,
        )
        if 400 <= resp.status_code < 500:
            # A definite no-write: free the claim so a later event retries.
            release_operator_alert(claim_key)
            claimed = False
        resp.raise_for_status()
        return "opened"

    install_id = _repo_installation(owner, repo)
    outcome = with_install_token_retry(install_id, write)
    if outcome == "opened" and backend_streak_is_over(backend):
        # A good answer in another pod ended the streak while this issue was
        # being opened, so that pod's close may have listed no issue.
        _close_alert(target, backend, now)
        return "recovered"
    return outcome


def _close_alert(target: tuple[str, str], backend: str, now: datetime) -> int:
    from adapters.install_store import clear_backend_alert
    from github_app_auth import with_install_token_retry

    owner, repo = target
    closed = with_install_token_retry(
        _repo_installation(owner, repo),
        lambda token: _close_issues(token, owner, repo, backend, now),
    )
    # Last on purpose: a close that failed above leaves the alert recorded,
    # so a later good answer tries again.
    clear_backend_alert(backend)
    return closed


def resolve_backend_usable(backend: str, *, now: datetime | None = None) -> str:
    """End `backend`'s streak after a good answer, and close its alert issue
    if one was raised. Synchronous and never raises; returns `disabled`,
    `healthy`, `closed` or `failed`."""
    target = _alert_repo()
    if target is None:
        return "disabled"
    try:
        from adapters.install_store import end_backend_failure_streak

        if not end_backend_failure_streak(backend):
            return "healthy"
        closed = _close_alert(target, backend, now or datetime.now(timezone.utc))
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        # The alert stays recorded, so the next good answer this process
        # reports, `_GOOD_REPORT_SECONDS` from now, tries again.
        _log_failed(backend, e, step="close")
        return "failed"
    log.info("operator_alert_closed", extra={"backend": backend, "issues": closed})
    return "closed"


def _log_failed(backend: str, error: Exception, **extra: object) -> None:
    log.warning(
        "operator_alert_failed",
        extra={"backend": backend, "kind": type(error).__name__, **extra},
    )


def _start(target: Callable[..., str], *args: object) -> None:
    try:
        threading.Thread(target=target, args=args, name="operator-alert", daemon=True).start()
    except RuntimeError as e:  # no thread to be had
        _log_failed(str(args[0]), e, step="start")


def alert_backend_unusable(backend: str, status: int) -> None:
    """Fire-and-forget `raise_backend_unusable` on a daemon thread."""
    if _alert_repo() is not None:
        _start(raise_backend_unusable, backend, status)


def note_backend_answered(backend: str) -> None:
    """Fire-and-forget `resolve_backend_usable` on a daemon thread, at most
    once per `_GOOD_REPORT_SECONDS` per backend unless a failure came since."""
    if _alert_repo() is None:
        return
    with _lock:
        last = _good_reported.get(backend)
        if last is not None and time.monotonic() - last < _GOOD_REPORT_SECONDS:
            return
        _good_reported[backend] = time.monotonic()
    _start(resolve_backend_usable, backend)
