"""Webhook → persona dispatch.

Routes GitHub events to active personas. Handles:
  - installation / installation_repositories: record + delete INST# rows
  - pull_request: iterates the persona registry (ADR-0010) — every
    registered persona whose `events` include pull_request dispatches
    through the uniform `dispatch_pull_request(ctx)` seam
  - issue_comment: the `/grug recheck` slash command, and the other
    `/grug` commands (`accept-removal` takes a stricter trust gate, #1405)
  - check_run / check_suite (`rerequested` only, grug#948): GitHub's own
    "Re-run" button - re-dispatches a synthetic pull_request event,
    scoped to just the rerequested persona for check_run, everyone
    enabled for check_suite
  - repository_ruleset: enforcement self-healing

Allowlist gate (Slice 5 #26): non-allowlisted installs no_op silently
BEFORE persona work runs. Defense-in-depth — App registration is
public but webhook never acts on PRs from non-allowlisted users.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import logging
import os
import re
import time
from concurrent.futures import (
    ALL_COMPLETED,
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from datetime import datetime
from typing import Any

from adapters.install_store import (
    delete_install_enforcement_cache,
    delete_installation,
    get_installation,
    get_repo_config,
    is_install_allowlisted,
    is_persona_enabled,
    is_persona_enabled_in_config,
    record_installation,
)
from adapters.pg_base import DatabaseUrlMissingError
import psycopg
from personas import registry as persona_registry

log = logging.getLogger("grug.webhook.dispatcher")
_GITHUB_PATH_COMPONENT_RE = re.compile(r"[A-Za-z0-9_.-]+\Z")


def _safe_github_path_component(value: object) -> bool:
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and _GITHUB_PATH_COMPONENT_RE.fullmatch(value) is not None
    )


def dispatch(
    event_name: str,
    payload: dict[str, Any],
    *,
    delivery_id: str = "",
    skip_personas: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Route a webhook event to its persona handlers. Returns audit dict.

    `delivery_id` is the GitHub `X-GitHub-Delivery` UUID; it is threaded
    to the pull_request handler so the async Elder offload (#272) can key
    its idempotency claim on it. Defaults to "" for non-PR events (which
    don't enqueue async work) and for older call sites/tests.

    `skip_personas` (grug#947): persona `spec.key`s to skip even though
    they are enabled and would otherwise match this event - the check-run
    reconciler's way of saying "this one already has a check-run for this
    head SHA, do not post a duplicate." Empty by default so ordinary
    webhook dispatch is unaffected; only the reconciler ever passes it.
    """
    if event_name == "installation":
        return _handle_installation(payload)
    if event_name == "installation_repositories":
        return _handle_installation_repositories(payload)
    if event_name == "pull_request":
        if payload.get("action") == "labeled":
            return _handle_grug_command_label(payload, delivery_id=delivery_id)
        return _handle_pull_request(
            payload, delivery_id=delivery_id, skip_personas=skip_personas,
        )
    if event_name == "issues":
        return _handle_issues(payload)
    if event_name == "sub_issues":
        return _handle_sub_issues(payload)
    if event_name == "issue_comment":
        return _handle_issue_comment(payload)
    if event_name == "pull_request_review_comment":
        return _handle_review_comment_reply(payload)
    if event_name == "check_run":
        return _handle_check_run(payload)
    if event_name == "check_suite":
        return _handle_check_suite(payload)
    if event_name == "repository_ruleset":
        return _handle_repository_ruleset(payload)
    return {"status": "no_op", "reason": f"no handler for event {event_name}"}


def _handle_installation(payload: dict[str, Any]) -> dict[str, str]:
    action = payload.get("action", "")
    install = payload.get("installation") or {}
    install_id = install.get("id")
    if not install_id:
        return {"status": "skip", "reason": "no installation.id"}

    if action == "deleted":
        delete_installation(int(install_id))
        return {"status": "recorded", "action": "deleted"}

    if action == "created":
        account = install.get("account") or {}
        sender = payload.get("sender") or {}
        installed_by = sender.get("id") or account.get("id")
        if not installed_by:
            return {"status": "skip", "reason": "no sender.id or account.id"}
        record_installation(
            install_id=int(install_id),
            account_login=account.get("login", ""),
            account_type=account.get("type", "User"),
            installed_by_user_id=int(installed_by),
        )

        if is_install_allowlisted(int(install_id)):
            _enforce_on_repos(int(install_id), payload.get("repositories") or [])

        return {"status": "recorded", "action": action}

    if action in {"new_permissions_accepted", "unsuspend"}:
        # Codex post-review #51 — preserve the original installer.
        # Sender on these events can be a different org admin than the
        # one who originally clicked Install. Overwriting installed_by
        # would shift allowlist resolution to a user who never agreed
        # to be the install owner.
        existing = get_installation(int(install_id))
        if not existing:
            # Edge case: we missed the `created` event somehow. Fall
            # back to record using sender so allowlist gate has SOME
            # owner to resolve against.
            account = install.get("account") or {}
            sender = payload.get("sender") or {}
            installed_by = sender.get("id") or account.get("id")
            if not installed_by:
                return {"status": "skip", "reason": "no sender.id or account.id"}
            record_installation(
                install_id=int(install_id),
                account_login=account.get("login", ""),
                account_type=account.get("type", "User"),
                installed_by_user_id=int(installed_by),
            )
            return {"status": "recorded", "action": f"{action}_backfill"}
        return {"status": "no_op", "reason": f"{action} ack — installer preserved"}

    return {"status": "no_op", "reason": f"installation action={action} unhandled"}


def _handle_installation_repositories(payload: dict[str, Any]) -> dict[str, Any]:
    """Repo-list change on an EXISTING install (grug#833). The install row
    already exists (`installation` created it) - this only needs to close
    the enforcement gap: a repo added here got zero `installation.created`
    treatment, so without this it sat ungated until the enforcement-gap
    monitor caught it (2026-08-08, a private fleet repo, promoted by
    hand in infra PR #2325). `repositories_removed` needs no action - a
    deleted/transferred-out repo's ruleset goes with it.

    Same allowlist gate as `_handle_installation`'s created path (Slice 5
    #26 defense-in-depth): a non-allowlisted install's repos are never
    auto-enforced, added or not."""
    install = payload.get("installation") or {}
    install_id = install.get("id")
    if not install_id:
        return {"status": "skip", "reason": "no installation.id"}

    action = payload.get("action", "")
    if action != "added":
        return {
            "status": "no_op",
            "reason": f"installation_repositories action={action} not gated",
        }

    added = payload.get("repositories_added") or []
    if is_install_allowlisted(int(install_id)):
        _enforce_on_repos(int(install_id), added)

    return {"status": "recorded", "action": "repositories_added", "count": len(added)}


