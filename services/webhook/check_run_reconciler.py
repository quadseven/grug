"""Check-run sweeper + reconciler (grug#947, epic #887 / #824).

Fixes both silent failures #887 describes, sharing one per-PR pass since
both need the same input: the head SHA's actual check-runs.

**Reconcile** (a required check that never appeared): GitHub has no
built-in reconciliation for "a webhook fired, grug started, and the
check-run POST never happened" - that class of failure never touches the
App webhook-deliveries log `delivery_replay.py` (#407) already replays
from, because from GitHub's side the delivery to grug's inbound endpoint
succeeded with a 2xx. This compares what check-runs exist against what
SHOULD exist for currently-open PRs, and dispatches the missing ones.
Missing Elder runs go directly to the durable review lane; other missing
personas use the webhook dispatcher.

**Sweep** (a check-run stuck `in_progress` forever): GitHub never expires
one, so an orphaned run - Elder's own, mid-review 503 - hangs indefinitely,
reading as "work in progress" to every human and every piece of tooling.
Closes any of grug's OWN check-runs (matched by name, never a third-party
run on the same commit) past a bounded age with `conclusion: failure` and
a body that says plainly that it errored. For Elder and Chief - the runs a
consumer restart can orphan mid-review - the same pass also re-queues the
persona exactly once (grug#1275; see `reconcile_repo`).

**Stale NEUTRAL** (grug#1872): when a repo's Elder moves from advisory to
blocking, every open PR keeps the NEUTRAL Elder it got under advisory.
That run is complete, so the reconcile half counts it present and nothing
re-reviews the PR until a push. The same per-PR pass re-queues Elder once
per head on the durable rerun lane, with no PR comment, bounded per tick
(see `_requeue_stale_neutral_elder`).

Store-driven targeting (`check_run_reconcile_enabled`), same opt-in shape
as dep_watch/pulse/reopen_watch (codex PR #489's rationale: no
`/installation/repositories` paging, so a large install can never starve
an enabled repo behind a discovery-page prefix, and an install with
nothing opted in costs zero GitHub calls per cron tick). One flag covers
both halves - they are one cohesive per-PR pass, not two independent
opt-ins an operator would ever want split.

IDEMPOTENCY (acceptance #3/#4): `post_check_run` is NOT idempotent on
(name, head_sha) - see its own docstring, corrected by this same issue.
This module never relies on that. Before dispatching, it lists the
head SHA's actual check-runs (`list_check_runs_for_ref`, ground truth,
no separate persisted key needed) and passes every persona whose name is
already present as `skip_personas` - the dispatch loop then skips exactly
those personas and runs only the ones genuinely absent. The same
list-immediately-before-act shape `delivery_replay.py` uses for its own
idempotency, not a new pattern. The sweeper's own `patch_check_run` is
genuinely idempotent (updates the same object by id), so re-sweeping an
already-closed run on the next tick is harmless.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import github_rest
import httpx
from review_timing import ELDER_STUCK_MINUTES, LOST_CHECK_TITLE
from silent_repos import repos_off_on_purpose

from adapters.install_store import (
    claim_stale_neutral_requeue,
    get_repo_config,
    is_elder_paused,
    is_persona_enabled,
    list_check_run_reconcile_repos,
    refresh_repo_name,
    release_stale_neutral_requeue,
)
from bot_identity import is_own_check_run
from github_app_auth import get_install_token, is_github_permission_denied, with_install_token_retry
from github_budget import budget_is_low
from github_checks_client import CheckRunResult, list_check_runs_for_ref, patch_check_run
from personas import registry as persona_registry
from personas.tribe import CHECK_ELDER, CHECK_GUARD, CHECK_SMASHER, CHECK_TELLER
from tick_scan_cache import TickScanCache

_REAL_GET_REPO_CONFIG = get_repo_config
_REAL_IS_PERSONA_ENABLED = is_persona_enabled

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.check_run_reconciler")

_GH_API = "https://api.github.com"
_TIMEOUT = 10
# Runaway backstop for a repo with an unusually large open-PR count, not a
# real ceiling - matches the pagination-bound convention used throughout
# this codebase (delivery_replay._MAX_PAGES, rerun._MAX_PAGES).
_MAX_PR_PAGES = 10

# Other personas retain the general sweep threshold.
_STUCK_IN_PROGRESS_MAX_AGE_MINUTES = int(
    os.getenv("GRUG_CHECK_RUN_STUCK_MAX_AGE_MINUTES", "60")
)

# grug#1872: stale-NEUTRAL Elder re-queues allowed per poller tick, across
# every install and repo. Each one is a full Elder review on the consumers
# plus its GitHub calls, so a mode switch on a repo with dozens of open PRs
# drains over several ticks instead of one burst against the App budget.
_STALE_NEUTRAL_REQUEUE_MAX_PER_TICK = int(
    os.getenv("GRUG_STALE_NEUTRAL_REQUEUE_MAX_PER_TICK", "10")
)

# Per-tick runtime and GitHub check-list guardrails so reconcile_installs
# cannot starve later poller passes or approach the CronJob deadline.
_DEADLINE_S = float(os.getenv("GRUG_CHECK_RUN_RECONCILE_DEADLINE_S", "120"))
_MAX_CHECK_LISTS = int(os.getenv("GRUG_CHECK_RUN_RECONCILE_MAX_CHECK_LISTS", "300"))
_TICK_S = 15 * 60  # the poller CronJob's schedule


@dataclass
class _ReconcileBudget:
    """Mutable per-tick wall-clock and check-list cap for `reconcile_installs`."""

    deadline: float
    max_check_lists: int
    check_lists: int = 0
    deferred_repos: int = 0
    deferred_prs: int = 0

    def exhausted(self) -> bool:
        return self.check_lists >= self.max_check_lists or time.monotonic() >= self.deadline

    def stop_reason(self) -> str | None:
        if self.check_lists >= self.max_check_lists:
            return "check_list_cap"
        if time.monotonic() >= self.deadline:
            return "deadline"
        return None


class StaleNeutralBudget:
    """How many stale-NEUTRAL Elder re-queues this tick may still send.
    `deferred` counts PRs seen past the cap; they are left unclaimed, so a
    later tick re-queues them."""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, limit)
        self.requeued = 0
        self.deferred = 0

    def available(self) -> bool:
        return self.requeued < self.limit


def _list_open_pull_requests(token: str, owner: str, repo: str, repo_id: int) -> list[dict[str, Any]]:
    """Open PRs for one repo, paginated. Each element carries at least
    `number`, `head.sha`, `body`."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    out: list[dict[str, Any]] = []
    for page in range(1, _MAX_PR_PAGES + 1):
        resp = httpx.get(
            f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls",
            params={
                "state": "open", "sort": "updated", "direction": "desc",
                "per_page": 100, "page": page,
            },
            headers=headers,
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        batch = resp.json() or []
        # A former slug can be reused. Validate the entire listing before
        # dispatching anything under the configured repository's policies.
        if any(((pr.get("base") or {}).get("repo") or {}).get("id") != repo_id for pr in batch):
            raise ValueError("pull request base does not match configured repository")
        out.extend(batch)
        if len(batch) < 100:
            break
    return out


def _persona_enabled(
    installation_id: int, repo_id: int, persona: str,
    scan_cache: TickScanCache | None,
) -> bool:
    if scan_cache is not None and is_persona_enabled is _REAL_IS_PERSONA_ENABLED:
        return scan_cache.is_persona_enabled(installation_id, repo_id, persona)
    return is_persona_enabled(installation_id, repo_id, persona)


def _repo_config(
    installation_id: int, repo_id: int, scan_cache: TickScanCache | None,
) -> dict[str, Any]:
    if scan_cache is not None and get_repo_config is _REAL_GET_REPO_CONFIG:
        return scan_cache.get_repo_config(installation_id, repo_id)
    return get_repo_config(installation_id, repo_id)


def expected_personas(
    installation_id: int, repo_id: int, *, scan_cache: TickScanCache | None = None,
) -> list[persona_registry.PersonaSpec]:
    """Personas that would post a check-run on an open PR in this repo
    right now. A persona counts only when it posts a real check-run
    (`posts_pr_check_run`), acts on the `synchronize` action this
    reconciler re-dispatches, and is enabled - the same rules a healthy
    webhook dispatch applies, narrowed to real check posters.

    Comment-only personas (Teller, Sentinel) and closed-only personas
    (Warder, Sentinel) never post a check-run on an open PR, and the
    scheduled Pulse personas post none at all. Expecting any of them
    reports them missing forever and re-dispatches every open PR on
    every poller tick (grug#1431)."""
    return [
        spec
        for spec in persona_registry.REGISTRY
        if "pull_request" in spec.events
        and "synchronize" in spec.actions
        and spec.posts_pr_check_run
        and _persona_enabled(installation_id, repo_id, spec.key, scan_cache)
    ]


_REAL_EXPECTED_PERSONAS = expected_personas


def _expected_personas_for_repo(
    installation_id: int, repo_id: int, scan_cache: TickScanCache | None,
) -> list[persona_registry.PersonaSpec]:
    if scan_cache is not None and expected_personas is _REAL_EXPECTED_PERSONAS:
        return expected_personas(installation_id, repo_id, scan_cache=scan_cache)
    return expected_personas(installation_id, repo_id)


_ALL_CHECK_RUN_NAMES = frozenset(spec.check_run_name for spec in persona_registry.REGISTRY)

# grug#1275: Elder, Chief, and Teller stuck runs are re-queued after a sweep -
# they are the runs a restart can orphan mid-flight. Every other persona's
# stuck run is swept to a failure and left alone.
_ELDER_CHECK_RUN_NAME = CHECK_ELDER
_GUARD_CHECK_RUN_NAME = CHECK_GUARD
_SMASHER_CHECK_RUN_NAME = CHECK_SMASHER
_TELLER_CHECK_RUN_NAME = CHECK_TELLER
_REQUEUE_CHECK_RUN_NAMES = frozenset({
    _ELDER_CHECK_RUN_NAME,
    "Grug - Chief",
    _TELLER_CHECK_RUN_NAME,
})
_DURABLE_MISSING_PERSONAS: dict[str, str] = {
    _GUARD_CHECK_RUN_NAME: "guard",
    _SMASHER_CHECK_RUN_NAME: "smasher",
}
_DURABLE_REQUEUE_PERSONAS: dict[str, str] = {
    _ELDER_CHECK_RUN_NAME: "elder",
    _TELLER_CHECK_RUN_NAME: "walkthrough",
}


def _stuck_minutes(name: str) -> int:
    return ELDER_STUCK_MINUTES if name == _ELDER_CHECK_RUN_NAME else _STUCK_IN_PROGRESS_MAX_AGE_MINUTES


def _split_missing_present_stuck(
    runs: list[dict[str, Any]], expected: list[persona_registry.PersonaSpec],
) -> tuple[list[persona_registry.PersonaSpec], frozenset[str], list[dict[str, Any]]]:
    """One pass over an already-fetched check-run listing, three answers:

    - missing: expected personas with no check-run on this head at all
    - present_keys: expected personas that already have SOME check-run
      (skip_personas) - by NAME only, any status. A run this same call
      flags as `stuck` still counts as present HERE; `reconcile_repo`
      separately decides whether a stuck Elder/Chief persona is
      re-queued once after its sweep (grug#1275) - that decision, and
      its once-only argument, live there, not in this split.
    - stuck: grug's OWN check-runs (any registry name, not just `expected` -
      a persona disabled AFTER it started must still get its stuck run
      swept) sitting `in_progress` past the age bound

    One listing serves both the reconcile and sweep halves - they need the
    same ground truth, so fetching it twice would be a wasted GitHub call
    for no additional correctness."""
    by_name: dict[str, dict[str, Any]] = {}
    for run in runs:
        if not is_own_check_run(run):
            continue
        name = str(run.get("name") or "")
        if name:
            by_name[name] = run

    missing = [spec for spec in expected if spec.check_run_name not in by_name]
    present_keys = frozenset(
        spec.key for spec in expected if spec.check_run_name in by_name
    )

    now = datetime.now(timezone.utc)
    stuck: list[dict[str, Any]] = []
    for name, run in by_name.items():
        if name not in _ALL_CHECK_RUN_NAMES:
            continue  # not grug's - never touch a third-party check-run
        if str(run.get("status") or "") != "in_progress":
            continue
        started_at = run.get("started_at")
        if not started_at:
            continue
        try:
            started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - started > timedelta(minutes=_stuck_minutes(name)):
            stuck.append(run)
    return missing, present_keys, stuck


def _close_stuck_run(
    token: str, owner: str, repo: str, run: dict[str, Any], *, requeued: bool = False,
) -> None:
    """PATCH one stuck run to a plain, honest failure - never a fabricated
    pass, never silence. `patch_check_run` updates the SAME object by id,
    so re-sweeping an already-closed run on a later tick is a harmless
    no-op re-write, not a duplicate. A `requeued` run (grug#1275) says a
    fresh review of this commit is on its way instead of asking for a push."""
    next_step = (
        "Grug re-queued a fresh review of this commit (grug#1275); its "
        "check replaces this one."
        if requeued else "Push a new commit to get a real review."
    )
    result = CheckRunResult(
        name=str(run.get("name") or ""),
        head_sha=str(run.get("head_sha") or ""),
        status="completed",
        conclusion="failure",
        title=LOST_CHECK_TITLE,
        summary=(
            f"This check sat `in_progress` for over "
            f"{_stuck_minutes(str(run.get('name') or ''))} minutes with no "
            "conclusion - almost certainly a GitHub or grug outage mid-"
            "review, or a consumer restart, not a real finding. The "
            "reconciler (grug#947) closed it rather than leave it hanging "
            f"forever. {next_step}"
        ),
    )
    patch_check_run(token, owner, repo, int(run["id"]), result)


def _synthetic_pull_request_payload(
    installation_id: int, owner: str, repo: str, repo_id: int, pr: dict[str, Any],
) -> dict[str, Any]:
    """The minimal `pull_request` webhook payload shape `_handle_pull_request`
    needs. `action: synchronize` is in every persona's default
    `PR_UPDATE_ACTIONS`, matching a real "PR still open, re-check it" event
    rather than claiming a fresh `opened` that never happened."""
    return {
        "action": "synchronize",
        "pull_request": pr,
        "repository": {
            "id": repo_id,
            "name": repo,
            "full_name": f"{owner}/{repo}",
            "owner": {"login": owner},
        },
        "installation": {"id": installation_id},
    }


def _elder_blocking_reader(
    installation_id: int, repo_id: int, *, scan_cache: TickScanCache | None = None,
) -> Callable[[], bool]:
    """The repo's Elder mode (`code_reviewer_blocking`, the same store
    field `rerun._elder_blocking_from_pr` reads), read lazily at most once
    per repo pass: only a PR whose head carries a NEUTRAL Elder needs it.
    An unreadable mode is logged and read as not blocking - a store error
    is no proof the NEUTRAL is stale, and re-queueing on a guess would
    spend review budget on a repo that may still be advisory."""
    cached: list[bool] = []

    def read() -> bool:
        if not cached:
            try:
                blocking = _repo_config(installation_id, repo_id, scan_cache).get(
                    "code_reviewer_blocking", False
                ) is True
            except Exception as e:  # noqa: BLE001 - unknown mode re-queues nothing
                log.warning(
                    "check_run_stale_neutral_mode_unreadable",
                    extra={
                        "installation_id": installation_id, "repo_id": repo_id,
                        "kind": type(e).__name__,
                    },
                )
                blocking = False
            cached.append(blocking)
        return cached[0]

    return read


def enqueue_missing_elder_review(
    installation_id: int, owner: str, repo: str, repo_id: int, pr: dict[str, Any],
) -> bool:
    """Recover an automatic review while honoring drafts and Elder's pause."""
    from async_dispatch import enqueue_elder_durable

    if pr.get("draft"):
        return False
    pr_number = int(pr["number"])
    head_sha = pr["head"]["sha"]
    try:
        if is_elder_paused(install_id=installation_id, repo=f"{owner}/{repo}", pr_number=pr_number):
            return False
        return enqueue_elder_durable(
            payload=_synthetic_pull_request_payload(installation_id, owner, repo, repo_id, pr),
            delivery_id=f"reconcile:{owner}/{repo}:{head_sha}",
        )
    except Exception as e:  # noqa: BLE001 - retry the missing review on the next tick
        log.error(
            "check_run_missing_elder_enqueue_failed",
            extra={
                "installation_id": installation_id, "owner": owner, "repo": repo,
                "pr_number": pr_number, "head_sha": head_sha[:8],
                "kind": type(e).__name__,
            },
        )
        return False


def _installation_blocked(error: Exception) -> bool:
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    response = error.response
    return response.status_code in (401, 429) or (
        response.status_code == 403 and not is_github_permission_denied(response)
    )


class _InterruptedPass(Exception):
    """Stop the installation without retrying completed PRs or losing counts."""

    def __init__(self, dispatched: int, swept: int):
        super().__init__("installation unavailable during check recovery")
        self.dispatched = dispatched
        self.swept = swept


def _refresh_verified_repo_name(
    installation_id: int, repo_id: int, stale_full_name: str, full_name: str
) -> None:
    """Persist a verified rename without letting the store abort the pass.

    This pass already holds the proven current name, so a failed write
    only means a later pass rediscovers the rename; it is logged, never
    raised into the repository or installation pass. A row that is no
    longer live, configured, or still carrying the stale name updates
    nothing and is logged the same way, so a refresh that did not land
    stays visible.
    """
    kind = None
    try:
        if not refresh_repo_name(installation_id, repo_id, stale_full_name, full_name):
            kind = "no_live_configured_row_with_stale_name"
    except Exception as e:  # noqa: BLE001 - a store failure must not abort the pass
        kind = type(e).__name__
    if kind:
        log.warning(
            "check_run_reconcile_repo_name_refresh_failed",
            extra={"installation_id": installation_id, "repo_id": repo_id, "kind": kind},
        )


def _load_repo_pulls(
    token: str, installation_id: int, owner: str, repo: str, repo_id: int,
    scan_cache: TickScanCache,
) -> tuple[str, str, list[dict[str, Any]]]:
    """List open PRs for one repo, handling 301 renames and caching verified results."""
    try:
        pulls = scan_cache.get_open_prs(
            owner, repo, lambda: _list_open_pull_requests(token, owner, repo, repo_id),
        )
        return owner, repo, pulls
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 301:
            raise
        # Never send credentials to Location. Only a rename needs discovery,
        # and a public repository lookup alone cannot prove membership.
        installed = github_rest.paginate_all(
            token, f"{_GH_API}/installation/repositories", item_key="repositories",
            max_pages=None, stop_when=lambda row: row["id"] == repo_id,
        )
        current = next((row for row in installed if row["id"] == repo_id), None)
        if not current:
            raise ValueError("repository absent from installation") from exc
        stale_full_name = f"{owner}/{repo}"
        new_owner, new_repo = current["full_name"].split("/")
        pulls = scan_cache.get_open_prs(
            new_owner, new_repo,
            lambda: _list_open_pull_requests(token, new_owner, new_repo, repo_id),
        )
        # #2250: membership proved the numeric ID and the listing
        # above rejected any open PR base that is not this ID, so the
        # rename is verified, not just discovered. Store it or every
        # later scheduled pass repeats discovery.
        _refresh_verified_repo_name(
            installation_id, repo_id, stale_full_name, current["full_name"]
        )
        return new_owner, new_repo, pulls


def _fetch_check_runs_with_refresh(
    token: str, installation_id: int, owner: str, repo: str, head_sha: str,
    scan_cache: TickScanCache, run_budget: _ReconcileBudget | None,
) -> tuple[str, list[dict[str, Any]]]:
    """Read head check-runs through `scan_cache`, refreshing once on 401."""
    current_token = token

    def _load() -> list[dict[str, Any]]:
        nonlocal current_token
        if run_budget is not None:
            run_budget.check_lists += 1
        try:
            return list_check_runs_for_ref(current_token, owner, repo, head_sha)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise
            current_token = get_install_token(installation_id, force_refresh=True)
            return list_check_runs_for_ref(current_token, owner, repo, head_sha)

    runs = scan_cache.get_check_runs(owner, repo, head_sha, _load)
    return current_token, runs


def reconcile_repo(
    token: str, installation_id: int, owner: str, repo: str, repo_id: int,
    *, stale_budget: StaleNeutralBudget | None = None,
    scan_cache: TickScanCache | None = None,
    run_budget: _ReconcileBudget | None = None,
) -> tuple[int, int]:
    """Reconcile + sweep one repo's open PRs. Returns (dispatched, swept):
    PRs that had a missing (or re-queued) persona run started, and stuck
    check-runs closed out. Best-effort per PR - one PR's failure must not
    abort the rest of the repo's pass. `stale_budget` is the tick's shared
    stale-NEUTRAL cap (grug#1872); a caller without one gets a fresh one."""
    dispatched = 0
    swept = 0
    budget = stale_budget or StaleNeutralBudget(_STALE_NEUTRAL_REQUEUE_MAX_PER_TICK)
    cache = scan_cache if scan_cache is not None else TickScanCache()
    elder_blocking = _elder_blocking_reader(installation_id, repo_id, scan_cache=cache)
    owner, repo, pulls = _load_repo_pulls(
        token, installation_id, owner, repo, repo_id, cache,
    )
    for idx, pr in enumerate(pulls):
        if run_budget is not None and run_budget.exhausted():
            run_budget.deferred_prs += len(pulls) - idx
            break
        head_sha = (pr.get("head") or {}).get("sha")
        pr_number = pr.get("number")
        if not head_sha or not pr_number:
            continue
        sha_str = str(head_sha)
        try:
            # Only the check read is safe to repeat. Refresh once here so
            # subsequent checks and writes use the same replacement token.
            token, runs = _fetch_check_runs_with_refresh(
                token, installation_id, owner, repo, sha_str, cache, run_budget,
            )
            pr_dispatched, pr_swept = _reconcile_pr(
                token, installation_id, owner, repo, repo_id, pr,
                elder_blocking, budget, runs, scan_cache=cache,
            )
            if pr_dispatched or pr_swept:
                cache.invalidate_check_runs(owner, repo, sha_str)
            dispatched += pr_dispatched
            swept += pr_swept
        except Exception as e:  # noqa: BLE001 — one PR must not abort the repo pass
            cache.invalidate_check_runs(owner, repo, sha_str)
            if _installation_blocked(e):
                raise _InterruptedPass(dispatched, swept) from e
            log.warning(
                "check_run_reconcile_pr_failed",
                extra={
                    "installation_id": installation_id, "owner": owner, "repo": repo,
                    "pr_number": pr_number, "kind": type(e).__name__,
                },
            )
    return dispatched, swept


def _partition_recovery_personas(
    missing: list[persona_registry.PersonaSpec],
    requeue: list[persona_registry.PersonaSpec],
) -> tuple[
    set[str],
    list[persona_registry.PersonaSpec],
    set[str],
    list[persona_registry.PersonaSpec],
    set[str],
]:
    """Split missing/requeued personas into durable SQS vs inline dispatch."""
    missing_elder = {s.key for s in missing if s.check_run_name == _ELDER_CHECK_RUN_NAME}
    missing_secondary = [
        s for s in missing if s.check_run_name in _DURABLE_MISSING_PERSONAS
    ]
    missing_durable = missing_elder | {s.key for s in missing_secondary}
    inline_requeue = [
        s for s in requeue if s.check_run_name not in _DURABLE_REQUEUE_PERSONAS
    ]
    to_run = ({spec.key for spec in missing} - missing_durable) | {
        spec.key for spec in inline_requeue
    }
    return missing_elder, missing_secondary, missing_durable, inline_requeue, to_run


def _reconcile_pr(
    token: str, installation_id: int, owner: str, repo: str, repo_id: int,
    pr: dict[str, Any], elder_blocking: Callable[[], bool],
    stale_budget: StaleNeutralBudget, runs: list[dict[str, Any]],
    *, scan_cache: TickScanCache | None = None,
) -> tuple[int, int]:
    """One PR: sweep its stuck runs, re-queue a stuck Elder/Chief once
    (grug#1275), re-queue a stale NEUTRAL Elder once (grug#1872), and
    dispatch any persona with no run at all (grug#947).
    Returns (1 if anything was started else 0, runs swept)."""
    from dispatcher import dispatch  # local import: heavy persona graph

    head_sha = str((pr.get("head") or {}).get("sha"))
    pr_number = int(pr["number"])
    expected = _expected_personas_for_repo(installation_id, repo_id, scan_cache)
    missing, present_keys, stuck = _split_missing_present_stuck(runs, expected)
    requeue = _queue_stuck_durable(
        installation_id,
        owner,
        repo,
        pr_number,
        _requeue_specs(
            expected,
            stuck,
            installation_id=installation_id,
            repo_id=repo_id,
            scan_cache=scan_cache,
        ),
        stuck,
    )
    swept = _sweep_stuck_runs(
        token, installation_id, owner, repo, pr_number, head_sha, stuck,
        {spec.check_run_name for spec in requeue},
    )
    # Use the same snapshot claim as the webhook so a late delivery can
    # share the review already queued by the poller.
    (
        missing_elder,
        missing_secondary,
        missing_durable,
        inline_requeue,
        to_run,
    ) = _partition_recovery_personas(missing, requeue)
    if to_run:
        dispatch(
            "pull_request",
            _synthetic_pull_request_payload(installation_id, owner, repo, repo_id, pr),
            delivery_id=_recovery_delivery_id(owner, repo, head_sha, inline_requeue, stuck),
            skip_personas=frozenset((present_keys | missing_durable) - to_run),
        )
    missing_elder_queued = bool(missing_elder) and enqueue_missing_elder_review(
        installation_id, owner, repo, repo_id, pr,
    )
    missing_secondary_queued = _enqueue_missing_secondary(
        installation_id, owner, repo, pr_number, head_sha, missing_secondary,
    )
    stale_requeued = _requeue_stale_neutral_elder(
        installation_id, owner, repo, pr_number, head_sha, runs, expected,
        elder_blocking, stale_budget,
    )
    if not (to_run or requeue or missing_elder_queued or missing_secondary_queued):
        return (1 if stale_requeued else 0), swept
    log.info(
        "check_run_reconcile_dispatched",
        extra={
            "installation_id": installation_id, "owner": owner, "repo": repo,
            "pr_number": pr_number, "head_sha": head_sha[:8],
            "missing_personas": [spec.key for spec in missing],
            "requeued_personas": [spec.key for spec in requeue],
        },
    )
    return 1, swept


def _enqueue_missing_secondary(
    installation_id: int,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    missing_secondary: list[persona_registry.PersonaSpec],
) -> bool:
    """Enqueue missing Guard/Smasher checks onto the durable rerun FIFO."""
    queued = False
    for spec in missing_secondary:
        persona = _DURABLE_MISSING_PERSONAS[spec.check_run_name]
        if _enqueue_persona_recovery(
            installation_id,
            owner,
            repo,
            pr_number,
            persona,
            dedup_key=f"missing:{persona}:{head_sha}",
        ):
            queued = True
    return queued


def _queue_stuck_durable(
    installation_id: int, owner: str, repo: str, pr_number: int,
    requeue: list[persona_registry.PersonaSpec], stuck: list[dict[str, Any]],
) -> list[persona_registry.PersonaSpec]:
    """Send stuck durable personas (Elder, Teller) onto the rerun lane and
    return the specs that are really re-queued. Enqueued BEFORE the sweep so
    a failed send is known when the swept run's summary is written - that run
    then honestly asks for a push instead of promising a re-review."""
    confirmed: list[persona_registry.PersonaSpec] = []
    for spec in requeue:
        persona = _DURABLE_REQUEUE_PERSONAS.get(spec.check_run_name)
        if persona is None:
            confirmed.append(spec)
            continue
        matching_runs = [
            run for run in stuck if str(run.get("name") or "") == spec.check_run_name
        ]
        run_ids = ",".join(sorted(str(run.get("id")) for run in matching_runs))
        if _enqueue_persona_recovery(
            installation_id,
            owner,
            repo,
            pr_number,
            persona,
            dedup_key=f"restart-recovery:{run_ids}",
        ):
            confirmed.append(spec)
    return confirmed


def _sweep_stuck_runs(
    token: str, installation_id: int, owner: str, repo: str,
    pr_number: int, head_sha: str, stuck: list[dict[str, Any]],
    requeued_names: set[str],
) -> int:
    """Close every stuck run out and log it. Returns how many were swept."""
    for run in stuck:
        requeued = str(run.get("name") or "") in requeued_names
        _close_stuck_run(token, owner, repo, run, requeued=requeued)
        log.info(
            "check_run_swept_stuck",
            extra={
                "installation_id": installation_id, "owner": owner, "repo": repo,
                "pr_number": pr_number, "head_sha": head_sha[:8],
                "check_run_name": run.get("name"),
                "started_at": run.get("started_at"),
                "requeued": requeued,
            },
        )
    return len(stuck)


def _requeue_specs(
    expected: list[persona_registry.PersonaSpec],
    stuck: list[dict[str, Any]],
    *,
    installation_id: int | None = None,
    repo_id: int | None = None,
    scan_cache: TickScanCache | None = None,
) -> list[persona_registry.PersonaSpec]:
    """grug#1275: a stuck Elder, Chief, or Teller run is not only swept - it is
    re-queued ONCE, in the same pass, with no PR comment posted. Once is
    structural, not a stored flag: sweeping completed the orphaned run, so
    no later pass can flag that run stuck again, and the re-queue is keyed
    by the orphaned run's own id. The re-queued review creates a NEW run
    with a fresh started_at, so it gets a full review deadline before it
    could ever be flagged itself. Other personas' stuck runs stay
    sweep-only (the #947 behavior)."""
    stuck_names = {str(run.get("name") or "") for run in stuck}
    specs = [
        spec for spec in expected
        if spec.check_run_name in stuck_names
        and spec.check_run_name in _REQUEUE_CHECK_RUN_NAMES
    ]
    # Teller is opt-in per PR (`posts_pr_check_run=False`), so it is absent
    # from `expected`. A stuck `Grug - Teller` run proves this PR opted in,
    # so requeue it when walkthrough is still enabled for the repo.
    if (
        _TELLER_CHECK_RUN_NAME in stuck_names
        and not any(spec.check_run_name == _TELLER_CHECK_RUN_NAME for spec in specs)
        and installation_id is not None
        and repo_id is not None
        and _persona_enabled(installation_id, repo_id, "walkthrough", scan_cache)
    ):
        teller_spec = next(
            (spec for spec in persona_registry.REGISTRY if spec.key == "walkthrough"),
            None,
        )
        if teller_spec is not None:
            specs.append(teller_spec)
    return specs


def _enqueue_persona_recovery(
    installation_id: int,
    owner: str,
    repo: str,
    pr_number: int,
    persona: str,
    dedup_key: str,
) -> bool:
    """Enqueue one persona recovery job onto the durable rerun lane.

    The rerun lane is executed by `grug-consumer` against the PR's current
    head, bypassing the webhook snapshot gate. Returns False (logged, never
    raised) when the send fails so the caller can continue the pass.
    """
    from rerun import enqueue_rerun  # local import: rerun imports this module

    try:
        enqueue_rerun(
            install_id=installation_id,
            repo=f"{owner}/{repo}",
            pr_number=pr_number,
            persona=persona,
            dedup_key=dedup_key,
        )
    except Exception as e:  # noqa: BLE001 - the sweep/pass must still continue
        log.error(
            "check_run_requeue_failed",
            extra={
                "installation_id": installation_id,
                "owner": owner,
                "repo": repo,
                "pr_number": pr_number,
                "persona": persona,
                "dedup_key": dedup_key,
                "kind": type(e).__name__,
            },
        )
        return False
    return True


def _stale_neutral_elder_run(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The head's completed NEUTRAL Elder run, if it has one. The listing is
    `filter=latest`, so there is at most one Elder run per head."""
    for run in runs:
        if (
            str(run.get("name") or "") == _ELDER_CHECK_RUN_NAME
            and str(run.get("status") or "") == "completed"
            and str(run.get("conclusion") or "") == "neutral"
        ):
            return run
    return None


def _requeue_stale_neutral_elder(
    installation_id: int, owner: str, repo: str, pr_number: int, head_sha: str,
    runs: list[dict[str, Any]], expected: list[persona_registry.PersonaSpec],
    elder_blocking: Callable[[], bool], budget: StaleNeutralBudget,
) -> bool:
    """grug#1872: a NEUTRAL Elder on the head of a repo whose Elder is now
    blocking is stale - it is the advisory verdict from before the switch,
    and a blocking merge gate never accepts it. Re-queue Elder once on the
    durable rerun lane (the `/grug improve` path, same as grug#1275), with
    no PR comment. Returns True when a re-review was queued.

    Once per HEAD, held in the store (`claim_stale_neutral_requeue`). The
    SQS dedup id is the stale run's id, but that alone cannot stop a loop:
    the re-queued review posts a new run, and a blocking-mode Elder may
    conclude NEUTRAL on purpose. The per-tick `budget` bounds the burst;
    a PR past it is not claimed, so a later tick picks it up."""
    run = _stale_neutral_elder_run(runs)
    if run is None:
        return False
    if not any(spec.check_run_name == _ELDER_CHECK_RUN_NAME for spec in expected):
        return False
    if not elder_blocking():
        return False
    if not budget.available():
        budget.deferred += 1
        return False
    repo_full = f"{owner}/{repo}"
    if not claim_stale_neutral_requeue(installation_id, repo_full, head_sha):
        return False

    from rerun import enqueue_rerun  # local import: rerun imports this module

    fields = {
        "installation_id": installation_id, "owner": owner, "repo": repo,
        "pr_number": pr_number, "head_sha": head_sha[:8],
        "check_run_id": run.get("id"),
    }
    try:
        enqueue_rerun(
            install_id=installation_id,
            repo=repo_full,
            pr_number=pr_number,
            persona="elder",
            dedup_key=f"stale-neutral:{run.get('id')}",
        )
    except Exception as e:  # noqa: BLE001 - one PR's send must not abort the pass
        log.error(
            "check_run_stale_neutral_requeue_failed",
            extra={**fields, "kind": type(e).__name__},
        )
        release_stale_neutral_requeue(installation_id, repo_full, head_sha)
        return False
    budget.requeued += 1
    log.info("check_run_stale_neutral_requeued", extra=fields)
    return True


def _recovery_delivery_id(
    owner: str, repo: str, head_sha: str,
    requeue: list[persona_registry.PersonaSpec], stuck: list[dict[str, Any]],
) -> str:
    """Key an inline re-queue (Chief) by the orphaned runs' ids, so it
    dedupes per run; a plain missing-persona dispatch keeps the per-head
    reconcile key."""
    if not requeue:
        return f"reconcile:{owner}/{repo}:{head_sha}"
    names = {spec.check_run_name for spec in requeue}
    run_ids = ",".join(sorted(
        str(run.get("id")) for run in stuck if str(run.get("name") or "") in names
    ))
    return f"restart-recovery:{owner}/{repo}:{run_ids}"


def _emit_stuck_check_run_metric(count: int) -> None:
    """grug#948: a DENSE gauge for the one alert #887 explicitly asked for
    - "a grug check run has been in_progress longer than N minutes" - fed
    by THIS pass's own stuck-run detection (`_split_missing_present_stuck`
    via `reconcile_repo`), never a second implementation of it. Emitted
    every poller tick regardless of `count` (0 included): the poller runs
    on a fixed schedule, so a monitor thresholding this VALUE (`> 0`)
    never goes quiet on a healthy stretch the way a fire-only-on-bad-news
    metric would (ADR-0022's same reasoning). Best-effort; telemetry must
    never affect the reconcile pass itself."""
    try:
        from observability import emit_gauge  # type: ignore
        emit_gauge("grug.check_run.stuck_count", float(count))
    except Exception as e:  # noqa: BLE001 - telemetry never breaks the cron
        log.debug("check_run_stuck_gauge_emit_failed", extra={"kind": type(e).__name__})


_REAL_RECONCILE_REPO = reconcile_repo


def _call_reconcile_repo(
    token: str,
    install_id: int,
    owner: str,
    repo: str,
    repo_id: int,
    *,
    stale_budget: StaleNeutralBudget,
    scan_cache: TickScanCache,
    run_budget: _ReconcileBudget,
) -> tuple[int, int]:
    if reconcile_repo is _REAL_RECONCILE_REPO:
        return reconcile_repo(
            token, install_id, owner, repo, repo_id,
            stale_budget=stale_budget,
            scan_cache=scan_cache,
            run_budget=run_budget,
        )
    return reconcile_repo(
        token, install_id, owner, repo, repo_id, stale_budget=stale_budget,
    )


def _from_this_ticks_start(items: list[Any], now: float) -> list[Any]:
    """ITEMS from this tick's start, then the ones before it. The store lists them in
    one fixed order, so a pass that stops at its deadline or cap would never reach the
    last ones; the start moves on by one with every 15-minute tick."""
    start = int(now // _TICK_S) % len(items) if items else 0
    return items[start:] + items[:start]


def _reconcile_install(
    install_id: int,
    stale_budget: StaleNeutralBudget,
    scan_cache: TickScanCache,
    run_budget: _ReconcileBudget,
) -> tuple[int, int, int]:
    """Reconcile one installation's opted-in repos. Returns (total, swept, failed)."""
    try:
        # A deleted repo keeps its row, and asking GitHub for it is a 404 in every tick.
        off = repos_off_on_purpose()
        rows = [r for r in list_check_run_reconcile_repos(install_id) if r["id"] not in off]
        repos = _from_this_ticks_start(rows, time.time())
    except Exception as e:  # noqa: BLE001 - isolate store failures by installation
        log.exception(
            "check_run_reconcile_install_failed",
            extra={"install_id": install_id, "kind": type(e).__name__},
        )
        return 0, 0, 1
    total = 0
    total_swept = 0
    partial = False
    for idx, row in enumerate(repos):
        if run_budget.exhausted():
            run_budget.deferred_repos += len(repos) - idx
            break
        try:
            owner, repo = row["full_name"].split("/")
            dispatched, swept = with_install_token_retry(
                install_id,
                lambda token, iid=install_id, org=owner, name=repo, rid=row["id"]: _call_reconcile_repo(
                    token, iid, org, name, rid,
                    stale_budget=stale_budget,
                    scan_cache=scan_cache,
                    run_budget=run_budget,
                ),
            )
        except Exception as e:  # noqa: BLE001 - retain progress and count partial installs once
            partial = True
            log.exception(
                "check_run_reconcile_repo_failed",
                extra={"install_id": install_id, "repo_id": row.get("id"), "kind": type(e).__name__},
            )
            if isinstance(e, _InterruptedPass):
                total += e.dispatched + e.swept
                total_swept += e.swept
                break
            if _installation_blocked(e):
                break
            continue
        total += dispatched + swept
        total_swept += swept
    return total, total_swept, int(partial)


def reconcile_installs(
    installs: list[int], *, scan_cache: TickScanCache | None = None,
) -> tuple[int, int]:
    """Top-level entry for the poller cron. Returns (dispatched_plus_swept,
    installs_failed) - same two-int shape as `_hygiene_watch_pass`, summed
    across every opted-in repo so a caller that only logs one pair of
    numbers still sees real activity, not just a repo count."""
    total = 0
    failed = 0
    total_swept = 0
    cache = scan_cache if scan_cache is not None else TickScanCache()
    stale_budget = StaleNeutralBudget(_STALE_NEUTRAL_REQUEUE_MAX_PER_TICK)
    run_budget = _ReconcileBudget(
        deadline=time.monotonic() + _DEADLINE_S,
        max_check_lists=_MAX_CHECK_LISTS,
    )
    for install_id in _from_this_ticks_start(installs, time.time()):
        if run_budget.exhausted():
            break
        # A tick reads every open PR's head check-runs, hundreds of charged
        # calls on a busy installation. Below the non-urgent share of the
        # budget it waits for a later tick so the reviews keep what is left;
        # a review it would requeue could not run on an empty budget anyway.
        if budget_is_low(install_id):
            log.info("check_run_reconcile_deferred_budget_low", extra={"install_id": install_id})
            continue
        inst_total, inst_swept, inst_failed = _reconcile_install(
            install_id, stale_budget, cache, run_budget,
        )
        total += inst_total
        total_swept += inst_swept
        failed += inst_failed
    _emit_stuck_check_run_metric(total_swept)
    log.info(
        "check_run_stale_neutral_tick",
        extra={
            "requeued": stale_budget.requeued, "deferred": stale_budget.deferred,
            "limit": stale_budget.limit,
        },
    )
    stop_reason = run_budget.stop_reason()
    log.info(
        "check_run_reconcile_tick_summary",
        extra={
            "total": total,
            "failed": failed,
            "swept": total_swept,
            "check_lists": run_budget.check_lists,
            "max_check_lists": run_budget.max_check_lists,
            "stopped_early": stop_reason is not None,
            "stop_reason": stop_reason,
            "deferred_repos": run_budget.deferred_repos,
            "deferred_prs": run_budget.deferred_prs,
        },
    )
    return total, failed
