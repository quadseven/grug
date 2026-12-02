"""Operator alert for an unusable LLM backend (grug#818).

`llm_backend_unusable` is logged when a backend answers with a status no
retry fixes (an invalid key, an unpaid bill, a removed model). Nothing
consumed that log line once the hosted monitor it fed was turned off, so a
dead backend reached no operator. This module turns the event into one
GitHub issue per backend per UTC day on the operator repo named by
`GRUG_OPERATOR_ALERT_REPO` (`owner/name`), labelled `loom:factory`.

- Unset `GRUG_OPERATOR_ALERT_REPO` turns the alert off; the log line stays.
- The first event of the day for a backend opens the issue. Later events
  that day refresh the same issue (status and last-seen time), at most once
  per `_REFRESH_SECONDS` per process. The issue carries no running count: a
  count would be a read-modify-write that two pods could race on.
- The body holds the backend name and the status code only. The provider's
  error text never leaves the log: it can carry account details.
- The work runs on a daemon thread and never raises, so a GitHub or store
  outage cannot slow or fail the LLM call that hit the dead backend.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

log = logging.getLogger("grug.operator_alert")

ALERT_REPO_ENV = "GRUG_OPERATOR_ALERT_REPO"
ALERT_LABEL = "loom:factory"
_GH_API = "https://api.github.com"
_TIMEOUT = 10
_REFRESH_SECONDS = 3600
_CLAIM_TTL_SECONDS = 2 * 86400

_lock = threading.Lock()
# (backend, day) -> monotonic time of the last write attempt
_seen: dict[tuple[str, str], float] = {}


def _marker(backend: str, day: str) -> str:
    return f"<!-- grug-operator-alert backend={backend} day={day} -->"


def _title(backend: str, day: str) -> str:
    return f"[grug] LLM backend unusable: {backend} ({day})"


def _body(backend: str, status: int, day: str, last_seen: str) -> str:
    return "\n".join([
        f"Grug's `{backend}` LLM backend answered HTTP {status}, a status no retry fixes (key, billing or model removed).",
        "",
        "| Backend | Last status | Day (UTC) | Last seen (UTC) |",
        "|---|---|---|---|",
        f"| `{backend}` | {status} | {day} | {last_seen} |",
        "",
        "Fix the backend's key, billing or model configuration. The provider's error text is in the consumer log under `llm_backend_unusable`; it is not copied here. One issue per backend per day; later events refresh this one.",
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


def _find_issue(token: str, owner: str, repo: str, marker: str) -> dict | None:
    """The open alert issue carrying `marker`, walking every page of the
    label's open issues (bounded by `_MAX_PAGES`)."""
    for page in range(1, _MAX_PAGES + 1):
        resp = httpx.get(
            f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues",
            params={"state": "open", "labels": ALERT_LABEL, "per_page": 100, "page": page},
            headers=_headers(token),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        issues = resp.json() or []
        for issue in issues:
            if not issue.get("pull_request") and marker in (issue.get("body") or ""):
                return issue
        if len(issues) < 100:
            return None
    return None


def raise_backend_unusable(backend: str, status: int, *, now: datetime | None = None) -> str:
    """Open or refresh the day's alert issue for `backend`. Synchronous and
    never raises; returns what it did, for logs and tests: `disabled`,
    `throttled`, `opened`, `refreshed`, `skipped` or `failed`."""
    full = os.environ.get(ALERT_REPO_ENV, "").strip()
    owner, _, repo = full.partition("/")
    if not (owner and repo):
        return "disabled"
    now = now or datetime.now(timezone.utc)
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
    claim_key = f"llm_backend_unusable:{backend}:{day}"
    claimed = False
    try:
        from adapters.install_store import claim_operator_alert, release_operator_alert
        from github_app_auth import with_install_token_retry

        install_id = _repo_installation(owner, repo)
        marker = _marker(backend, day)
        last_seen = now.strftime("%H:%M:%SZ")

        def write(token: str) -> str:
            nonlocal claimed
            existing = _find_issue(token, owner, repo, marker)
            base = f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues"
            if existing:
                resp = httpx.patch(
                    f"{base}/{int(existing['number'])}",
                    json={"body": _body(backend, status, day, last_seen)},
                    headers=_headers(token), timeout=_TIMEOUT,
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
                base,
                json={
                    "title": _title(backend, day),
                    "body": _body(backend, status, day, last_seen),
                    "labels": [ALERT_LABEL],
                },
                headers=_headers(token), timeout=_TIMEOUT,
            )
            if 400 <= resp.status_code < 500:
                # A definite no-write: free the claim so a later event retries.
                release_operator_alert(claim_key)
                claimed = False
            resp.raise_for_status()
            return "opened"

        outcome = with_install_token_retry(install_id, write)
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        log.warning(
            "operator_alert_failed",
            extra={"backend": backend, "status": status, "kind": type(e).__name__,
                   "claim_kept": claimed},
        )
        with _lock:
            # Let the next event try again instead of waiting out the hour.
            _seen.pop(key, None)
        return "failed"
    log.info(
        "operator_alert_raised",
        extra={"backend": backend, "status": status, "outcome": outcome},
    )
    return outcome


def alert_backend_unusable(backend: str, status: int) -> None:
    """Fire-and-forget `raise_backend_unusable` on a daemon thread."""
    if not os.environ.get(ALERT_REPO_ENV, "").strip():
        return
    try:
        threading.Thread(
            target=raise_backend_unusable, args=(backend, status),
            name="operator-alert", daemon=True,
        ).start()
    except Exception as e:  # noqa: BLE001 - an alert must never fail the work
        log.warning("operator_alert_failed", extra={"backend": backend, "kind": type(e).__name__})