def _handle_repository_ruleset(payload: dict[str, Any]) -> dict[str, str]:
    action = payload.get("action", "")
    # Any ruleset change makes a recorded confirmation stale.
    event_install_id = (payload.get("installation") or {}).get("id")
    event_repo_id = (payload.get("repository") or {}).get("id")
    if event_install_id and event_repo_id:
        _forget_enforcement(int(event_install_id), int(event_repo_id))
        _invalidate_shared_enforcement_cache(int(event_install_id), int(event_repo_id))
    if action != "deleted":
        return {"status": "no_op", "reason": f"repository_ruleset action={action} not gated"}

    ruleset = payload.get("repository_ruleset") or {}
    ruleset_name = ruleset.get("name", "")
    ruleset_id = ruleset.get("id")

    from github_rulesets_client import GRUG_RULESET_PREFIX  # type: ignore
    if not ruleset_name.startswith(GRUG_RULESET_PREFIX):
        return {"status": "no_op", "reason": "not grug-managed ruleset"}

    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    install_id = installation.get("id")
    repo_id = repo.get("id")
    owner = (repo.get("owner") or {}).get("login", "")
    repo_name = repo.get("name", "")
    default_branch = repo.get("default_branch", "main")

    if not all([install_id, repo_id, owner, repo_name]):
        return {"status": "skip", "reason": "incomplete_payload"}

    if not is_install_allowlisted(int(install_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}

    cfg = get_repo_config(int(install_id), int(repo_id))
    if not is_persona_enabled_in_config(cfg, "tpm"):
        log.info(
            "self_heal_skip_tpm_disabled",
            extra={"install_id": install_id, "repo": f"{owner}/{repo_name}"},
        )
        return {"status": "no_op", "reason": "tpm disabled for this repo"}

    if cfg.get("force_disable_enforcement", False):
        log.info(
            "self_heal_skip_force_disable",
            extra={"install_id": install_id, "repo": f"{owner}/{repo_name}"},
        )
        return {"status": "no_op", "reason": "force_disable_enforcement is set"}

    _heal_enforcement_on_repo(
        int(install_id), int(repo_id), owner, repo_name,
        default_branch, int(ruleset_id),
    )
    return {"status": "healed", "old_ruleset_id": str(ruleset_id)}


def _heal_enforcement_on_repo(
    install_id: int, repo_id: int, owner: str, repo_name: str,
    default_branch: str, old_ruleset_id: int,
) -> None:
    from github_app_auth import TokenPurpose, with_install_token_retry  # type: ignore
    from enforcement import heal_enforcement  # type: ignore

    try:
        with_install_token_retry(
            install_id,
            lambda token, o=owner, r=repo_name, db=default_branch, iid=install_id, rid=repo_id, old=old_ruleset_id: (
                heal_enforcement(token, o, r, db, iid, rid, old_ruleset_id=old)
            ),
            purpose=TokenPurpose.RULESET,
        )
    except Exception:
        _forget_enforcement(install_id, repo_id)
        log.warning(
            "self_heal_failed",
            extra={"install_id": install_id, "repo": f"{owner}/{repo_name}",
                   "old_ruleset_id": old_ruleset_id},
            exc_info=True,
        )


# (install_id, repo_id) -> (monotonic time, repo-config fingerprint) of the
# last ensure that came back `grug_managed` in this process. Every PR event
# used to list and read the repo's rulesets to confirm a gate that was
# already there, which made it one of the webhook's largest spenders of the
# installation's hourly budget. Only a real Grug-managed gate is recorded;
# any repository_ruleset event, a failed heal, or a changed repo config
# drops the record, and it lapses after a short TTL either way.
_ENFORCEMENT_CONFIRM_TTL_S = 600.0
_enforcement_confirmed_at: dict[tuple[int, int], tuple[float, str]] = {}


def _config_fingerprint(cfg: Any) -> str:
    return json.dumps(cfg, sort_keys=True, default=str)


def _forget_enforcement(install_id: int, repo_id: int) -> None:
    _enforcement_confirmed_at.pop((install_id, repo_id), None)


def _invalidate_shared_enforcement_cache(install_id: int, repo_id: int) -> None:
    """Best-effort invalidation of the shared grug_kv enforcement cache on
    repository_ruleset webhooks; store hiccups never break webhook handling."""
    try:
        delete_install_enforcement_cache(install_id, repo_id)
    except DatabaseUrlMissingError:
        log.debug(
            "enforcement_cache_store_unavailable",
            extra={"op": "delete", "install_id": install_id, "repo_id": repo_id},
        )
    except psycopg.Error as e:
        log.warning(
            "enforcement_cache_store_error",
            extra={
                "op": "delete",
                "install_id": install_id,
                "repo_id": repo_id,
                "kind": type(e).__name__,
            },
        )


def _ensure_enforcement_on_pr(
    install_id: int,
    repo_id: int,
    owner: str,
    repo_name: str,
    default_branch: str,
    *,
    repo_config: dict[str, Any] | None = None,
) -> None:
    """Best-effort enforcement creation on PR events (empty-repo bootstrap).

    A repo enrolled while empty defers enforcement at install time; the
    first PR is the moment the repo provably has commits, so this closes
    the gap then. Idempotent - ensure_enforcement no-ops when a gate
    already exists. Respects the operator opt-outs (tpm disabled /
    force_disable_enforcement): never gate an excluded repo. Never raises:
    a failure here must not block the persona reviews on this PR.
    """
    if repo_config is None:
        from psycopg import Error as PsycopgError  # type: ignore

        try:
            cfg = get_repo_config(install_id, repo_id)
        except PsycopgError:
            # Store outage: fail open (skip the ensure), never block PR reviews.
            # Narrow on purpose: a programming error in the config read itself
            # must surface, not hide behind the outage posture.
            log.warning(
                "pr_enforcement_config_read_failed",
                extra={"install_id": install_id, "repo": f"{owner}/{repo_name}"},
                exc_info=True,
            )
            return
    else:
        cfg = repo_config
    if not is_persona_enabled_in_config(cfg, "tpm"):
        return
    if cfg.get("force_disable_enforcement", False):
        return
    key = (install_id, repo_id)
    fingerprint = _config_fingerprint(cfg)
    record = _enforcement_confirmed_at.get(key)
    if record is not None and record[1] != fingerprint:
        _forget_enforcement(install_id, repo_id)
        record = None
    if record is not None and time.monotonic() - record[0] < _ENFORCEMENT_CONFIRM_TTL_S:
        return
    import github_budget  # type: ignore

    # Housekeeping, not a review: below the non-urgent share of the budget a
    # repo this process already saw Grug-managed waits for a later event, so
    # the reviews keep what is left. A repo never confirmed is enforced anyway.
    if record is not None and github_budget.budget_is_low(install_id):
        log.info(
            "pr_enforcement_deferred_budget_low",
            extra={"install_id": install_id, "repo": f"{owner}/{repo_name}"},
        )
        return
    from github_app_auth import TokenPurpose, with_install_token_retry  # type: ignore
    from enforcement import ensure_enforcement  # type: ignore

    try:
        state = with_install_token_retry(
            install_id,
            lambda token, o=owner, r=repo_name, db=default_branch, iid=install_id, rid=repo_id: (
                ensure_enforcement(token, o, r, db, iid, rid)
            ),
            purpose=TokenPurpose.RULESET,
        )
        if state == "grug_managed":
            _enforcement_confirmed_at[key] = (time.monotonic(), fingerprint)
        else:
            _forget_enforcement(install_id, repo_id)
    except Exception:
        _forget_enforcement(install_id, repo_id)
        log.warning(
            "pr_enforcement_ensure_failed",
            extra={"install_id": install_id, "repo": f"{owner}/{repo_name}"},
            exc_info=True,
        )


_DEFAULT_ENFORCE_MAX_WORKERS = 4
_MAX_ENFORCE_WORKERS = 6
_DEFAULT_ENFORCE_BUDGET_SECONDS = 6.5
_MAX_ENFORCE_BUDGET_SECONDS = 7.5
_ENFORCE_DRAIN_GRACE_SECONDS = 0.25


def _enforce_max_workers() -> int:
    """Resolve bounded worker count for inline installation enforcement."""
    raw = os.environ.get("GRUG_ENFORCE_MAX_WORKERS", "").strip()
    if not raw:
        return _DEFAULT_ENFORCE_MAX_WORKERS
    try:
        parsed = int(raw)
    except ValueError:
        return _DEFAULT_ENFORCE_MAX_WORKERS
    return max(1, min(parsed, _MAX_ENFORCE_WORKERS))


def _enforce_budget_seconds() -> float:
    """Resolve wall-clock budget for inline installation enforcement, strictly
    below GitHub's 10-second webhook ACK timeout."""
    raw = os.environ.get("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_ENFORCE_BUDGET_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_ENFORCE_BUDGET_SECONDS
    if parsed <= 0:
        return _DEFAULT_ENFORCE_BUDGET_SECONDS
    return min(parsed, _MAX_ENFORCE_BUDGET_SECONDS)


def _valid_enforce_targets(
    repositories: list[dict],
) -> list[tuple[int, str, str, str, str]]:
    targets: list[tuple[int, str, str, str, str]] = []
    for repo in repositories:
        repo_id = repo.get("id")
        full_name = repo.get("full_name", "")
        default_branch = repo.get("default_branch", "main")
        parts = full_name.split("/", 1)
        if len(parts) != 2 or not repo_id:
            continue
        owner, repo_name = parts
        targets.append((int(repo_id), full_name, owner, repo_name, default_branch))
    return targets


def _enforce_single_repo(
    install_id: int,
    target: tuple[int, str, str, str, str],
) -> None:
    """Best-effort ruleset enforcement + command label setup for one repo."""
    from botocore.exceptions import BotoCoreError, ClientError  # type: ignore
    from enforcement import ensure_enforcement  # type: ignore
    from github_app_auth import TokenPurpose, with_install_token_retry  # type: ignore
    from grug_command_labels import ensure_command_labels  # type: ignore
    import httpx  # type: ignore

    repo_id, full_name, owner, repo_name, default_branch = target
    try:
        with_install_token_retry(
            install_id,
            lambda token, o=owner, r=repo_name, db=default_branch, iid=install_id, rid=repo_id: (
                ensure_enforcement(token, o, r, db, iid, rid)
            ),
            purpose=TokenPurpose.RULESET,
        )
    except Exception:
        log.warning(
            "enforcement_create_failed",
            extra={"install_id": install_id, "repo": full_name},
            exc_info=True,
        )
    try:
        with_install_token_retry(
            install_id,
            lambda token, o=owner, r=repo_name: ensure_command_labels(token, o, r),
        )
    except (httpx.HTTPError, BotoCoreError, ClientError, RuntimeError) as e:
        log.warning(
            "grug_command_labels_ensure_failed",
            extra={"install_id": install_id, "repo": full_name,
                   "kind": type(e).__name__},
        )


def _log_failed_repos(
    install_id: int, done: set[Future[None]], names: dict[Future[None], str],
) -> None:
    """A future keeps an exception to itself, so a bug in a worker is logged here."""
    for future in done:
        error = future.exception()
        if error is not None:
            log.error(
                "enforcement_repo_failed",
                extra={"install_id": install_id, "repo": names[future],
                       "kind": type(error).__name__},
                exc_info=error,
            )


def _enforce_on_repos(install_id: int, repositories: list[dict]) -> None:
    """Best-effort parallel enforcement creation for repos in an install
    payload within a strict monotonic wall-clock budget."""
    targets = _valid_enforce_targets(repositories)
    if not targets:
        return

    workers = min(_enforce_max_workers(), len(targets))
    budget_s = _enforce_budget_seconds()
    drain_grace = min(_ENFORCE_DRAIN_GRACE_SECONDS, budget_s * 0.2)
    hard_deadline = time.monotonic() + budget_s
    schedule_deadline = hard_deadline - drain_grace

    next_idx = 0
    total = len(targets)
    completed_count = 0
    in_flight: set[Future[None]] = set()
    names: dict[Future[None], str] = {}
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        while next_idx < total or in_flight:
            while len(in_flight) < workers and next_idx < total:
                if time.monotonic() >= schedule_deadline:
                    break
                future = executor.submit(_enforce_single_repo, install_id, targets[next_idx])
                names[future] = targets[next_idx][1]
                in_flight.add(future)
                next_idx += 1
            if not in_flight:
                break
            remaining = schedule_deadline - time.monotonic()
            if remaining <= 0:
                drain_timeout = max(0.0, hard_deadline - time.monotonic())
                done, not_done = wait(
                    in_flight, timeout=drain_timeout, return_when=ALL_COMPLETED,
                )
                _log_failed_repos(install_id, done, names)
                completed_count += len(done)
                in_flight = set(not_done)
                break
            done, pending = wait(
                in_flight, timeout=remaining, return_when=FIRST_COMPLETED,
            )
            _log_failed_repos(install_id, done, names)
            completed_count += len(done)
            in_flight = set(pending)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    deferred_count = total - completed_count
    if deferred_count > 0:
        log.warning(
            "enforcement_inline_budget_exceeded",
            extra={
                "install_id": install_id,
                "completed_count": completed_count,
                "deferred_count": deferred_count,
            },
        )


def _persona_enabled_for_pr(
    spec: persona_registry.PersonaSpec,
    repo_config: dict[str, Any] | None,
) -> bool:
    if repo_config is None:
        return spec.missing_repo_policy == "enabled"
    return is_persona_enabled_in_config(repo_config, spec.key)


def _persona_blocking_for_pr(
    spec: persona_registry.PersonaSpec,
    repo_config: dict[str, Any] | None,
) -> bool:
    if spec.blocking_flag is None or repo_config is None:
        return spec.blocking_default
    return bool(repo_config.get(spec.blocking_flag, spec.blocking_default))


def _handle_pull_request(
    payload: dict[str, Any],
    *,
    delivery_id: str = "",
    skip_personas: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Returns either a short {status, reason} dict (allowlist or
    payload skip) OR an aggregated {status, personas: [...]} dict
    when at least one persona dispatched. The return-type union is
    intentional — dispatcher consumers only read `.get("status")` and
    optional list-shaped `.get("personas")`. Honest `dict[str, Any]`
    over the prior `dict[str, str]` + `# type: ignore`."""
    action = payload.get("action", "")
    # The union of every registered persona's actions ("closed" joined via
    # Warder, #471). Per-persona filtering happens in the loop; anything
    # outside the union no_ops early exactly as before.
    if not any(action in spec.actions for spec in persona_registry.REGISTRY):
        return {"status": "no_op", "reason": f"pull_request action={action} not gated"}

    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    head = pr.get("head") or {}

    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    head_sha = head.get("sha")
    pr_body = pr.get("body") or ""
    pr_number = pr.get("number")

    if not all([installation_id, owner, repo_name, head_sha, pr_number]):
        log.warning(
            "pull_request_payload_incomplete",
            extra={
                "installation_id": installation_id, "owner": owner,
                "repo_name": repo_name, "head_sha": head_sha,
                "pr_number": pr_number,
            },
        )
        return {"status": "skip", "reason": "incomplete_payload"}

    # Allowlist gate — defense-in-depth — non-allowlisted
    # installs no_op silently. Avoids any GitHub API calls (no install
    # token request, no check-run post) so we don't leak Grug presence
    # to repos whose installer hasn't been admin-approved.
    if not is_install_allowlisted(int(installation_id)):
        log.info(
            "allowlist_gate_skip",
            extra={
                "installation_id": installation_id,
                "owner": owner, "repo": repo_name, "pr_number": pr_number,
            },
        )
        return {"status": "no_op", "reason": "installer not allowlisted"}

    _ensure_command_labels_for_pr(
        int(installation_id), owner, repo_name,
    )

    # `get_repo_config` is already imported at module scope (top of file);
    # a function-local re-import would shadow it and silently defeat
    # `patch("dispatcher.get_repo_config")` in tests (#272).
    repo_id = repo.get("id")
    repo_config: dict[str, Any] | None = None

    # Empty-repo bootstrap: a repo enrolled while empty defers enforcement
    # creation at install time (see enforcement.ensure_enforcement) so the
    # first push isn't deadlocked by an unsatisfiable required check. The
    # first PR proves the repo has commits, so ensure the gate now -
    # idempotent when enforcement already exists. Respects the same opt-outs
    # as the ruleset self-heal (tpm disabled / force_disable): never gate a
    # repo the operator excluded. Best-effort: must not block the reviews.
    if repo_id is not None:
        repo_config = get_repo_config(int(installation_id), int(repo_id))
        _ensure_enforcement_on_pr(
            int(installation_id), int(repo_id), owner, repo_name,
            repo.get("default_branch") or "main",
            repo_config=repo_config,
        )

    # Registry dispatch loop (ADR-0010): every registered persona whose
    # events include pull_request dispatches from this handler on the
    # same event, producing INDEPENDENT verdicts. Registry order is
    # dispatch order (TPM first, Elder second). Each persona call is
    # isolated in its own try/except so a bug or import failure in one
    # doesn't 500 the webhook or starve the others (#185).
    results: list[dict[str, str]] = []
    # An UNEXPECTED exception escaping an ASYNC persona's dispatch is a
    # HANDOFF failure (the review was never durably enqueued) - unlike an
    # inline persona's publish, swallowing it into a 200 marks the delivery
    # successful and hides it from the 15-minute replay poller. We run every
    # persona for isolation, then re-raise the first async-handoff error AFTER
    # the loop so GitHub records a failed delivery for that poller. GitHub does
    # not automatically retry webhook failures.
    async_handoff_error: Exception | None = None
    for spec in persona_registry.REGISTRY:
        if "pull_request" not in spec.events:
            continue
        if action not in spec.actions:
            # e.g. Warder only wakes on "closed"; the update personas
            # don't. Silent skip - costs no store read, not a disable.
            continue
        if spec.key in skip_personas:
            # grug#947: the reconciler already found a check-run for this
            # persona on this head SHA - dispatching again would duplicate
            # it (post_check_run has no server-side dedup; see its
            # docstring). Not a disable, so it gets its own reason.
            log.info(
                "persona_reconcile_skip_already_present",
                extra={
                    "installation_id": installation_id,
                    "owner": owner, "repo": repo_name, "pr_number": pr_number,
                    "persona": spec.key,
                },
            )
            continue

        if not _persona_enabled_for_pr(spec, repo_config):
            # Distinguishable from "persona ran and found nothing."
            log.info(
                "persona_disabled_skip",
                extra={
                    "installation_id": installation_id,
                    "owner": owner, "repo": repo_name, "pr_number": pr_number,
                    "persona": spec.key,
                    "reason": "no_repo_id" if repo_config is None else "toggle_off",
                },
            )
            continue

        # Future-persona edge (unreachable with today's registry): a
        # persona with missing_repo_policy="enabled" AND a blocking_flag
        # dispatches with blocking_default on a missing repo_id - the
        # cfg read above needs the id. Deliberate, not an oversight.
        blocking = _persona_blocking_for_pr(spec, repo_config)

        # Each persona gets its OWN deep copy of the payload (audit #477
        # H2 / codex peer-review): the isolation guarantee is structural,
        # not by-convention, so a future persona that mutates ctx.payload
        # (normalize/redact/pop) cannot corrupt what later personas - or
        # Elder's async enqueue - receive. N deep copies of one webhook
        # payload on the ACK path is negligible vs the LLM enqueue it
        # already does; correctness over the micro-cost.
        ctx = persona_registry.PullRequestContext(
            installation_id=int(installation_id),
            owner=owner,
            repo_name=repo_name,
            head_sha=head_sha,
            pr_number=int(pr_number),
            pr_body=pr_body,
            payload=copy.deepcopy(payload),
            delivery_id=delivery_id,
            blocking=blocking,
            repo_config=dict(repo_config) if repo_config is not None else None,
        )
        try:
            module = importlib.import_module(spec.dispatch_module)
            results.append(module.dispatch_pull_request(ctx))
        except Exception as e:  # noqa: BLE001 - per-persona isolation guard
            # Isolate so one persona's failure never starves the others
            # (#185). delivery_id + kind keep the log correlatable to the
            # GitHub delivery GUID. For an INLINE persona this 200s (a replay
            # could duplicate its already-done publish); for an ASYNC persona
            # it is a dropped handoff and we re-raise below.
            log.error(
                "persona_dispatch_unhandled",
                extra={
                    "installation_id": installation_id,
                    "owner": owner, "repo": repo_name, "pr_number": pr_number,
                    "persona": spec.key,
                    "delivery_id": delivery_id,
                    "head_sha": head_sha[:8],
                    "kind": type(e).__name__,
                    "dispatch_style": spec.dispatch_style,
                },
                exc_info=True,
            )
            results.append({"persona": spec.key, "result": "unhandled_error"})
            if spec.dispatch_style == "async" and async_handoff_error is None:
                async_handoff_error = e

    if async_handoff_error is not None:
        # Re-raise so GitHub records the delivery as failed. The poller replays
        # failed deliveries every 15 minutes; GitHub itself does not retry.
        # Inline personas already ran and may republish on replay; that rare
        # duplicate is preferable to losing Elder's durable handoff. The
        # enqueue-returns-False path is only the local-thread compatibility
        # path; durable enqueue errors raise before that boolean result.
        raise async_handoff_error

    if not results:
        return {"status": "no_op", "reason": "all personas disabled"}
    return {"status": "dispatched", "personas": results}


def _ensure_command_labels_for_pr(installation_id: int, owner: str, repo_name: str) -> None:
    """Make the command labels available in existing installs as PRs arrive."""
    import httpx  # type: ignore
    from botocore.exceptions import BotoCoreError, ClientError  # type: ignore
    from github_app_auth import with_install_token_retry  # type: ignore
    from grug_command_labels import ensure_command_labels  # type: ignore

    if not _safe_github_path_component(owner) or not _safe_github_path_component(repo_name):
        log.warning("grug_command_labels_invalid_repo_coordinate")
        return
    try:
        with_install_token_retry(
            installation_id,
            lambda token: ensure_command_labels(token, owner, repo_name),
        )
    except (httpx.HTTPError, BotoCoreError, ClientError, RuntimeError) as e:
        log.warning(
            "grug_command_labels_ensure_failed",
            extra={"installation_id": installation_id, "repo": f"{owner}/{repo_name}",
                   "kind": type(e).__name__},
        )


def _label_command_id(delivery_id: str) -> int:
    """Stable positive id for deduping one label webhook delivery."""
    digest = hashlib.sha256(delivery_id.encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)) or 1


def _remove_command_label(
    installation_id: int, owner: str, repo_name: str, pr_number: int, label_name: str,
) -> bool:
    """Remove one trigger label so a later add can enqueue another command."""
    if not _safe_github_path_component(owner) or not _safe_github_path_component(repo_name):
        return False
    import httpx  # type: ignore
    from urllib.parse import quote as _q
    from botocore.exceptions import BotoCoreError, ClientError  # type: ignore

    from github_app_auth import with_install_token_retry  # type: ignore

    def _delete(token: str) -> bool:
        response = httpx.delete(
            f"https://api.github.com/repos/{_q(owner, safe='')}/"
            f"{_q(repo_name, safe='')}/issues/{int(pr_number)}/labels/{_q(label_name, safe='')}",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        return response.status_code in (200, 204, 404)

    try:
        return bool(with_install_token_retry(installation_id, _delete))
    except (httpx.HTTPError, BotoCoreError, ClientError, RuntimeError) as e:
        log.warning(
            "grug_command_label_remove_failed",
            extra={"installation_id": installation_id, "repo": f"{owner}/{repo_name}",
                   "pr_number": pr_number, "label": label_name, "kind": type(e).__name__},
        )
        return False


def _handle_grug_command_label(
    payload: dict[str, Any], *, delivery_id: str,
) -> dict[str, str]:
    """Route two PR label triggers through the comment command gates."""
    label = payload.get("label") or {}
    label_name = str(label.get("name") or "")
    verb = {"grug:improve": "improve", "grug:recheck": "recheck"}.get(label_name)
    if verb is None:
        return {"status": "no_op", "reason": "pull_request labeled event is not a Grug command"}
    if not delivery_id:
        return {"status": "skip", "reason": "missing webhook delivery id"}

    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    pr_number = pr.get("number")
    if not all([installation_id, owner, repo_name, pr_number]):
        return {"status": "skip", "reason": "incomplete pull_request label payload"}
    if not _safe_github_path_component(owner) or not _safe_github_path_component(repo_name):
        return {"status": "skip", "reason": "invalid repository coordinates"}
    if not is_install_allowlisted(int(installation_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}

    synthetic = {
        "action": "created",
        "issue": {
            "number": int(pr_number),
            "user": pr.get("user") or {},
            "pull_request": {"url": (pr.get("_links") or {}).get("self", {}).get("href", "")},
        },
        "comment": {"id": _label_command_id(delivery_id), "body": f"/grug {verb}"},
        "repository": repo,
        "installation": installation,
        "sender": payload.get("sender") or {},
        "_grug_label_trigger": True,
    }
    try:
        result = _handle_issue_comment(synthetic)
    finally:
        removed = _remove_command_label(
            int(installation_id), owner, repo_name, int(pr_number), label_name,
        )
    if not removed:
        return {"status": "skip", "reason": "command label could not be removed"}
    return {**result, "trigger": "label"}


# NOTE (#465, ADR-0010): the former `_dispatch_tpm` body lives in
# `personas/tpm/webhook_dispatch.py`, and the former Elder enqueue block
# in `personas/code_reviewer/webhook_dispatch.py` — the registry loop
# above resolves each persona's module from its PersonaSpec. The Elder
# review itself still executes off the ACK path via
# `async_dispatch.run_elder_job` (#272), which calls
# `dispatch_code_review` directly with its own broad final-guard.


# Closes #2 — `/grug recheck` slash command. PR comments containing
# the trigger phrase re-fire DoR check without requiring an empty commit.
# Trigger surface is `issue_comment` event (PR comments arrive there too,
# distinguished by `issue.pull_request` truthy). Author-or-collaborator
# auth check stops drive-by spam. The verb is parsed by
# `grug_commands.parse_command`.
# Author-only roles that satisfy the auth gate. PR author is implicit
# (sender.login == pr.user.login). Collaborator perms come from
# `permission` field on `GET /repos/{o}/{r}/collaborators/{u}/permission`.
_AUTHORIZED_ROLES = {"admin", "maintain", "write"}

# grug#1270: below this fraction of the installation's hourly GitHub
# budget, an Elder re-run is held back until the window resets instead of
# spending what is left and getting 403'd on the way. A burst of commands
# (14 PRs in two minutes on 2026-10-18) must not eat the whole budget at
# once - the commands after the wall were the ones that got dropped.
_LOW_BUDGET_FRACTION = 0.10

# grug#1445: the App bot logins the owner allows to run Elder re-run commands
# (/grug improve / resume / review) on a PR they did not author. Read from the
# GRUG_ALLOWED_APP_BOT_LOGINS env var (comma/whitespace separated, lower cased).
# An App login has no collaborator permission record, so the lookup would fail;
# an App the owner installed and listed here runs Elder re-runs like a write
# collaborator. Empty = no bots allowed (feature off, safe to deploy).
_ALLOWED_APP_BOT_LOGINS_ENV = "GRUG_ALLOWED_APP_BOT_LOGINS"


def _allowed_app_bot_logins() -> frozenset[str]:
    """The configured allowed App bot logins, lower cased."""
    raw = os.getenv(_ALLOWED_APP_BOT_LOGINS_ENV, "")
    return frozenset(name.lower() for name in raw.replace(",", " ").split())


def _budget_reset_epoch(install_id: int) -> float:
    """The epoch second the installation's GitHub budget resets at, when
    the budget is too low to spend on another re-run.

    0 when there is budget left, and 0 when the budget cannot be read -
    an unreadable budget must never block a command (grug#1270)."""
    from github_app_auth import core_rate_limit, with_install_token_retry  # type: ignore

    try:
        budget = with_install_token_retry(install_id, core_rate_limit)
    except Exception as e:  # noqa: BLE001 - an unreadable budget is not a full one
        log.warning(
            "grug_command_budget_unreadable",
            extra={"installation_id": install_id, "kind": type(e).__name__},
        )
        return 0.0
    if not budget:
        return 0.0
    remaining, limit, reset = budget
    if limit <= 0 or remaining >= limit * _LOW_BUDGET_FRACTION:
        return 0.0
    return float(reset)


def _sender_is_allowed_app_bot(sender_type: str, sender_login: str) -> bool:
    """True when the commenter is a Bot from an allowed App on this owner.

    An App login such as loom-brain[bot] is not a collaborator and has no
    permission record, so the collaborator lookup fails for it. An App the
    owner installed and listed here runs Elder re-run commands like a write
    collaborator instead."""
    return (
        str(sender_type or "").lower() == "bot"
        and sender_login.lower() in _allowed_app_bot_logins()
    )


def _actor_has_write(
    installation_id: int,
    owner: str,
    repo_name: str,
    sender_login: str,
    *,
    allow_author: bool = False,
    pr_author_login: str = "",
) -> bool | None:
    """Fetch the sender's collaborator permission for the repo.

    Returns True if the sender has an authorized role (admin/maintain/write),
    or if allow_author is True and sender_login == pr_author_login.
    Returns False if they have a non-authorized role.
    Returns None if the permission lookup failed (HTTP error or transport
    error) - the caller decides whether to skip or no-op.

    Encapsulates the shared trust gate used by both /grug recheck and the
    learnings reply handler. The allow_author flag controls the author
    short-circuit: /grug recheck auto-trusts the PR author (harmless),
    while the learnings handler always requires write+ (corpus-poisoning
    guard ADR-0020).
    """
    # Author short-circuit: if allow_author is True and the sender is the
    # PR author, auto-trust without an API call. Used by /grug recheck
    # (an author re-running their own PR is harmless). The learnings
    # handler passes allow_author=False so fork authors are always checked.
    if allow_author and sender_login == pr_author_login:
        return True
    perm = _actor_permission(installation_id, owner, repo_name, sender_login)
    if perm is None:
        return None
    return perm in _AUTHORIZED_ROLES


def _actor_permission(
    installation_id: int, owner: str, repo_name: str, sender_login: str,
) -> str | None:
    """The sender's collaborator permission on the repo ("admin", "write",
    ...), or None when the lookup failed with an HTTP error. A transport
    error raises httpx.RequestError for the caller to classify (F-01)."""
    from urllib.parse import quote as _q
    from github_app_auth import with_install_token_retry  # type: ignore
    import httpx  # type: ignore

    def _check_perm(token: str) -> str:
        r = httpx.get(
            f"https://api.github.com/repos/{_q(owner, safe='')}/"
            f"{_q(repo_name, safe='')}/collaborators/"
            f"{_q(sender_login, safe='')}/permission",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        r.raise_for_status()
        return str((r.json() or {}).get("permission", "") or "")

    try:
        return with_install_token_retry(int(installation_id), _check_perm)
    except httpx.HTTPStatusError as e:
        log.warning(
            "perm_lookup_failed",
            extra={"sender": sender_login, "status": e.response.status_code},
        )
        return None


def _pr_commit_logins(
    installation_id: int, owner: str, repo_name: str, pr_number: int,
) -> frozenset[str] | None:
    from pr_commits import pr_commit_logins  # type: ignore

    return pr_commit_logins(installation_id, owner, repo_name, pr_number)


def _handle_issues(payload: dict[str, Any]) -> dict[str, str]:
    """Chief's ISSUE-time DoR advisory (epic #654 sibling; first non-PR
    review surface grug has ever had).

    Deliberately NOT routed through the REGISTRY loop. That loop is
    PR-shaped end to end - it filters `spec.actions` against
    `PR_UPDATE_ACTIONS`, builds a `PullRequestContext`, and calls
    `dispatch_pull_request(ctx)`. This is a new SURFACE for an existing
    persona (Chief already owns DoR), not a new persona, and there is
    exactly one of them. Generalising the registry to a second event
    shape on the first instance would be inventing a seam before the
    rule of three; the second issue-time persona is when that pays.

    Gated by its OWN flag rather than `tpm_enabled`. Chief being on for
    pull requests must NOT silently start commenting on every issue in
    the repo - that is a surprise, and a noisy one. Default OFF.
    """
    action = payload.get("action", "")
    # `opened` is the moment the advice is cheapest. `edited` is what makes
    # it self-healing: the author fixes the body and the SAME comment is
    # refreshed or cleared in place (see issue_dor's marker handling).
    if action not in ("opened", "edited"):
        return {"status": "no_op", "reason": f"issues action={action} not gated"}

    issue = payload.get("issue") or {}
    # An `issues` event never fires for a PR, but a payload carrying
    # `pull_request` would mean GitHub changed that; refuse rather than
    # double-comment alongside the PR-time DoR check.
    if issue.get("pull_request"):
        return {"status": "no_op", "reason": "issues event on a PR"}

    out = _run_issue_dor_for(
        payload.get("installation") or {}, payload.get("repository") or {},
        issue, refresh_only=False,
    )
    # A body edit can add or drop `Part of #<epic>`, which flips the `which
    # epic` row on every PR naming this ticket. A title or label edit cannot
    # change that line, so only a body change re-runs Chief.
    if action == "edited" and "body" in (payload.get("changes") or {}):
        out = {**out, **_recheck_chief_for_ticket(
            payload.get("installation") or {}, payload.get("repository") or {},
            [issue.get("number")],
        )}
    return out


def _handle_sub_issues(payload: dict[str, Any]) -> dict[str, str]:
    """A sub-issue link added or removed: refresh Chief's issue-time advisory
    on the issue whose epic membership just changed (grug#1035).

    `parent_issue_*` is delivered for the CHILD, whose `epic` line may now
    clear or return. `sub_issue_*` is delivered for the PARENT, which becomes
    or stops being an epic by gaining or losing children. Refresh-only: a link
    event may edit or clear an advisory Chief already posted, never start one.

    Needs the App subscribed to "Sub issues" events
    (docs/HITL_PREREQUISITES.md). Without that, GitHub never delivers this and
    the advisory refreshes only on the next `issues.edited`.
    """
    action = payload.get("action", "")
    if action in ("parent_issue_added", "parent_issue_removed"):
        issue = payload.get("sub_issue") or {}
        repo = payload.get("sub_issue_repo") or payload.get("repository") or {}
    elif action in ("sub_issue_added", "sub_issue_removed"):
        issue = payload.get("parent_issue") or {}
        repo = payload.get("parent_issue_repo") or payload.get("repository") or {}
    else:
        return {"status": "no_op", "reason": f"sub_issues action={action} not gated"}
    if issue.get("pull_request"):
        return {"status": "no_op", "reason": "sub_issues event on a PR"}
    out = _run_issue_dor_for(
        payload.get("installation") or {}, repo, issue, refresh_only=True,
    )
    # The same membership change flips Chief's `which epic` row on every PR
    # naming this issue. Separate from the advisory and its flag: Chief on
    # the PR is on by default, the issue-time advisory is not.
    return {**out, **_recheck_chief_for_ticket(
        payload.get("installation") or {}, repo, [issue.get("number")],
    )}


# At most this many open PRs get Chief re-run per ticket event: one ticket is
# normally named by one PR, and each re-run costs what `/grug recheck` costs.
_TICKET_RECHECK_MAX_PRS = 5


def _ticket_numbers(values: list[Any]) -> set[int]:
    """The integer issue numbers in `values`, dropping anything unparseable."""
    numbers: set[int] = set()
    for value in values:
        try:
            numbers.add(int(value))
        except (TypeError, ValueError):
            continue
    return numbers


def _ticket_recheck_blocked(installation_id: Any, repo_id: Any) -> str | None:
    """Why the ticket-change Chief re-run must not run here, or None.

    Chief (tpm) on the PR is the gate, not `issue_dor_enabled`: that flag is
    the issue-time advisory's, and Chief on the PR does not depend on it."""
    if not is_install_allowlisted(int(installation_id)):
        return "no_op: installer not allowlisted"
    if repo_id is None:
        return "no_op: no repo_id"
    if not is_persona_enabled(int(installation_id), int(repo_id), "tpm"):
        return "no_op: tpm disabled for this repo"
    return None


def _open_prs_naming(
    installation_id: int, owner: str, repo_name: str, numbers: set[int],
) -> list[dict[str, Any]]:
    """The open PRs whose body names one of `numbers`: one list call (the 50
    most recently updated, the self-heal pass's own call), matched with the
    same extractor the `which epic` check uses. Raises on a list failure."""
    import chief_self_heal  # local import: module attribute, so tests can fake the list
    from github_app_auth import with_install_token_retry  # type: ignore
    from personas.tpm.dor_checks import named_ticket_numbers  # type: ignore

    prs = with_install_token_retry(
        installation_id,
        lambda token: chief_self_heal._list_recent_open_prs(token, owner, repo_name),
    ) or []
    return [
        pr for pr in prs
        if pr.get("number") and (pr.get("head") or {}).get("sha")
        and numbers.intersection(named_ticket_numbers(pr.get("body") or ""))
    ]


def _recheck_chief_on_pr(
    installation_id: int, repo_id: int, owner: str, repo_name: str, pr: dict[str, Any],
    coords: dict[str, Any],
) -> bool:
    """Re-run Chief on one PR through `run_chief_recheck`. Returns whether it
    published; never raises, so one PR cannot stop the rest."""
    from personas.publish_check import PUBLISH_FAILED  # type: ignore
    from personas.tpm.persona import is_trusted_operator  # type: ignore

    pr_number = int(pr["number"])
    head_sha = str(pr["head"]["sha"])
    try:
        _, result_map = run_chief_recheck(
            installation_id=installation_id, repo_id=repo_id, owner=owner, repo=repo_name,
            head_sha=head_sha, pr_number=pr_number,
            pr_body=pr.get("body") or "",
            author_trusted=is_trusted_operator(pr),
        )
        if result_map.get("result") == PUBLISH_FAILED:
            raise RuntimeError("chief publish failed")
    except Exception as e:  # noqa: BLE001 - one PR must not stop the rest
        log.warning("chief_ticket_recheck_failed",
                    extra={**coords, "pr_number": pr_number,
                           "head_sha": head_sha[:8], "kind": type(e).__name__})
        return False
    return True


def _recheck_chief_for_ticket(
    installation: dict[str, Any],
    repo: dict[str, Any],
    issue_numbers: list[Any],
) -> dict[str, str]:
    """Re-run Chief on the open PRs whose body names one of `issue_numbers`.

    The `which epic` row is blocking, and its documented fix (make the ticket
    a sub-issue of an epic, or write `Part of #N` in it) changes the TICKET.
    Without this the PR keeps its red Chief until its body is edited or
    someone comments `/grug recheck`, and the self-heal pass does not help
    because the head SHA already has a Chief run.

    Gated by `_ticket_recheck_blocked`; PRs found by `_open_prs_naming`; at
    most `_TICKET_RECHECK_MAX_PRS` of them re-run through the same
    `run_chief_recheck` `/grug recheck` calls, each best-effort. Never
    raises: the result is one `chief_recheck` audit key the caller merges in.
    """
    numbers = _ticket_numbers(issue_numbers)
    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    if not numbers or not all([installation_id, owner, repo_name]):
        return {"chief_recheck": "skip: incomplete payload"}

    coords = {"installation_id": installation_id, "owner": owner,
              "repo": repo_name, "tickets": sorted(numbers)}
    try:
        blocked = _ticket_recheck_blocked(installation_id, repo.get("id"))
        if blocked:
            return {"chief_recheck": blocked}
        matched = _open_prs_naming(int(installation_id), owner, repo_name, numbers)
    except Exception as e:  # noqa: BLE001 - a webhook 500 is never redelivered
        log.warning("chief_ticket_recheck_failed",
                    extra={**coords, "stage": "list_prs", "kind": type(e).__name__})
        return {"chief_recheck": "skip: open PR list failed"}

    results = [
        _recheck_chief_on_pr(int(installation_id), int(repo["id"]), owner, repo_name, pr, coords)
        for pr in matched[:_TICKET_RECHECK_MAX_PRS]
    ]
    rechecked = sum(results)
    failed = len(results) - rechecked
    log.info("chief_ticket_rechecked",
             extra={**coords, "matched": len(matched), "rechecked": rechecked,
                    "failed": failed})
    return {"chief_recheck": (
        f"rechecked {rechecked}, failed {failed} of {len(matched)} open PR(s) "
        f"naming #{sorted(numbers)}"
    )}


def _run_issue_dor_for(
    installation: dict[str, Any],
    repo: dict[str, Any],
    issue: dict[str, Any],
    *,
    refresh_only: bool,
) -> dict[str, str]:
    """The gates and the call shared by `issues` and `sub_issues`: an
    allowlisted install, a known repo id, and the repo's own
    `issue_dor_enabled` flag, then Chief's advisory for this one issue with
    the epic facts read under the same token."""
    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    repo_id = repo.get("id")
    issue_number = issue.get("number")

    if not all([installation_id, owner, repo_name, issue_number]):
        log.warning(
            "issues_payload_incomplete",
            extra={"installation_id": installation_id, "owner": owner,
                   "repo": repo_name, "issue_number": issue_number},
        )
        return {"status": "skip", "reason": "incomplete issues payload"}

    if not is_install_allowlisted(int(installation_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}

    # Unlike Chief's PR path (missing_repo_policy="enabled" - a missing id
    # must not skip DoR), a missing repo_id here means SKIP: this surface
    # writes a public comment, and defaulting a write-enabled surface ON
    # for a malformed payload is the wrong direction to fail.
    if repo_id is None:
        return {"status": "no_op", "reason": "no repo_id - issue DoR fails closed"}
    if not get_repo_config(int(installation_id), int(repo_id)).get(
        "issue_dor_enabled", False
    ):
        return {"status": "no_op", "reason": "issue_dor_enabled off for repo"}

    from github_app_auth import with_install_token_retry  # type: ignore
    from personas.tpm.issue_dor import run_issue_dor
    from personas.tpm.issue_fetcher import issue_facts

    body = issue.get("body") or ""
    return with_install_token_retry(
        int(installation_id),
        lambda token: run_issue_dor(
            token, owner, repo_name, int(issue_number), body,
            fetch_facts=lambda n: issue_facts(token, owner, repo_name, n),
            refresh_only=refresh_only,
        ),
    ) or {"status": "skip", "reason": "token acquisition failed"}


def _defer_grug_command(
    *, cmd, installation_id: int, owner: str, repo_name: str, pr_number: int,
    comment_id: int, token_fn, defer_until: float, commented_at: float = 0.0,
) -> dict[str, str]:
    """Hand the command to the interactive lane with a `not_before`.

    The command is KEPT, not dropped: the re-run goes back on the queue for
    the moment the installation's GitHub budget resets, and the reader is
    told it is deferred. A command that vanishes looks exactly like a
    command that worked and did nothing (grug#1270)."""
    from interactive import run_command  # type: ignore

    return run_command(
        cmd.verb, cmd.arg, install_id=installation_id, owner=owner,
        repo=repo_name, pr_number=pr_number, comment_id=comment_id,
        token_fn=token_fn, defer_until=defer_until, commented_at=commented_at,
    )


def _defer_if_budget_spent(
    *, cmd, installation_id: int, owner: str, repo_name: str, pr_number: int,
    comment_id: int, token_fn, reset_epoch: float = 0.0, commented_at: float = 0.0,
) -> dict[str, str] | None:
    """The deferred command when the installation's GitHub budget is spent,
    else None.

    `reset_epoch` is when the budget resets - read from the budget itself
    when it is known, or from a rate-limited response. Elder re-runs are
    the ones deferred: they are the expensive ones, and a command that
    cannot run must be KEPT (grug#1270)."""
    from grug_commands import ELDER_RERUN_VERBS  # type: ignore

    if cmd.verb not in ELDER_RERUN_VERBS:
        return None
    if reset_epoch <= 0:
        reset_epoch = _budget_reset_epoch(installation_id)
    if reset_epoch <= 0:
        return None
    log.warning(
        "grug_command_deferred_rate_limited",
        extra={
            "installation_id": installation_id,
            "repo": f"{owner}/{repo_name}",
            "pr": pr_number,
            "verb": cmd.verb,
            "reset_epoch": int(reset_epoch),
        },
    )
    return _defer_grug_command(
        cmd=cmd, installation_id=installation_id, owner=owner,
        repo_name=repo_name, pr_number=pr_number, comment_id=comment_id,
        token_fn=token_fn, defer_until=reset_epoch, commented_at=commented_at,
    )


def _comment_epoch(comment: dict[str, Any]) -> float:
    """When a comment was written, in epoch seconds; 0 when it does not say."""
    try:
        return datetime.fromisoformat(
            str(comment.get("created_at") or "").replace("Z", "+00:00"),
        ).timestamp()
    except ValueError:
        return 0.0


def _enqueue_walkthrough_for_pr(
    pr: dict[str, Any], *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, comment_id: int,
) -> str:
    """Enqueue one Teller walkthrough for the PR a `/grug walkthrough`
    named. No `labeled` pull_request action is dispatched, so without this
    the opt-in would wait for the next push. Returns `queued` or
    `enqueue_failed`; a failed enqueue gets the same durable self-recover
    the pull_request path uses."""
    from async_dispatch import enqueue_walkthrough_review, self_recover_review  # lazy: webhook-only

    base_repo = (pr.get("base") or {}).get("repo") or {}
    payload = {
        "action": "walkthrough_command",
        "pull_request": {**pr, "number": int(pr_number)},
        "repository": {
            "owner": {"login": owner},
            "name": repo_name,
            "private": base_repo.get("private"),
        },
        "installation": {"id": int(installation_id)},
    }
    delivery_id = f"grug-walkthrough-{int(pr_number)}-{int(comment_id)}"
    if enqueue_walkthrough_review(payload=payload, delivery_id=delivery_id, blocking=False):
        return "queued"
    self_recover_review(payload, delivery_id, persona="walkthrough")
    log.error(
        "walkthrough_command_enqueue_failed",
        extra={
            "installation_id": installation_id,
            "owner": owner,
            "repo": repo_name,
            "pr_number": pr_number,
            "delivery_id": delivery_id,
        },
    )
    return "enqueue_failed"


def _handle_grug_walkthrough(
    pr: dict[str, Any], *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, comment_id: int, token_fn,
) -> dict[str, str]:
    """Handle `/grug walkthrough` - add the opt-in label, then enqueue the
    walkthrough for the PR's current head.

    The label `grug:walkthrough` keeps the walkthrough running on later
    pushes. Idempotent - adding an existing label is a no-op. A label
    failure enqueues nothing: the opt-in did not land.
    """
    import httpx  # type: ignore
    from urllib.parse import quote as _q

    def _add_label(token: str) -> dict[str, Any]:
        r = httpx.post(
            f"https://api.github.com/repos/{_q(owner, safe='')}/"
            f"{_q(repo_name, safe='')}/issues/{int(pr_number)}/labels",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            json={"labels": ["grug:walkthrough"]},
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    try:
        token_fn(_add_label)
    except httpx.HTTPStatusError as e:
        log.warning(
            "grug_walkthrough_label_failed",
            extra={
                "installation_id": installation_id,
                "owner": owner,
                "repo": repo_name,
                "pr_number": pr_number,
                "status": e.response.status_code,
            },
        )
        return {"status": "skip", "reason": "label_add_failed"}
    except httpx.RequestError as e:
        log.warning(
            "grug_walkthrough_label_transport_failed",
            extra={
                "installation_id": installation_id,
                "owner": owner,
                "repo": repo_name,
                "pr_number": pr_number,
                "kind": type(e).__name__,
            },
        )
        return {"status": "skip", "reason": "label_add_transport_failed"}

    log.info(
        "grug_walkthrough_opt_in",
        extra={
            "installation_id": installation_id,
            "owner": owner,
            "repo": repo_name,
            "pr_number": pr_number,
        },
    )
    result = _enqueue_walkthrough_for_pr(
        pr, installation_id=installation_id, owner=owner, repo_name=repo_name,
        pr_number=pr_number, comment_id=comment_id,
    )
    return {"status": "ok", "trigger": "walkthrough", "result": result}


def _answer_pr_fetch_failed(
    cmd, *, installation_id: int, owner: str, repo_name: str, pr_number: int,
) -> None:
    """Answer a review re-run command whose PR could not be read (grug#1430).

    Without the PR there is no head to queue against, so the command cannot
    be kept; it is answered instead of vanishing, which is what made people
    fire the same command again. Other verbs keep their own handling."""
    from grug_commands import BOT_RERUN_VERBS  # type: ignore

    if cmd.verb not in BOT_RERUN_VERBS:
        return
    from github_app_auth import with_install_token_retry  # type: ignore
    from interactive import _reply  # type: ignore

    _reply(
        lambda fn: with_install_token_retry(installation_id, fn),
        owner, repo_name, pr_number,
        f"Grug could not read this PR from GitHub, so the command was not "
        f"queued. Comment `/grug {cmd.verb}` again.",
    )


def _answer_recheck_outcome(*, installation_id: int, owner: str, repo_name: str,
                            pr_number: int, comment_id: int, failure: str = "") -> None:
    """Acknowledge an App recheck or explain why its result could not be published."""
    if not comment_id:
        return
    from github_app_auth import with_install_token_retry  # type: ignore
    from interactive import _react, _reply  # type: ignore

    def token_fn(fn):
        return with_install_token_retry(installation_id, fn)

    try:
        if not failure and _react(token_fn, owner, repo_name, comment_id, "+1"):
            return
        message = (
            f"Chief could not complete the recheck: {failure}. Comment `/grug recheck` again."
            if failure else "Chief completed the recheck. See the check result on this pull request."
        )
        if not _reply(token_fn, owner, repo_name, pr_number, message):
            log.warning("recheck_ack_failed", extra={"pr_number": pr_number})
    except (RuntimeError, ValueError) as error:
        # The token may be unavailable even though the review itself completed.
        log.warning("recheck_ack_failed", extra={"pr_number": pr_number, "kind": type(error).__name__})


def _refuse_accept(
    reason: str, *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, comment_id: object, permission: str = "",
    association: str = "",
) -> None:
    """Tell the commenter once why `/grug accept-removal` was refused."""
    from accept_removal import refuse_removal  # type: ignore
    from github_app_auth import with_install_token_retry  # type: ignore

    refuse_removal(
        reason, owner=owner, repo=repo_name, pr_number=pr_number,
        comment_id=comment_id, permission=permission, association=association,  # type: ignore[arg-type]
        token_fn=lambda fn: with_install_token_retry(installation_id, fn),
    )


# Why a re-run command was not run, as its refusal says it.
_LOOKUP_FAILED = "the permission lookup failed"
_NO_WRITE_ROLE = "the sender has no write role on this repo"

# How long the one answer per pull request holds (#2268): longer than a
# pull request stays open. The answer to a failed lookup asks for another
# try, so it is given again after ten minutes.
_WRITE_ROLE_ANSWER_TTL_S = 365 * 24 * 3600
_LOOKUP_FAILED_ANSWER_TTL_S = 600


def _answer_write_role_once(
    reason: str, *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, verb: str,
) -> None:
    """Say once per pull request that `/grug <verb>` needs a write role or an
    allowed App (#2268); every repeat, whoever sends it, is only logged. A
    failed role lookup has its own answer, at most one in ten minutes.

    The claim comes before the reply, so two comments at once get one answer.
    A claim that cannot be read stays silent. A reply that GitHub refused, or
    that never reached it, gives the claim back; one whose answer was lost on
    the way keeps it, since the comment may stand. Never raises."""
    import httpx  # type: ignore
    from adapters.pg_install_store import claim_delivery, release_delivery  # type: ignore
    from github_app_auth import with_install_token_retry  # type: ignore
    from interactive import _post_reply  # type: ignore

    lookup_failed = reason == _LOOKUP_FAILED
    where = {"owner": owner, "repo": repo_name, "pr_number": pr_number, "verb": verb}
    key = (
        f"write-role:{verb}:{'lookup' if lookup_failed else 'role'}:"
        f"{installation_id}:{owner}/{repo_name}#{pr_number}"
    )
    try:
        first = claim_delivery(
            key, ttl_seconds=_LOOKUP_FAILED_ANSWER_TTL_S if lookup_failed else _WRITE_ROLE_ANSWER_TTL_S,
        )
    except Exception as e:  # noqa: BLE001 - an unreadable claim answers nothing
        log.warning("write_role_answer_claim_failed", extra={**where, "kind": type(e).__name__})
        return
    if not first:
        log.info("write_role_answer_repeated", extra=where)
        return
    body = (
        f"Grug could not read your role on this repo. Comment `/grug {verb}` again."
        if lookup_failed else
        f"`/grug {verb}` needs a write role on this repo or an allowed App."
    )
    try:
        with_install_token_retry(
            int(installation_id),
            lambda token: _post_reply(token, owner, repo_name, int(pr_number), body),
        )
        return
    except Exception as e:  # noqa: BLE001 - token minting can fail outside httpx
        log.warning("write_role_answer_failed", extra={**where, "kind": type(e).__name__})
        never_sent = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
        if isinstance(e, httpx.RequestError) and not isinstance(e, never_sent):
            return
    try:
        release_delivery(key)
    except Exception as e:  # noqa: BLE001 - costs the one answer, never the webhook
        log.warning("write_role_answer_release_failed", extra={**where, "kind": type(e).__name__})


def _refuse_rerun_command(
    reason: str, *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, verb: str,
) -> None:
    """Tell the commenter once why an Elder re-run or recheck command was refused.

    A refused command that vanishes looks like one that worked (grug#1270),
    so the reader is told why and invited to comment again. Best-effort: a
    reply GitHub refuses must not turn the refusal into a webhook 500.
    A verb in WRITE_ROLE_VERBS has its own answer, once per pull request."""
    from github_app_auth import with_install_token_retry  # type: ignore
    from grug_commands import WRITE_ROLE_VERBS  # type: ignore
    from interactive import _reply  # type: ignore

    if verb in WRITE_ROLE_VERBS:
        _answer_write_role_once(
            reason, installation_id=installation_id, owner=owner,
            repo_name=repo_name, pr_number=pr_number, verb=verb,
        )
        return
    _reply(
        lambda fn: with_install_token_retry(int(installation_id), fn),
        owner, repo_name, int(pr_number),
        f"Grug refused `/grug {verb}`: {reason}. Only the PR author, a "
        f"write collaborator, or an allowed App bot can re-run "
        f"{'Chief' if verb == 'recheck' else 'Elder'} here. "
        f"Comment `/grug {verb}` again.",
    )


# The name a reader knows each persona toggle by (grug#1624).
_PERSONA_DISPLAY = {"tpm": "Chief", "code_reviewer": "Elder", "walkthrough": "Teller"}


def _refuse_persona_disabled(
    persona: str, *, installation_id: int, owner: str, repo_name: str,
    pr_number: int, verb: str,
) -> None:
    """Tell the commenter once that `/grug <verb>` needs a persona this
    repo has turned off (grug#1624). Best-effort, like the other refusals:
    a reply GitHub refuses must not turn the refusal into a webhook 500."""
    from github_app_auth import with_install_token_retry  # type: ignore
    from interactive import _reply  # type: ignore

    name = _PERSONA_DISPLAY.get(persona, persona)
    try:
        _reply(
            lambda fn: with_install_token_retry(int(installation_id), fn),
            owner, repo_name, int(pr_number),
            f"Grug refused `/grug {verb}`: {name} (`{persona}`) is turned off "
            f"for this repo. Turn {name} on in the repo settings, then comment "
            f"`/grug {verb}` again.",
        )
    except Exception as e:  # noqa: BLE001 - token minting can fail outside httpx
        log.warning(
            "persona_disabled_reply_failed",
            extra={"owner": owner, "repo": repo_name, "pr_number": pr_number,
                   "persona": persona, "kind": type(e).__name__},
        )


def _handle_issue_comment(payload: dict[str, Any]) -> dict[str, str]:
    action = payload.get("action", "")
    if action != "created":
        return {"status": "no_op", "reason": f"issue_comment action={action} not gated"}

    issue = payload.get("issue") or {}
    if not issue.get("pull_request"):
        return {"status": "no_op", "reason": "issue_comment on non-PR"}

    comment = payload.get("comment") or {}
    body = comment.get("body") or ""
    comment_id = comment.get("id")
    label_trigger = bool(payload.get("_grug_label_trigger"))
    from grug_commands import (  # type: ignore
        BOT_RERUN_VERBS, ELDER_RERUN_VERBS, VERB_PERSONA, WRITE_ROLE_VERBS, parse_command,
    )
    cmd = parse_command(body)
    if cmd is None:
        return {"status": "no_op", "reason": "no /grug command trigger"}

    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    sender = payload.get("sender") or {}

    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    pr_number = issue.get("number")
    sender_login = sender.get("login", "")
    sender_type = sender.get("type", "")
    pr_author_login = (issue.get("user") or {}).get("login", "")

    if not all([installation_id, owner, repo_name, pr_number]):
        log.warning(
            "issue_comment_payload_incomplete",
            extra={
                "installation_id": installation_id, "owner": owner,
                "repo_name": repo_name, "pr_number": pr_number,
            },
        )
        return {"status": "skip", "reason": "incomplete_payload"}

    if not is_install_allowlisted(int(installation_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}

    # grug#1624: each verb is gated on the persona it drives, not on Chief
    # for every verb. With Elder on and Chief off, `/grug improve` runs and
    # `/grug recheck` is refused; a refused verb is answered, never dropped.
    repo_id = repo.get("id")
    persona = VERB_PERSONA[cmd.verb]
    if repo_id is not None and not is_persona_enabled(
        int(installation_id), int(repo_id), persona,
    ):
        allowed_recheck = cmd.verb == "recheck" and _sender_is_allowed_app_bot(
            sender_type, sender_login,
        )
        if not label_trigger and (sender_type != "Bot" or allowed_recheck):
            _refuse_persona_disabled(
                persona, installation_id=int(installation_id), owner=owner,
                repo_name=repo_name, pr_number=int(pr_number), verb=cmd.verb,
            )
        return {"status": "no_op", "reason": f"{persona} disabled for this repo"}

    # grug#1405: accepting a deleted guard clears a blocking finding, so it
    # takes a stricter gate than a re-run. The comment's author must be a
    # User (never a Bot or App) with an OWNER, MEMBER or COLLABORATOR
    # association, read from the payload and failing closed when absent,
    # and must be an admin (OWNER, or admin from the permission API).
    accepting = cmd.verb == "accept-removal"
    if accepting:
        from accept_removal import acceptor_from_payload  # type: ignore
        sender_login, refused = acceptor_from_payload(payload)
        if refused:
            # A human commenter is told why (and what works); a Bot, an App
            # or an unconfirmed author is not, so bots never answer bots.
            if refused == "comment author is not an owner, member or collaborator":
                _refuse_accept(
                    "association", installation_id=int(installation_id),
                    owner=owner, repo_name=repo_name, pr_number=int(pr_number),
                    comment_id=comment_id,
                    association=str(comment.get("author_association") or ""),
                )
            log.info(
                "accept_removal_refused",
                extra={"sender": sender.get("login", ""), "owner": owner,
                       "repo": repo_name, "pr_number": pr_number, "reason": refused},
            )
            return {"status": "no_op", "reason": refused}

    # Author OR write+ collaborator only — public-listed App means random
    # commenters can't spam re-evaluations. Lazy imports keep cold-start
    # cheap when only PR events fire.
    from github_app_auth import (  # type: ignore
        primary_rate_limit_reset_epoch,
        with_install_token_retry,
    )
    import httpx  # type: ignore

    # URL-encode user-controlled path components. GitHub repo + login
    # rules forbid most URL-special chars but `+`, `.`, etc. round-trip
    # safely; defensive `quote(safe="")` guards against future weirdness
    # + matches the async-blocker-hunter agent's "URL-encoding gaps in
    # interpolated query strings" pattern.
    from urllib.parse import quote as _q

    try:
        if accepting:
            # #1405: an admin accepts a removal, whoever wrote the PR;
            # a trusted operator the owner lists in SSM accepts with write,
            # never on their own PR. No other write-level path.
            import secrets_loader  # type: ignore
            from accept_removal import is_trusted, may_accept  # type: ignore
            perm = _actor_permission(
                int(installation_id), owner, repo_name, sender_login,
            )
            association = str(comment.get("author_association") or "")
            trusted = secrets_loader.get_removal_acceptors()
            # A trusted operator's commits are read only for a listed login,
            # so admins and everyone else cost no extra request.
            commit_logins = (
                _pr_commit_logins(int(installation_id), owner, repo_name, int(pr_number))
                if perm not in (None, "admin") and association != "OWNER"
                and is_trusted(owner, sender_login, trusted) else frozenset()
            )
            has_write = None if perm is None else may_accept(
                association, perm, owner=owner, login=sender_login,
                pr_author=pr_author_login or "", trusted=trusted,
                commit_logins=commit_logins,
            )
        else:
            # grug#1445: an allowed App Bot runs Elder re-run commands like a
            # write collaborator. It has no collaborator permission record, so
            # the lookup would fail (404) - short circuit it instead. Only
            # improve / resume / review and recheck (grug#1722) are opened to
            # bots; the other verbs keep the strict author-or-write gate.
            # `review` needs the write role itself or an allowed App (#2268);
            # another App has no role to look up.
            if cmd.verb in BOT_RERUN_VERBS and _sender_is_allowed_app_bot(
                sender_type, sender_login
            ):
                has_write = True
            elif cmd.verb in WRITE_ROLE_VERBS and sender_type == "Bot":
                has_write = False
            else:
                has_write = _actor_has_write(
                    int(installation_id), owner, repo_name, sender_login,
                    allow_author=cmd.verb != "learnings" and cmd.verb not in WRITE_ROLE_VERBS,
                    pr_author_login=pr_author_login,
                )
    except httpx.RequestError as e:
        if accepting:
            _refuse_accept(
                "perm_lookup_failed", installation_id=int(installation_id),
                owner=owner, repo_name=repo_name, pr_number=int(pr_number),
                comment_id=comment_id,
            )
        # AI-REVIEW 2026-11-12 [gpt-6.1-sol/native correctness] R1 (PR #1728):
        # Transport failures must answer reruns just like failed HTTP lookups.
        elif cmd.verb in BOT_RERUN_VERBS and not label_trigger:
            _refuse_rerun_command(
                _LOOKUP_FAILED, installation_id=int(installation_id),
                owner=owner, repo_name=repo_name, pr_number=int(pr_number),
                verb=cmd.verb,
            )
        log.warning(
            "perm_lookup_transport_failed",
            extra={"sender": sender_login, "kind": type(e).__name__},
        )
        return {"status": "skip", "reason": "perm_lookup_transport_failed"}
    if has_write is None:
        if accepting:
            _refuse_accept(
                "perm_lookup_failed", installation_id=int(installation_id),
                owner=owner, repo_name=repo_name, pr_number=int(pr_number),
                comment_id=comment_id,
            )
        elif cmd.verb in BOT_RERUN_VERBS and not label_trigger:
            _refuse_rerun_command(
                _LOOKUP_FAILED, installation_id=int(installation_id),
                owner=owner, repo_name=repo_name, pr_number=int(pr_number),
                verb=cmd.verb,
            )
        return {"status": "skip", "reason": "perm_lookup_failed"}
    learning_list = cmd.verb == "learnings" and cmd.arg.strip().lower() == "list"
    if not has_write and cmd.verb == "learnings" and not learning_list:
        from interactive import _reply  # type: ignore
        _reply(
            lambda fn: with_install_token_retry(int(installation_id), fn),
            owner, repo_name, int(pr_number),
            "Grug refused `/grug learnings` mutation: write access to this repo is required.",
        )
        return {"status": "no_op", "reason": "learnings mutation requires write access"}
    if not has_write and not learning_list:
        if accepting:
            _refuse_accept(
                "not_admin", installation_id=int(installation_id), owner=owner,
                repo_name=repo_name, pr_number=int(pr_number),
                comment_id=comment_id, permission=perm,
                association=str(comment.get("author_association") or ""),
            )
        elif cmd.verb in BOT_RERUN_VERBS and not label_trigger:
            _refuse_rerun_command(
                _NO_WRITE_ROLE,
                installation_id=int(installation_id), owner=owner,
                repo_name=repo_name, pr_number=int(pr_number),
                verb=cmd.verb,
            )
        log.info(
            "recheck_unauthorized",
            extra={
                "sender": sender_login, "owner": owner,
                "repo": repo_name, "pr_number": pr_number,
            },
        )
        return {"status": "no_op", "reason": "sender lacks write perm"}

    # grug#1270: pace an Elder re-run against the installation's hourly
    # GitHub budget BEFORE any billable call. A burst of `/grug improve`
    # commands (14 PRs in two minutes on 2026-10-18) otherwise spends the
    # whole budget at once, and every command after the wall was dropped
    # with no reply. `GET /rate_limit` does not count against the limit,
    # so asking what is left is free.
    deferred = _defer_if_budget_spent(
        cmd=cmd, installation_id=int(installation_id), owner=owner,
        repo_name=repo_name, pr_number=int(pr_number),
        comment_id=int(comment_id) if comment_id is not None else 0,
        token_fn=lambda fn: with_install_token_retry(int(installation_id), fn),
        commented_at=_comment_epoch(comment),
    )
    if deferred:
        return deferred

    # Re-fetch PR to get current head_sha + body (issue payload only has
    # the issue mirror, not the PR head). One API call per recheck.
    def _fetch_pr(token: str) -> dict[str, Any]:
        r = httpx.get(
            f"https://api.github.com/repos/{_q(owner, safe='')}/"
            f"{_q(repo_name, safe='')}/pulls/{int(pr_number)}",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    try:
        pr = with_install_token_retry(int(installation_id), _fetch_pr)
    except httpx.HTTPStatusError as e:
        # grug#1270: a command refused because the hourly budget is spent
        # must be KEPT, not dropped. It goes back on the queue with a
        # `not_before` at the reset, and the reader is told it is deferred
        # - a command that vanishes looks exactly like a command that
        # worked and did nothing.
        deferred = _defer_if_budget_spent(
            cmd=cmd, installation_id=int(installation_id), owner=owner,
            repo_name=repo_name, pr_number=int(pr_number),
            comment_id=int(comment_id) if comment_id is not None else 0,
            token_fn=lambda fn: with_install_token_retry(int(installation_id), fn),
            reset_epoch=float(primary_rate_limit_reset_epoch(e.response)),
            commented_at=_comment_epoch(comment),
        )
        if deferred:
            return deferred
        log.warning(
            "recheck_pr_fetch_failed",
            extra={"pr_number": pr_number, "status": e.response.status_code},
        )
        _answer_pr_fetch_failed(
            cmd, installation_id=int(installation_id), owner=owner,
            repo_name=repo_name, pr_number=int(pr_number),
        )
        return {"status": "skip", "reason": "pr_fetch_failed"}
    except httpx.RequestError as e:
        # Transport-level failure (timeout, DNS, connection-reset).
        # Same rationale as the perm-lookup catch above. F-01.
        log.warning(
            "recheck_pr_fetch_transport_failed",
            extra={"pr_number": pr_number, "kind": type(e).__name__},
        )
        _answer_pr_fetch_failed(
            cmd, installation_id=int(installation_id), owner=owner,
            repo_name=repo_name, pr_number=int(pr_number),
        )
        return {"status": "skip", "reason": "pr_fetch_transport_failed"}

    head_sha = ((pr.get("head") or {}).get("sha")) or ""
    if not head_sha:
        _answer_pr_fetch_failed(
            cmd, installation_id=int(installation_id), owner=owner,
            repo_name=repo_name, pr_number=int(pr_number),
        )
        return {"status": "skip", "reason": "pr_has_no_head_sha"}

    # Interactive commands (#528) reuse the SAME gating above (allowlist +
    # the verb's persona toggle + author-or-write-collaborator), then
    # branch to their own actions.
    # recheck keeps the original DoR-re-evaluate path below.
    if cmd.verb == "walkthrough":
        return _handle_grug_walkthrough(
            pr, installation_id=int(installation_id), owner=owner,
            repo_name=repo_name, pr_number=int(pr_number),
            comment_id=int(comment_id) if comment_id is not None else 0,
            token_fn=lambda fn: with_install_token_retry(int(installation_id), fn),
        )
    if cmd.verb != "recheck":
        from interactive import run_command  # type: ignore
        return run_command(
            cmd.verb, cmd.arg, install_id=int(installation_id), owner=owner,
            repo=repo_name, pr_number=int(pr_number),
            comment_id=int(comment_id) if comment_id is not None else 0,
            token_fn=lambda fn: with_install_token_retry(int(installation_id), fn),
            head_sha=head_sha, actor=sender_login if accepting else "",
            reveal_learning_authors=bool(has_write),
            acknowledge=not label_trigger, commented_at=_comment_epoch(comment),
        )

    return _dispatch_recheck(
        pr=pr, head_sha=head_sha, installation_id=int(installation_id), repo_id=repo.get("id"), owner=owner,
        repo_name=repo_name, pr_number=int(pr_number), sender_login=sender_login,
        sender_type=sender_type, comment_id=int(comment_id) if comment_id and not label_trigger else 0,
    )


def _dispatch_recheck(
    *, pr: dict[str, Any], head_sha: str, installation_id: int, repo_id: Any, owner: str,
    repo_name: str, pr_number: int, sender_login: str, sender_type: str,
    comment_id: int,
) -> dict[str, str]:
    """Run Chief and answer the requester if the command cannot be completed."""
    from personas.publish_check import PUBLISH_FAILED  # type: ignore

    pr_body = pr.get("body") or ""
    # Final guard (FLINT on #575): main.py forwards dispatch()
    # exceptions straight into a webhook 500, and GitHub does NOT
    # auto-redeliver on 5xx — an unexpected raise here would make
    # /grug recheck silently do nothing. Mirror the pull_request
    # handler's containment: log with coords, return a skip.
    try:
        from personas.tpm.persona import is_trusted_operator  # type: ignore
        evaluation, result_map = run_chief_recheck(
            installation_id=installation_id, repo_id=int(repo_id), owner=owner,
            repo=repo_name, head_sha=head_sha, pr_number=pr_number,
            pr_body=pr_body, author_trusted=is_trusted_operator(pr),
        )
        # Subscript INSIDE the guard: a seam regression returning a map
        # without "result" must land here (skip + coords), not 500 the
        # webhook past the guard (#550 stage-2 audit).
        publish_result = result_map["result"]
    except Exception as e:  # noqa: BLE001 - final guard, same as webhook_dispatch
        log.error(
            "recheck_unhandled",
            extra={
                "installation_id": installation_id,
                "owner": owner,
                "repo": repo_name,
                "pr_number": pr_number,
                "head_sha": head_sha[:8],
                "kind": type(e).__name__,
            },
            exc_info=True,
        )
        _answer_recheck_outcome(
            installation_id=installation_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, comment_id=comment_id, failure="the check could not run",
        )
        return {"status": "skip", "trigger": "recheck", "reason": "unhandled_error"}
    if publish_result == PUBLISH_FAILED:
        log.error(
            "recheck_publish_failed",
            extra={
                "installation_id": installation_id,
                "owner": owner,
                "repo": repo_name,
                "pr_number": pr_number,
                "head_sha": head_sha[:8],
            },
        )
        _answer_recheck_outcome(
            installation_id=installation_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, comment_id=comment_id, failure="the check result could not be published",
        )
        return {"status": "skip", "trigger": "recheck", "reason": "publish_failed"}
    if _sender_is_allowed_app_bot(sender_type, sender_login):
        _answer_recheck_outcome(
            installation_id=installation_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, comment_id=comment_id,
        )
    log.info(
        "recheck_dispatched",
        extra={
            "owner": owner, "repo": repo_name, "pr_number": pr_number,
            "sender": sender_login, "result": "pass" if evaluation.passed else "fail",
        },
    )
    return {
        "status": "dispatched",
        "persona": "tpm",
        "trigger": "recheck",
        "result": "pass" if evaluation.passed else "fail",
    }


def run_chief_recheck(
    *, installation_id: int, repo_id: int, owner: str, repo: str, head_sha: str,
    pr_number: int, pr_body: str, author_trusted: bool = False,
) -> tuple[Any, dict[str, str]]:
    """Evaluate Chief's DoR checks for a PR and publish the check-run.

    `author_trusted` is `is_trusted_operator(pr)` on the caller's PR object.
    It affects only the check title for an operator PR with attribution.

    The ONE implementation behind `/grug recheck` and the poller's Chief
    self-heal pass (a second copy would drift). Returns
    `(evaluation, {"persona": "tpm", "result": ...})`; a failed publish is
    the `publish_failed` sentinel in the map, never a raise (since #550).
    Unexpected errors propagate; each caller owns its containment."""
    from personas.tpm.issue_fetcher import (  # type: ignore
        build_changed_files_fetcher, build_chief_fetch_context,
        build_issue_facts_fetcher, build_issue_fetcher,
        build_merged_siblings_fetcher,
    )
    from personas.tpm.persona import (  # type: ignore
        advisory_checks_for, evaluate_pull_request, publish_tpm_evaluation,
    )

    # Same fetcher builder and request-scoped fetch context as the pull_request
    # webhook path (#782). Pre-#782 this call was bare
    # `evaluate_pull_request(pr_body)`, so `linked-issue-completeness` always
    # hit its no-fetcher fail-open branch: a comment could turn a stale red row
    # green without the check ever running, on a required_status_checks context.
    # The builder is shared on purpose - a fetcher copied here would be the same
    # divergence one refactor later.
    fetch_ctx = build_chief_fetch_context(
        installation_id=installation_id, owner=owner, repo=repo,
        pr_number=pr_number,
    )
    fetcher = build_issue_fetcher(
        installation_id=installation_id, owner=owner, repo=repo,
        fetch_context=fetch_ctx,
    )
    # Same shared builder for the `which epic` facts (grug#1034).
    facts_fetcher = build_issue_facts_fetcher(
        installation_id=installation_id, owner=owner, repo=repo,
        fetch_context=fetch_ctx,
    )
    # Same shared builder for the PR's changed files, so the in-scope check
    # evaluates identically on the webhook and `/grug recheck` paths.
    fetch_changed_files = build_changed_files_fetcher(
        installation_id=installation_id, owner=owner, repo=repo,
        pr_number=pr_number, fetch_context=fetch_ctx,
    )
    # The same settings as the pull_request webhook path. A failed read is not
    # caught: this run replaces a check that may be red, and without the
    # settings nobody knows whether green is right.
    advisory_checks = advisory_checks_for(get_repo_config(installation_id, int(repo_id)), owner)
    evaluation = evaluate_pull_request(
        pr_body,
        fetch_issue=fetcher, fetch_issue_facts=facts_fetcher,
        fetch_changed_files=fetch_changed_files,
        fetch_siblings=build_merged_siblings_fetcher(
            installation_id=installation_id, owner=owner, repo=repo,
            pr_number=pr_number, fetch_context=fetch_ctx,
        ),
        author_trusted=author_trusted,
        advisory_checks=advisory_checks,
    )
    # publish_tpm_evaluation never raises on a failed publish since #550:
    # the seam classifies ANY publish failure into the "publish_failed"
    # sentinel, logs it under `tpm_publish_failed`, and records the honest
    # errored Activity row.
    result_map = publish_tpm_evaluation(
        evaluation,
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        head_sha=head_sha,
        pr_number=pr_number,
        advisory_checks=advisory_checks,
    )
    return evaluation, result_map


def _fetch_pr_for_rerequest(
    installation_id: int, owner: str, repo_name: str, pr_number: int,
) -> dict[str, Any] | None:
    """Re-fetch a PR by number so a rerequest dispatch carries a real
    `body` (grug#948) - `check_run`/`check_suite` payloads only ever
    carry a MINIMAL pull_requests entry (id/number/head/base, no body),
    and TPM's DoR check needs the real body to evaluate acceptance
    criteria correctly. Same fetch shape `/grug recheck` already uses.
    Returns None on any fetch failure (logged) rather than raising -
    one PR's fetch failing must not crash the whole rerequest."""
    import httpx  # type: ignore
    from urllib.parse import quote as _q

    def _fetch(token: str) -> dict[str, Any]:
        r = httpx.get(
            f"https://api.github.com/repos/{_q(owner, safe='')}/"
            f"{_q(repo_name, safe='')}/pulls/{int(pr_number)}",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    from github_app_auth import with_install_token_retry  # type: ignore
    try:
        return with_install_token_retry(installation_id, _fetch)
    except httpx.HTTPStatusError as e:
        log.warning(
            "rerequest_pr_fetch_failed",
            extra={"pr_number": pr_number, "status": e.response.status_code},
        )
        return None
    except httpx.RequestError as e:
        log.warning(
            "rerequest_pr_fetch_transport_failed",
            extra={"pr_number": pr_number, "kind": type(e).__name__},
        )
        return None


def _dispatch_rerequest_for_pr(
    installation_id: int,
    owner: str,
    repo_name: str,
    repo_id: int | None,
    pr_ref: dict[str, Any],
    skip_personas: frozenset[str],
) -> dict[str, Any]:
    """Re-fetch one PR and dispatch a synthetic `pull_request` event for
    it, `skip_personas`-filtered. Shared by both rerequest handlers -
    only what they skip differs (see each handler's own docstring)."""
    pr_number = pr_ref.get("number")
    if not pr_number:
        return {"status": "skip", "reason": "pull_requests entry has no number"}
    pr = _fetch_pr_for_rerequest(installation_id, owner, repo_name, int(pr_number))
    if pr is None:
        return {"status": "skip", "reason": "pr_fetch_failed", "pr_number": pr_number}
    head_sha = (pr.get("head") or {}).get("sha")
    if not head_sha:
        return {"status": "skip", "reason": "pr_has_no_head_sha", "pr_number": pr_number}
    synthetic_payload = {
        "action": "synchronize",
        "pull_request": {
            "number": int(pr_number),
            "body": pr.get("body") or "",
            "head": {"sha": head_sha},
        },
        "repository": {
            "id": repo_id,
            "name": repo_name,
            "full_name": f"{owner}/{repo_name}",
            "owner": {"login": owner},
            # grug#1269: Elder tells the spark-gateway whether it is public.
            "private": ((pr.get("base") or {}).get("repo") or {}).get("private"),
        },
        "installation": {"id": installation_id},
    }
    return dispatch("pull_request", synthetic_payload, skip_personas=skip_personas)


def _resolve_rerequest_target(
    payload: dict[str, Any], pull_requests: list[dict[str, Any]],
) -> tuple[int, str, str, int | None] | dict[str, Any]:
    """Installation/owner/repo extraction plus the allowlist gate, shared
    by both `check_run` and `check_suite` rerequest handlers (grug#948) -
    returns the handler's early-return response dict on failure, or the
    resolved fields on success."""
    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    repo_id = repo.get("id")
    if not all([installation_id, owner, repo_name]) or not pull_requests:
        return {"status": "skip", "reason": "incomplete_payload_or_no_linked_pr"}
    # Defense-in-depth (Slice 5 #26), same gate every other event handler
    # applies before doing any work.
    if not is_install_allowlisted(int(installation_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}
    return int(installation_id), owner, repo_name, repo_id


def _handle_check_run(payload: dict[str, Any]) -> dict[str, Any]:
    """`check_run.rerequested` (grug#948): GitHub's own "Re-run" button on
    one check run. No actor-permission check needed here - unlike the
    `/grug recheck` slash command (a raw text comment anyone could post),
    GitHub only ever sends this event when someone who already has
    re-run permission on the repo clicked the button through GitHub's
    own UI.

    Re-runs ONLY the persona that owns the rerequested check-run's name -
    a rerun of "Grug - Chief" must not also re-review with Elder. Built
    with skip_personas = every OTHER registered persona, reusing
    grug#947's dispatch-loop filter as an allowlist rather than adding a
    second mechanism.
    """
    action = payload.get("action", "")
    if action == "completed":
        return _handle_check_run_completed(payload)
    if action != "rerequested":
        return {"status": "no_op", "reason": f"check_run action={action} not gated"}

    check_run = payload.get("check_run") or {}
    check_run_name = check_run.get("name") or ""
    target = next(
        (spec for spec in persona_registry.REGISTRY if spec.check_run_name == check_run_name),
        None,
    )
    if target is None:
        return {"status": "no_op", "reason": f"check_run name {check_run_name!r} not ours"}

    pull_requests = check_run.get("pull_requests") or []
    resolved = _resolve_rerequest_target(payload, pull_requests)
    if isinstance(resolved, dict):
        return resolved
    installation_id, owner, repo_name, repo_id = resolved

    all_other_keys = frozenset(
        spec.key for spec in persona_registry.REGISTRY if spec.key != target.key
    )
    results = [
        _dispatch_rerequest_for_pr(
            installation_id, owner, repo_name, repo_id, pr_ref, all_other_keys,
        )
        for pr_ref in pull_requests
    ]
    return {"status": "dispatched", "trigger": "check_run_rerequested",
            "persona": target.key, "results": results}


def _handle_check_run_completed(payload: dict[str, Any]) -> dict[str, Any]:
    """`check_run.completed` (grug#2075): a required check that goes red
    after Elder approved the head withdraws that approval, because a merge
    gate trusts it. Elder usually finishes before CI does, so the check it
    read before approving was still running.

    GitHub sends `completed` for every app's check runs to an app
    subscribed to `check_run`, so this filters on the payload alone (a red
    conclusion, a check that is not Grug's) before any API call: a green
    or Grug-owned completion costs nothing."""
    check_run = payload.get("check_run") or {}
    red = _red_completion(check_run)
    if isinstance(red, dict):
        return red
    name, head_sha = red
    pull_requests = check_run.get("pull_requests") or []
    resolved = _resolve_rerequest_target(payload, pull_requests)
    if isinstance(resolved, dict):
        return resolved
    installation_id, owner, repo_name, _repo_id = resolved
    results = [
        _withdraw_for_red_check(installation_id, owner, repo_name, pr_ref, name, head_sha)
        for pr_ref in pull_requests
    ]
    return {"status": "handled", "trigger": "check_run_red", "check": name,
            "results": results}


def _red_completion(check_run: dict[str, Any]) -> tuple[str, str] | dict[str, Any]:
    """(name, head_sha) for a red, non-Grug check run; otherwise the
    handler's no-op response. Reads the payload only."""
    from personas.code_reviewer.red_ci import RED_CONCLUSIONS, is_grug_check

    name = str(check_run.get("name") or "")
    conclusion = str(check_run.get("conclusion") or "").lower()
    head_sha = str(check_run.get("head_sha") or "")
    if conclusion in RED_CONCLUSIONS and name and head_sha and not is_grug_check(name):
        return name, head_sha
    return {
        "status": "no_op",
        "reason": f"check_run action=completed not gated ({conclusion or 'no conclusion'})",
    }


def _withdraw_for_red_check(
    installation_id: int, owner: str, repo_name: str, pr_ref: dict[str, Any],
    name: str, head_sha: str,
) -> dict[str, Any]:
    """Withdraw Elder's approvals of `head_sha` on one linked pull request
    when `name` is required on its base branch (grug#2075)."""
    from personas.code_reviewer import dispatch as cr_dispatch

    number = pr_ref.get("number")
    pr_head = str((pr_ref.get("head") or {}).get("sha") or "")
    if not number or (pr_head and pr_head != head_sha):
        return {"pr": number, "status": "skip", "reason": "not this head"}
    base_ref = str((pr_ref.get("base") or {}).get("ref") or "")
    required = cr_dispatch._required_checks_for_pr(
        installation_id, owner, repo_name, int(number), base_ref=base_ref,
    )
    if required is not None and name not in required:
        return {"pr": number, "status": "skip", "reason": "check not required"}
    dismissed = cr_dispatch.withdraw_approvals_over_red_check(
        installation_id, owner, repo_name, int(number), head_sha, name,
    )
    return {"pr": number, "status": "ok", "dismissed": dismissed}


def _handle_check_suite(payload: dict[str, Any]) -> dict[str, Any]:
    """`check_suite.rerequested` (grug#948): GitHub's "Re-run all checks"
    at the SUITE level, not one named check - so unlike `_handle_check_run`
    this dispatches with an EMPTY skip_personas (every enabled persona
    runs), the same as an ordinary fresh `pull_request` webhook."""
    action = payload.get("action", "")
    if action != "rerequested":
        return {"status": "no_op", "reason": f"check_suite action={action} not gated"}

    check_suite = payload.get("check_suite") or {}
    pull_requests = check_suite.get("pull_requests") or []
    resolved = _resolve_rerequest_target(payload, pull_requests)
    if isinstance(resolved, dict):
        return resolved
    installation_id, owner, repo_name, repo_id = resolved

    results = [
        _dispatch_rerequest_for_pr(
            installation_id, owner, repo_name, repo_id, pr_ref, frozenset(),
        )
        for pr_ref in pull_requests
    ]
    return {"status": "dispatched", "trigger": "check_suite_rerequested", "results": results}


def _propose_rules_from_decline(
    installation_id: int, repo_full: str, pr_number: int, comment_id: int,
    parent_comment_id: int, body: str, sender: dict[str, Any],
    pr_author: str, commit_logins: frozenset[str],
) -> None:
    """Keep a trusted, reasoned reply to a finding as a decline outcome, then
    write the pending rule proposals the repo's outcomes now support (#1757).

    Called only after the reply passed every gate above, so the sender is a
    write-access person who wrote none of the PR. A proposal lands pending, so
    it never reaches a review prompt without a person's approval (ADR-0026).
    Best effort: a store failure is logged and never fails the webhook."""
    from adapters.install_store import (  # type: ignore
        get_comment_record, list_decline_outcomes, put_decline_outcome,
        put_rule_proposals,
    )
    from cave_drawings import propose_rules  # type: ignore
    try:
        record = get_comment_record(installation_id, parent_comment_id)
        if record is None:
            return
        tags = dict(record.get("finding_tags") or {})
        put_decline_outcome(repo_full, comment_id, {
            "verdict": "declined", "repo": repo_full, "pr": pr_number,
            "finding_class": str(tags.get("rule_name") or ""),
            "category": str(tags.get("category") or ""),
            "reason": body, "declined_by": str(sender.get("login") or ""),
            "actor_type": str(sender.get("type") or ""),
            "pr_author": pr_author, "commit_authors": sorted(commit_logins),
        })
        put_rule_proposals(propose_rules(list_decline_outcomes(repo_full)))
    except Exception as e:  # noqa: BLE001 - proposing is best effort
        log.warning("rule_proposal_failed", extra={
            "repo": repo_full, "pr": pr_number, "kind": type(e).__name__})


def _handle_review_comment_reply(payload: dict[str, Any]) -> dict[str, str]:
    """A maintainer replied to an inline review-comment thread. If the reply
    answers one of grug's OWN findings, enqueue a learnings-classification job
    (#670, ADR-0020). The LLM classifier runs in the consumer, never inline,
    so the webhook stays within GitHub's delivery timeout. Trust gate: the
    reply author must have write-or-above access - unconditionally, including
    the PR author, since a fork contributor is the author of their own fork PR
    yet has no write access and a learning poisons the corpus for every future
    review."""
    if payload.get("action", "") != "created":
        return {"status": "no_op", "reason": "review_comment action not created"}

    comment = payload.get("comment") or {}
    in_reply_to = comment.get("in_reply_to_id")
    body = (comment.get("body") or "").strip()

    # #822: a /grug question inside a review thread - as a reply, or as the
    # root comment of a new thread - is answered in that thread. Detect it
    # before the learnings-only flow below, which requires a reply.
    from grug_commands import parse_command  # type: ignore
    cmd = parse_command(body) if body else None
    thread_ask = cmd is not None and cmd.verb == "ask" and bool(cmd.arg)

    if not in_reply_to and not thread_ask:
        # A NEW inline comment (a thread root), not a reply. Grug only learns
        # from replies to its findings; a root comment has nothing to join.
        return {"status": "no_op", "reason": "not a reply"}

    # Never learn from a bot's reply (grug's own acknowledgments, other bots).
    # An App can hold write access, so the permission gate below cannot do this.
    from cave_drawings import is_app_actor, is_reasoned_dismissal  # type: ignore
    comment_user = comment.get("user") or {}
    payload_sender = payload.get("sender") or {}
    if any(
        is_app_actor(str(actor.get("login") or ""), str(actor.get("type") or ""))
        for actor in (comment_user, payload_sender)
    ):
        return {"status": "no_op", "reason": "reply author is a bot"}

    if not body:
        return {"status": "no_op", "reason": "empty reply"}

    repo = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    pr = payload.get("pull_request") or {}
    sender = payload.get("sender") or {}

    installation_id = installation.get("id")
    owner = (repo.get("owner") or {}).get("login") or repo.get("full_name", "").split("/")[0]
    repo_name = repo.get("name")
    pr_number = pr.get("number")
    comment_id = comment.get("id")
    sender_login = sender.get("login", "")

    if not all([installation_id, owner, repo_name, pr_number, comment_id]):
        return {"status": "skip", "reason": "incomplete_payload"}

    if not is_install_allowlisted(int(installation_id)):
        return {"status": "no_op", "reason": "installer not allowlisted"}

    # Gate on the REVIEWER persona: learnings steer Elder's review prompt, so
    # a repo running review but not the tpm/DoR persona must still learn.
    repo_id = repo.get("id")
    if repo_id is not None and not is_persona_enabled(
        int(installation_id), int(repo_id), "code_reviewer",
    ):
        return {"status": "no_op", "reason": "code_reviewer disabled for this repo"}

    from urllib.parse import quote as _q
    from github_app_auth import with_install_token_retry  # type: ignore
    import httpx  # type: ignore

    if thread_ask:
        # #822: an in-thread question takes the same gate as a /grug command
        # on the PR conversation - the PR author or a write collaborator -
        # NOT the stricter learnings gate below: asking about a finding is
        # not teaching, and the author asking "why did you flag this?" in
        # the finding's own thread is the feature's main case.
        pr_author_login = str((pr.get("user") or {}).get("login") or "")
        try:
            may_ask = _actor_has_write(
                int(installation_id), owner, repo_name, sender_login,
                allow_author=True, pr_author_login=pr_author_login,
            )
        except httpx.RequestError as e:
            log.warning(
                "perm_lookup_transport_failed",
                extra={"sender": sender_login, "kind": type(e).__name__},
            )
            return {"status": "skip", "reason": "perm_lookup_transport_failed"}
        if may_ask is None:
            return {"status": "skip", "reason": "perm_lookup_failed"}
        if not may_ask:
            return {"status": "no_op", "reason": "ask author lacks write perm"}
        from rerun import enqueue_ask  # type: ignore
        try:
            enqueue_ask(
                install_id=int(installation_id),
                repo=f"{owner}/{repo_name}",
                pr_number=int(pr_number),
                comment_id=int(comment_id),
                question=cmd.arg,
                reply_to_comment_id=int(in_reply_to or comment_id),
            )
        except Exception as e:  # noqa: BLE001 - same containment as the learn enqueue
            log.warning("ask_enqueue_failed", extra={"kind": type(e).__name__})
            return {"status": "skip", "reason": "enqueue_failed"}
        return {"status": "dispatched", "kind": "ask"}

    if not is_reasoned_dismissal(body):
        return {"status": "no_op", "reason": "reply gives no reason"}

    # Trust gate: ALWAYS require write-or-above, even for the PR author. Unlike
    # /grug recheck (an author re-running their own PR is harmless), a learning
    # poisons the review corpus for EVERY future PR, so a fork contributor (who
    # is the pr.user on their own fork PR but has no write access) must not be
    # able to teach. This is the corpus-poisoning guard ADR-0020 relies on.
    try:
        has_write = _actor_has_write(
            int(installation_id), owner, repo_name, sender_login,
        )
    except httpx.RequestError as e:
        log.warning(
            "perm_lookup_transport_failed",
            extra={"sender": sender_login, "kind": type(e).__name__},
        )
        return {"status": "skip", "reason": "perm_lookup_transport_failed"}
    if has_write is None:
        return {"status": "skip", "reason": "perm_lookup_failed"}
    if not has_write:
        return {"status": "no_op", "reason": "reply author lacks write perm"}

    # The reviewed must not teach the reviewer (#1571): a coding agent working
    # under a person's account looks human and holds write access, but it is
    # the PR's author or a committer. This refuses a person on their own PR too.
    pr_writers = {str((pr.get("user") or {}).get("login") or "").lower()}
    commit_logins = _pr_commit_logins(
        int(installation_id), owner, repo_name, int(pr_number),
    )
    if commit_logins is None:
        return {"status": "skip", "reason": "pr_commits_unreadable"}
    if sender_login.lower() in pr_writers | commit_logins:
        return {"status": "no_op", "reason": "reply author wrote this PR"}

    _propose_rules_from_decline(
        int(installation_id), f"{owner}/{repo_name}", int(pr_number),
        int(comment_id), int(in_reply_to), body, sender,
        str((pr.get("user") or {}).get("login") or ""), commit_logins,
    )

    from rerun import enqueue_learn  # type: ignore
    try:
        enqueue_learn(
            install_id=int(installation_id),
            repo=f"{owner}/{repo_name}",
            pr_number=int(pr_number),
            comment_id=int(comment_id),
            parent_comment_id=int(in_reply_to),
            reply_text=body,
            author=sender_login,
        )
    except Exception as e:  # noqa: BLE001 - queue-not-configured (RuntimeError)
        # OR any botocore/SQS send failure. Enqueue is best-effort: a queue
        # outage returns skip, never a webhook 500 (which GitHub would redeliver
        # as duplicate work). FLINT stability fix.
        log.warning("learn_enqueue_failed", extra={"kind": type(e).__name__})
        return {"status": "skip", "reason": "enqueue_failed"}

    return {"status": "enqueued", "kind": "learn"}
