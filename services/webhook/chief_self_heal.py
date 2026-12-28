"""Recover missing Chief and Elder checks for the poller.

`Grug - Chief` is a REQUIRED check on several repos and is published inline
on the webhook path with no durable retry. When GitHub refuses every
check-run POST for a stretch (2026-10-05, twice), the affected PRs have no
Chief run at all and stay merge-blocked until a human comments
`/grug recheck`. This pass does what that comment does, unattended: for
every open PR whose head SHA has no Chief check-run, it re-runs Chief
through `dispatcher.run_chief_recheck`, the same function the slash command
calls. Chief is never reimplemented here.

Missing Elder checks use the same durable snapshot queue as webhooks.

Shape reused from the other poller passes: per-install token via
`with_install_token_retry`, per-repo and per-PR best-effort, hard caps, and
never raising into the cron. Repo targeting follows the enforcement pass
(GitHub's installation repo list and each persona's `is_persona_enabled`),
because the store's REPO# rows exist only for repos with explicit config.

GitHub call budget per poller run (all bounded):
  - per install: ceil(repos / 100) installation-repository pages
  - per repo with either persona enabled: 1 open-PR list (most recently updated 50)
  - per candidate PR (updated in the lookback window, quiet for 2 minutes):
    1 check-runs list (usually one page)
  - per heal: a Chief recheck or an Elder queue send plus its pending check
The check-run lists are capped per run (`_MAX_CHECK_LISTS`), recovery
attempts are capped per run (`_MAX_ATTEMPTS`), and a wall-clock deadline
(`_DEADLINE_S`) is a best-effort stop boundary: it is checked before every
PR, repo, install and before each re-publish, but an operation already in
flight is not cancelled. Each GitHub call has its own 10s timeout, so the
overshoot is one PR's worth of calls, not the whole pass.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from adapters.install_store import is_persona_enabled
from bot_identity import is_own_check_run
from github_app_auth import with_install_token_retry
from github_checks_client import list_check_runs_for_ref
from personas.tribe import CHECK_CHIEF, CHECK_ELDER, acceptable_check_names
from tick_scan_cache import TickScanCache

_REAL_IS_PERSONA_ENABLED = is_persona_enabled

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.chief_self_heal")

_GH_API = "https://api.github.com"
_TIMEOUT = 10
_CHIEF_NAMES = frozenset(acceptable_check_names(CHECK_CHIEF))
_ELDER_NAMES = frozenset(acceptable_check_names(CHECK_ELDER))

_MAX_PRS_PER_REPO = 50
# Recovery attempts per poller run (failed attempts count: a persistent
# GitHub outage must not turn into an unbounded retry storm).
_MAX_ATTEMPTS = int(os.getenv("GRUG_CHIEF_SELF_HEAL_MAX_PUBLISH", "20"))
_MAX_CHECK_LISTS = int(os.getenv("GRUG_CHIEF_SELF_HEAL_MAX_CHECK_LISTS", "150"))
# The webhook path may still be publishing for a PR touched this recently.
_QUIET_SECONDS = 120
# PRs idle longer than this are not scanned (the list is sorted by update
# time, so the scan stops at the first one past it).
_LOOKBACK_HOURS = int(os.getenv("GRUG_CHIEF_SELF_HEAL_LOOKBACK_HOURS", "48"))
_DEADLINE_S = float(os.getenv("GRUG_CHIEF_SELF_HEAL_DEADLINE_S", "90"))

_METRIC = "grug.chief.self_heal"


@dataclass
class _Run:
    """Mutable per-run budget shared across installs and repos."""

    deadline: float
    attempts: int = 0
    check_lists: int = 0
    published: int = 0
    failed: int = 0

    def exhausted(self) -> bool:
        return (
            self.attempts >= _MAX_ATTEMPTS
            or self.check_lists >= _MAX_CHECK_LISTS
            or time.monotonic() >= self.deadline
        )


def _emit(outcome: str) -> None:
    try:
        from observability import emit_count  # type: ignore

        emit_count(_METRIC, 1, tags={"outcome": outcome})
    except Exception as e:  # noqa: BLE001 - telemetry never breaks the cron
        log.debug("chief_self_heal_metric_failed", extra={"kind": type(e).__name__})


def _list_recent_open_prs(token: str, owner: str, repo: str) -> list[dict[str, Any]]:
    resp = httpx.get(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls",
        params={
            "state": "open", "sort": "updated", "direction": "desc",
            "per_page": _MAX_PRS_PER_REPO,
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return (resp.json() or [])[:_MAX_PRS_PER_REPO]


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _heal_chief(
    run: _Run, install_id: int, repo_id: int, owner: str, repo: str, pr: dict[str, Any],
) -> None:
    from dispatcher import run_chief_recheck  # local import: heavy persona graph
    from personas.publish_check import PUBLISH_FAILED
    from personas.tpm.persona import is_trusted_operator

    pr_number = pr.get("number")
    head_sha = (pr.get("head") or {}).get("sha")
    full = f"{owner}/{repo}"
    run.attempts += 1
    try:
        _, result_map = run_chief_recheck(
            installation_id=install_id, repo_id=repo_id, owner=owner, repo=repo,
            head_sha=head_sha, pr_number=int(pr_number),
            pr_body=pr.get("body") or "",
            author_trusted=is_trusted_operator(pr),
        )
        if result_map.get("result") == PUBLISH_FAILED:
            raise RuntimeError("chief publish failed")
    except Exception as e:  # noqa: BLE001 - one PR must not abort the pass
        run.failed += 1
        log.warning(
            "chief_self_heal_failed",
            extra={
                "install_id": install_id, "repo": full, "pr": pr_number,
                "head_sha": str(head_sha)[:8], "kind": type(e).__name__,
            },
        )
        _emit("failed")
        return
    run.published += 1
    log.info(
        "chief_self_heal_published",
        extra={
            "install_id": install_id, "repo": full, "pr": pr_number,
            "head_sha": str(head_sha)[:8],
        },
    )
    _emit("published")


def _persona_enabled(
    install_id: int, repo_id: int, persona: str, scan_cache: TickScanCache,
) -> bool:
    if is_persona_enabled is _REAL_IS_PERSONA_ENABLED:
        return scan_cache.is_persona_enabled(install_id, repo_id, persona)
    return is_persona_enabled(install_id, repo_id, persona)


def _fetch_pr_check_runs(
    run: _Run, token: str, install_id: int, owner: str, repo: str,
    pr_number: Any, head_sha: str, scan_cache: TickScanCache,
) -> list[dict[str, Any]] | None:
    def _load() -> list[dict[str, Any]]:
        run.check_lists += 1
        return list_check_runs_for_ref(token, owner, repo, head_sha)

    try:
        return scan_cache.get_check_runs(owner, repo, head_sha, _load)
    except Exception as e:  # noqa: BLE001 - keep scanning other PRs
        run.failed += 1
        log.warning(
            "chief_self_heal_failed",
            extra={
                "install_id": install_id, "repo": f"{owner}/{repo}",
                "pr": pr_number, "kind": type(e).__name__,
            },
        )
        _emit("failed")
        return None


def _heal_pr_checks(
    run: _Run, install_id: int, repo_id: int, owner: str, repo: str,
    pr: dict[str, Any], checks: list[dict[str, Any]],
    *, chief_enabled: bool, elder_enabled: bool, scan_cache: TickScanCache,
) -> None:
    from check_run_reconciler import enqueue_missing_elder_review

    head_sha = pr["head"]["sha"]
    names = {r.get("name") for r in checks if is_own_check_run(r)}
    if chief_enabled and names.isdisjoint(_CHIEF_NAMES) and not run.exhausted():
        _heal_chief(run, install_id, repo_id, owner, repo, pr)
        scan_cache.invalidate_check_runs(owner, repo, head_sha)
    if (
        elder_enabled and names.isdisjoint(_ELDER_NAMES)
        and not pr.get("draft") and not run.exhausted()
    ):
        run.attempts += 1
        enqueue_missing_elder_review(install_id, owner, repo, repo_id, pr)
        scan_cache.invalidate_check_runs(owner, repo, head_sha)


def _heal_repo(
    run: _Run, token: str, install_id: int, owner: str, repo: str, repo_id: int,
    *, chief_enabled: bool, elder_enabled: bool,
    scan_cache: TickScanCache | None = None,
) -> None:
    cache = scan_cache if scan_cache is not None else TickScanCache()
    now = datetime.now(timezone.utc)
    too_old = now - timedelta(hours=_LOOKBACK_HOURS)
    too_new = now - timedelta(seconds=_QUIET_SECONDS)
    prs = cache.get_open_prs(
        owner, repo, lambda: _list_recent_open_prs(token, owner, repo),
    )[:_MAX_PRS_PER_REPO]
    for pr in prs:
        if run.exhausted():
            return
        updated = _parse_ts(pr.get("updated_at"))
        head_sha = (pr.get("head") or {}).get("sha")
        if updated is None or not head_sha or not pr.get("number"):
            continue
        if updated < too_old:
            return  # sorted newest-first: everything after is older still
        if updated > too_new:
            continue
        checks = _fetch_pr_check_runs(
            run, token, install_id, owner, repo, pr["number"], head_sha, cache,
        )
        if checks is None:
            continue
        _heal_pr_checks(
            run, install_id, repo_id, owner, repo, pr, checks,
            chief_enabled=chief_enabled, elder_enabled=elder_enabled,
            scan_cache=cache,
        )


def _heal_install(
    run: _Run, token: str, install_id: int, *, scan_cache: TickScanCache | None = None,
) -> None:
    from github_rulesets_client import list_installation_repos

    cache = scan_cache if scan_cache is not None else TickScanCache()
    repos = cache.get_installation_repos(
        install_id, lambda: list_installation_repos(token),
    )
    for r in repos:
        if run.exhausted():
            return
        owner, sep, name = str(r.get("full_name") or "").partition("/")
        if not sep or not name:
            continue
        try:
            repo_id = int(r["id"])
            chief_enabled = _persona_enabled(install_id, repo_id, "tpm", cache)
            elder_enabled = _persona_enabled(install_id, repo_id, "code_reviewer", cache)
            if not (chief_enabled or elder_enabled):
                continue
            _heal_repo(
                run, token, install_id, owner, name, repo_id,
                chief_enabled=chief_enabled, elder_enabled=elder_enabled,
                scan_cache=cache,
            )
        except Exception as e:  # noqa: BLE001 - one repo must not starve the rest
            run.failed += 1
            log.warning(
                "chief_self_heal_failed",
                extra={
                    "install_id": install_id, "repo": f"{owner}/{name}",
                    "kind": type(e).__name__,
                },
            )
            _emit("failed")


def self_heal_installs(
    installs: list[int], *, scan_cache: TickScanCache | None = None,
) -> tuple[int, int]:
    """Poller entry. Returns (published, failed). Never raises."""
    cache = scan_cache if scan_cache is not None else TickScanCache()
    run = _Run(deadline=time.monotonic() + _DEADLINE_S)
    for install_id in installs:
        if run.exhausted():
            break
        try:
            with_install_token_retry(
                install_id,
                lambda token, iid=install_id: _heal_install(
                    run, token, iid, scan_cache=cache,
                ),
            )
        except Exception as e:  # noqa: BLE001 - one install must not abort the cron
            run.failed += 1
            log.warning(
                "chief_self_heal_failed",
                extra={"install_id": install_id, "kind": type(e).__name__},
            )
            _emit("failed")
    return run.published, run.failed
