"""Report repos the App can no longer see (#2362).

A repo that leaves the App's repository list gets no webhook, no check and no
review, and nothing in the repo itself turns red: its silence looks like
health. One such repo went unnoticed for two weeks.

Each poller run compares the repos the store holds a row for with
`GET /installation/repositories`. A repo missing from that list for
`UNSEEN_MIN_SECONDS` is reported in one operator alert issue, by numeric id
because the alert repo may be public. The issue closes when every such repo
is back on the list or named in `GRUG_REPOS_OFF_ON_PURPOSE`. A deleted repo
keeps its row in the store, so its id belongs into that setting too. The
check-run reconciler leaves out the same ids.

Only a list that was read counts. An installation whose list could not be
read, or came back empty, neither starts nor ends anything.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import github_rest
from adapters.install_store import (
    end_backend_failure_streak,
    get_repo_configs,
    note_backend_failure_streak,
)
from github_app_auth import with_install_token_retry
from operator_alert import UNSEEN_REPOS, raise_repos_unseen, resolve_backend_usable

log = logging.getLogger("grug-poller.silent_repos")

OFF_ON_PURPOSE_ENV = "GRUG_REPOS_OFF_ON_PURPOSE"
UNSEEN_MIN_SECONDS = 24 * 3600
# Two stray misses a day apart are not an outage; the poller runs every 15 minutes.
UNSEEN_MIN_RUNS = 3


def repos_off_on_purpose() -> set[int]:
    """Repo ids an operator took off the App on purpose, comma separated."""
    parts = (p.strip() for p in os.getenv(OFF_ON_PURPOSE_ENV, "").split(","))
    return {int(p) for p in parts if p.isdecimal()}


def _streak_key(repo_id: int) -> str:
    return f"repo-unseen:{repo_id}"


def _listed_repo_ids(install_id: int) -> set[int]:
    rows = with_install_token_retry(
        install_id,
        lambda token: github_rest.paginate_all(
            token, "https://api.github.com/installation/repositories",
            item_key="repositories", max_pages=None,
        ),
    )
    return {int(row["id"]) for row in rows}


def _expected_repo_ids(install_id: int) -> set[int]:
    """Stored repos in which at least one of Chief and Elder should speak."""
    return {
        repo_id for repo_id, cfg in get_repo_configs(install_id).items()
        if cfg.get("tpm_enabled", True) or cfg.get("code_reviewer_enabled", True)
    }


def _unseen_in_install(install_id: int, off: set[int], now: datetime) -> list[dict[str, Any]]:
    """The installation's repos that have been off the list long enough."""
    listed = _listed_repo_ids(install_id)
    if not listed:
        raise ValueError("installation lists no repository")
    long_unseen: list[dict[str, Any]] = []
    for repo_id in sorted(_expected_repo_ids(install_id)):
        if repo_id in listed or repo_id in off:
            end_backend_failure_streak(_streak_key(repo_id))
            continue
        streak = note_backend_failure_streak(
            _streak_key(repo_id), now=now.timestamp(),
            min_answers=UNSEEN_MIN_RUNS, min_seconds=UNSEEN_MIN_SECONDS,
        )
        if (
            streak["count"] >= UNSEEN_MIN_RUNS
            and now.timestamp() - streak["since"] >= UNSEEN_MIN_SECONDS
        ):
            long_unseen.append({"id": repo_id, "since": streak["since"]})
    return long_unseen


def report_silent_repos(installs: list[int], *, now: datetime | None = None) -> tuple[int, int]:
    """Raise, refresh or close the alert. Never raises. Returns (repos
    reported as silent, installations that could not be checked)."""
    now = now or datetime.now(timezone.utc)
    off = repos_off_on_purpose()
    unseen: list[dict[str, Any]] = []
    failed = 0
    for install_id in installs:
        try:
            unseen.extend(_unseen_in_install(install_id, off, now))
        except Exception as e:  # noqa: BLE001 - one installation must not hide the others
            failed += 1
            log.warning(
                "silent_repo_check_failed",
                extra={"install_id": install_id, "kind": type(e).__name__},
            )
    if unseen:
        outcome = raise_repos_unseen(unseen, now=now)
    elif installs and not failed:
        outcome = resolve_backend_usable(UNSEEN_REPOS, now=now)
    else:
        # An unread installation may hold a silent repo, so nothing closes.
        outcome = "unknown"
    log.info(
        "silent_repo_check",
        extra={"unseen": len(unseen), "failed_installs": failed, "outcome": outcome},
    )
    return len(unseen), failed
