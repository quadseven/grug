"""User-facing installation + per-repo config endpoints (Slice 7 #28).

Read-only routes use `require_authenticated` so non-allowlisted users can
still see their own installs while awaiting approval. Execution and mutation
routes (`rerun`, `rerun-all`, `PUT .../config`, `POST .../enforcement`)
require `require_allowlisted` plus an allowlisted installation (admins bypass).

  GET  /api/v1/installations
       → INST# rows installed by the current user

  GET  /api/v1/installations/{install_id}/repos
       → repos visible to that install (calls GitHub via install token,
         then merges per-repo config from DDB)

  GET  /api/v1/installations/{install_id}/activity
       → recent Check verdicts (Activity feed, PRD #301), newest-first,
         badge derived server-side; `?verdict=` filter, `limit` cap

  GET  /api/v1/installations/{install_id}/ledger?repo=owner/name
       -> review-findings ledger rows (#361) for one of the install
         account's repos; `?verdict=` filter, `limit` cap

  PUT  /api/v1/installations/{install_id}/repos/{repo_id}/config
       → upsert per-repo persona override (e.g. {"tpm_enabled": false})

Authorization model: caller must own the install (sender.id ==
INST#installed_by_user_id). Admins bypass the ownership check.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
import psycopg
from adapters.install_store import (
    INSTALL_ENFORCEMENT_CACHE_TTL_SECONDS,
    INSTALL_REPO_INDEX_TTL_SECONDS,
    default_repo_config,
    delete_install_enforcement_cache,
    delete_install_repo_index,
    get_install_enforcement_cache,
    get_install_repo_index,
    get_installation,
    get_repo_config,
    get_repo_configs,
    is_install_allowlisted,
    list_check_verdicts,
    list_ledger_rows,
    list_user_installations,
    put_install_enforcement_cache,
    put_install_repo_index,
    set_repo_config,
)
from adapters.pg_base import DatabaseUrlMissingError
from adapters.user_store import UserIdentity
from auth.dependencies import require_allowlisted, require_authenticated
from fastapi import APIRouter, Depends, HTTPException, status
from github_app_auth import TokenPurpose, with_install_token_retry
from github_rest import _GH_API, GitHubMalformedPayload, paginate_all
from pydantic import BaseModel, ConfigDict, Field, field_validator
from rerun_personas import requestable_pattern
from review_types import verdict as derive_verdict

log = logging.getLogger("grug.api.installations")

router = APIRouter(prefix="/api/v1")


@dataclass(frozen=True)
class _CachedRepoIndex:
    repos: dict[int, tuple[str, str]]
    expires_at: float

    def is_fresh(self) -> bool:
        return time.monotonic() < self.expires_at


class _InMemoryRepoIndexCache:
    """Short-lived per-process cache over the shared grug_kv repo index,
    modeled on `ports.token_cache.InMemoryTokenCache`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[int, _CachedRepoIndex] = {}

    def get(self, install_id: int) -> dict[int, tuple[str, str]] | None:
        with self._lock:
            cached = self._store.get(install_id)
            if cached is None:
                return None
            if not cached.is_fresh():
                self._store.pop(install_id, None)
                return None
            return dict(cached.repos)

    def put(
        self,
        install_id: int,
        repos: dict[int, tuple[str, str]],
        *,
        ttl_seconds: float = INSTALL_REPO_INDEX_TTL_SECONDS,
        merge: bool = False,
    ) -> None:
        with self._lock:
            existing = self._store.get(install_id)
            if merge and existing is not None and existing.is_fresh():
                merged = {**existing.repos, **repos}
            else:
                merged = dict(repos)
            self._store[install_id] = _CachedRepoIndex(
                repos=merged,
                expires_at=time.monotonic() + ttl_seconds,
            )

    def invalidate(self, install_id: int) -> None:
        with self._lock:
            self._store.pop(install_id, None)


_repo_index_cache = _InMemoryRepoIndexCache()


def _index_from_github_repos(gh_repos: list[dict[str, Any]]) -> dict[int, tuple[str, str]]:
    out: dict[int, tuple[str, str]] = {}
    for r in gh_repos:
        if "id" in r and "full_name" in r:
            out[int(r["id"])] = (str(r["full_name"]), str(r.get("default_branch") or "main"))
    return out


def _log_repo_index_store_error(op: str, install_id: int, exc: Exception) -> None:
    if isinstance(exc, DatabaseUrlMissingError):
        log.debug(
            "install_repo_index_store_unavailable",
            extra={"op": op, "install_id": install_id},
        )
    else:
        log.warning(
            "install_repo_index_store_error",
            extra={"op": op, "install_id": install_id, "kind": type(exc).__name__},
        )


def _store_install_repo_index(
    install_id: int,
    index: dict[int, tuple[str, str]],
    *,
    merge: bool = False,
) -> None:
    _repo_index_cache.put(install_id, index, merge=merge)
    try:
        put_install_repo_index(install_id, index, merge=merge)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_repo_index_store_error("write", install_id, e)


def _lookup_cached_repo(install_id: int, repo_id: int) -> tuple[str, str] | None:
    local = _repo_index_cache.get(install_id)
    if local is not None and repo_id in local:
        return local[repo_id]
    try:
        shared = get_install_repo_index(install_id)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_repo_index_store_error("read", install_id, e)
        return None
    if shared is None:
        return None
    _repo_index_cache.put(install_id, shared, merge=False)
    return shared.get(repo_id)


def _invalidate_install_repo_index(install_id: int) -> None:
    _repo_index_cache.invalidate(install_id)
    try:
        delete_install_repo_index(install_id)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_repo_index_store_error("delete", install_id, e)


def _invalidate_if_stale_status(install_id: int, exc: httpx.HTTPStatusError) -> None:
    if exc.response is not None and exc.response.status_code in (403, 404):
        _invalidate_install_repo_index(install_id)


_ENFORCEMENT_BATCH_MAX_IDS = 100
_ENFORCEMENT_BATCH_MAX_WORKERS = 8


@dataclass(frozen=True)
class _CachedEnforcementEntry:
    state: str
    expires_at: float

    def is_fresh(self) -> bool:
        return time.monotonic() < self.expires_at


class _InMemoryEnforcementCache:
    """Short-lived per-process cache over the shared grug_kv enforcement cache,
    modeled on `_InMemoryRepoIndexCache`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[int, dict[int, _CachedEnforcementEntry]] = {}

    def get(self, install_id: int, repo_id: int) -> str | None:
        return self.get_many(install_id, (repo_id,)).get(repo_id)

    def get_many(self, install_id: int, repo_ids: Sequence[int]) -> dict[int, str]:
        with self._lock:
            inst_entries = self._store.get(install_id)
            if not inst_entries:
                return {}
            out: dict[int, str] = {}
            for rid in repo_ids:
                entry = inst_entries.get(rid)
                if entry is None:
                    continue
                if not entry.is_fresh():
                    inst_entries.pop(rid, None)
                    continue
                out[rid] = entry.state
            if not inst_entries:
                self._store.pop(install_id, None)
            return out

    def put(
        self,
        install_id: int,
        states: Mapping[int, str],
        *,
        ttl_seconds: float = INSTALL_ENFORCEMENT_CACHE_TTL_SECONDS,
    ) -> None:
        if not states:
            return
        expires_at = time.monotonic() + ttl_seconds
        with self._lock:
            inst_entries = self._store.setdefault(install_id, {})
            for rid, state in states.items():
                inst_entries[int(rid)] = _CachedEnforcementEntry(
                    state=state,
                    expires_at=expires_at,
                )

    def invalidate(self, install_id: int, repo_id: int | None = None) -> None:
        with self._lock:
            if repo_id is None:
                self._store.pop(install_id, None)
                return
            inst_entries = self._store.get(install_id)
            if inst_entries is not None:
                inst_entries.pop(repo_id, None)
                if not inst_entries:
                    self._store.pop(install_id, None)


_enforcement_cache = _InMemoryEnforcementCache()


def _log_enforcement_cache_store_error(op: str, install_id: int, exc: Exception) -> None:
    if isinstance(exc, DatabaseUrlMissingError):
        log.debug(
            "enforcement_cache_store_unavailable",
            extra={"op": op, "install_id": install_id},
        )
    else:
        log.warning(
            "enforcement_cache_store_error",
            extra={"op": op, "install_id": install_id, "kind": type(exc).__name__},
        )


def _get_cached_enforcement_states(
    install_id: int,
    repo_ids: Sequence[int],
) -> dict[int, str]:
    hits = _enforcement_cache.get_many(install_id, repo_ids)
    if len(hits) == len(repo_ids):
        return hits
    try:
        shared = get_install_enforcement_cache(install_id)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_enforcement_cache_store_error("read", install_id, e)
        return hits
    if not shared:
        return hits
    _enforcement_cache.put(install_id, shared)
    for rid in repo_ids:
        if rid not in hits and rid in shared:
            hits[rid] = shared[rid]
    return hits


def _store_enforcement_states(
    install_id: int,
    states: Mapping[int, str],
) -> None:
    if not states:
        return
    _enforcement_cache.put(install_id, states)
    try:
        put_install_enforcement_cache(install_id, states, merge=True)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_enforcement_cache_store_error("write", install_id, e)


def _invalidate_enforcement_cache(
    install_id: int,
    repo_id: int | None = None,
) -> None:
    _enforcement_cache.invalidate(install_id, repo_id)
    try:
        delete_install_enforcement_cache(install_id, repo_id)
    except (DatabaseUrlMissingError, psycopg.Error) as e:
        _log_enforcement_cache_store_error("delete", install_id, e)


class EnforcementBatchRequest(BaseModel):
    """SPA -> api POST /installations/{install_id}/enforcement/batch payload."""
    model_config = ConfigDict(extra="forbid")
    repo_ids: list[int] = Field(default_factory=list)

    @field_validator("repo_ids")
    @classmethod
    def _cap_unique_repo_ids(cls, v: list[int]) -> list[int]:
        unique = list(dict.fromkeys(v))
        if len(unique) > _ENFORCEMENT_BATCH_MAX_IDS:
            raise ValueError(
                f"at most {_ENFORCEMENT_BATCH_MAX_IDS} unique repo_ids per batch"
            )
        return unique


class RepoConfigPayload(BaseModel):
    """SPA → api PUT /repo/{id}/config payload.

    `extra='forbid'` catches SPA typos (e.g. `tmp_enabled=true`) at
    request-validation time so they 422 rather than silently dropping
    the toggle. type-design-analyzer P3.

    Guard flags (#466) are OPTIONAL (None = leave stored value alone -
    the store's sparse-merge semantics), so the existing SPA payload
    that sends only `tpm_enabled` keeps working unchanged.
    """
    model_config = ConfigDict(extra="forbid")
    # OPTIONAL, like every other flag (FLINT, PR #751). It used to be
    # `bool = Field(default=True)`, which was latent-safe only while the SPA
    # always sent it explicitly. Once several optional persona flags exist, a
    # partial update (e.g. just `sentinel_enabled`) is the natural shape - and
    # a required-with-default field silently carries `tpm_enabled=True` along
    # with it, un-pausing a deliberately PAUSED repo and firing
    # `_toggle_enforcement(enable=True)` to create a branch ruleset on it.
    # None = leave the stored value alone (the store's sparse-merge contract).
    tpm_enabled: bool | None = Field(default=None)
    code_reviewer_enabled: bool | None = Field(default=None)
    code_reviewer_blocking: bool | None = Field(default=None)
    guard_enabled: bool | None = Field(default=None)
    guard_blocking: bool | None = Field(default=None)
    warder_enabled: bool | None = Field(default=None)
    # grug#533: SLO/monitor deploy-gate on Warder's release check. Advisory
    # (neutral) when False; a breach fails the check-run when True.
    warder_gate_blocking: bool | None = Field(default=None)
    sentinel_enabled: bool | None = Field(default=None)
    pulse_enabled: bool | None = Field(default=None)
    # The store rejects anything else with ValueError, which the route
    # would surface as a 500; validate at the edge instead.
    pulse_delivery: str | None = Field(default=None, pattern=r"^(label|comment)$")
    pulse_comment_nudge_enabled: bool | None = Field(default=None)
    smasher_enabled: bool | None = Field(default=None)
    walkthrough_enabled: bool | None = Field(default=None)
    dep_watch_enabled: bool | None = Field(default=None)
    reopen_watch_enabled: bool | None = Field(default=None)
    guard_hygiene_watch_enabled: bool | None = Field(default=None)
    # Chief's ISSUE-time DoR advisory (own flag, not tpm_enabled - turning
    # Chief on for PRs must not start commenting on every issue).
    issue_dor_enabled: bool | None = Field(default=None)
    # grug#947: opt-in for the check-run sweep/reconcile periodic pass.
    check_run_reconcile_enabled: bool | None = Field(default=None)
    # Chief's `in-scope` row blocks instead of advising when True.
    tpm_in_scope_blocking: bool | None = Field(default=None)
    # grug#1041: per-repo Elder complexity caps. None = leave the stored value
    # alone; unset falls back to the env default. ge=1 so a typo cannot flag
    # every function; le keeps an absurd value from disabling the source.
    complexity_cyclomatic_cap: int | None = Field(default=None, ge=1, le=1000)
    complexity_cognitive_cap: int | None = Field(default=None, ge=1, le=1000)


class RerunRequest(BaseModel):
    """SPA → api POST .../rerun payload (#305). Keyed by `repo` ("owner/name",
    what the Activity row carries). `extra='forbid'` 422s typos; `repo` +
    `persona` are pattern-constrained so junk can't reach the queue."""
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")  # owner/name
    pr_number: int
    # Pattern derived from the shared REQUESTABLE set (rerun_personas) so it
    # can't drift from the consumer's rerunnable set - this is what omitted
    # teller/walkthrough and made Teller rerun a dead capability (#581).
    persona: str = Field(pattern=requestable_pattern())


def _ensure_can_access(install: dict[str, Any], user: UserIdentity) -> None:
    """Caller must own the install OR be admin. Raises 403 otherwise."""
    if user.role == "admin":
        return
    owner_id = install.get("installed_by_user_id", "")
    if str(owner_id) != str(user.github_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="not your installation",
        )


def _ensure_install_allowlisted(install_id: int, user: UserIdentity) -> None:
    """Caller and installation must be allowlisted; admins bypass.

    Fails closed with 503 if the allowlist lookup errors.
    """
    if user.role == "admin":
        return
    if not user.allowlisted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="account not allowlisted",
        )
    try:
        allowed = is_install_allowlisted(install_id)
    except (psycopg.Error, OSError, RuntimeError) as e:
        log.error(
            "install_allowlist_lookup_failed",
            extra={"install_id": install_id, "error": f"{type(e).__name__}: {e}"},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="allowlist check unavailable",
        ) from e
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="installation not allowlisted",
        )


def _repo_owned_by_install(install: dict[str, Any], repo: str) -> bool:
    """True when `repo` ("owner/name") sits under the install's account.
    Pure string check against the stored `account_login`: no GitHub call."""
    owner, _, name = repo.partition("/")
    return (
        bool(name)
        and "/" not in name
        and owner.lower() == str(install.get("account_login", "")).lower()
    )


def _install_repo_names(install_id: int) -> set[str]:
    """Lowercased `full_name`s of every repo the install can see, from
    `GET /installation/repositories` (the same lookup update_repo_config
    uses). No page cap: a membership answer must scan every page."""
    def _fetch(token: str) -> set[str]:
        try:
            repos = paginate_all(
                token, f"{_GH_API}/installation/repositories",
                item_key="repositories", max_pages=None,
            )
        except GitHubMalformedPayload:
            log.error(
                "gh_install_repos_malformed",
                extra={"install_id": install_id, "context": "rerun_repo_check"},
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="gh_upstream_malformed",
            ) from None
        return {str(r["full_name"]).lower() for r in repos}

    return with_install_token_retry(install_id, _fetch)


def _repo_belongs_to_install(
    install_id: int, install: dict[str, Any], repo: str,
) -> bool:
    """Owner match first (free); otherwise the install's visible repo list,
    so a stale `account_login` (account rename) does not refuse a repo the
    install can still read (grug#1628)."""
    if _repo_owned_by_install(install, repo):
        return True
    return repo.lower() in _install_repo_names(install_id)


@router.get("/installations")
def list_installations(
    user: Annotated[UserIdentity, Depends(require_authenticated)],
) -> dict[str, Any]:
    """Installs owned by the current user (admin sees only own here too;
    cross-user listing is admin-only and lives at /api/v1/admin/users)."""
    items = list_user_installations(user.github_user_id)
    out: list[dict[str, Any]] = []
    for it in items:
        # Defensive: GSI1 row with corrupt/missing PK shouldn't 500
        # the whole list endpoint. Skip + log so we surface the
        # corruption without breaking the user's dashboard.
        # silent-failure-hunter P2 #6.
        pk = it.get("PK", "")
        try:
            install_id = int(pk.split("#", 1)[1])
        except (IndexError, ValueError):
            log.error(
                "list_installations_corrupt_pk",
                extra={"pk": pk, "user": user.login},
            )
            continue
        out.append({
            "install_id": install_id,
            "account_login": it.get("account_login", ""),
            "account_type": it.get("account_type", "User"),
            "installed_at": it.get("installed_at", ""),
        })
    return {"installations": out}


@router.get("/installations/{install_id}/repos")
def list_install_repos(
    install_id: int,
    user: Annotated[UserIdentity, Depends(require_authenticated)],
) -> dict[str, Any]:
    """List repos visible to this install (live from GitHub) merged with
    DDB per-repo config so the SPA can render toggle state.

    Capped at 1000 repos (10 × 100 per page); larger orgs log
    `list_repos_pagination_cap` and silently truncate. Raise the cap
    if any v1 install hits it."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)

    # Wrapped in with_install_token_retry so a 401 from GitHub
    # (App reinstall, perm change, secret rotation revoking the cached
    # token mid-warm-container) invalidates the cache + re-fetches
    # before retry. Otherwise the warm Lambda burns the bad token for
    # up to 55min. Closes #50.
    def _fetch(token: str) -> list[dict[str, Any]]:
        try:
            return paginate_all(
                token, f"{_GH_API}/installation/repositories",
                item_key="repositories", max_pages=10,
            )
        except GitHubMalformedPayload:
            # GH returned 200 but a malformed payload - distinguish from
            # "0 repos" so the caller doesn't show an empty dashboard for
            # what's really upstream broken. silent-failure-hunter P1 #3.
            log.error("gh_install_repos_malformed", extra={"install_id": install_id})
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail="gh_upstream_malformed",
            ) from None

    gh_repos = with_install_token_retry(install_id, _fetch)
    _store_install_repo_index(
        install_id, _index_from_github_repos(gh_repos), merge=False,
    )
    configs = get_repo_configs(install_id) if gh_repos else {}
    repos = [
        {
            "repo_id": r["id"],
            "full_name": r["full_name"],
            "private": r.get("private", False),
            "default_branch": r.get("default_branch", "main"),
            "config": configs[r["id"]] if r["id"] in configs else default_repo_config(),
        }
        for r in gh_repos
    ]
    return {"repos": repos}


def _toggle_enforcement(
    install_id: int, repo_id: int,
    full_name: str, default_branch: str,
    *, enable: bool,
) -> None:
    """Best-effort enforcement create/delete on persona toggle."""
    from enforcement import ensure_enforcement, remove_enforcement  # type: ignore

    parts = full_name.split("/", 1)
    if len(parts) != 2:
        return
    owner, repo_name = parts
    try:
        if enable:
            with_install_token_retry(
                install_id,
                lambda token: ensure_enforcement(
                    token, owner, repo_name, default_branch, install_id, repo_id,
                ),
                purpose=TokenPurpose.RULESET,
            )
        else:
            with_install_token_retry(
                install_id,
                lambda token: remove_enforcement(
                    token, owner, repo_name, install_id, repo_id,
                ),
                purpose=TokenPurpose.RULESET,
            )
    except Exception as e:
        if isinstance(e, httpx.HTTPStatusError):
            _invalidate_if_stale_status(install_id, e)
        log.warning(
            "enforcement_toggle_failed",
            extra={"install_id": install_id, "repo_id": repo_id,
                   "full_name": full_name, "enable": enable},
            exc_info=True,
        )


def _reconcile_required_checks(
    install_id: int, repo_id: int, full_name: str, default_branch: str,
) -> None:
    """Best-effort ruleset reconcile after a persona mode flip (grug#1202),
    so BLOCK takes effect on GitHub without a manual Fix click. Same
    best-effort posture as _toggle_enforcement: the flag is already stored,
    and a failure is logged (the next Fix / install pass reconciles again)."""
    from enforcement import reconcile_required_checks  # type: ignore

    parts = full_name.split("/", 1)
    if len(parts) != 2:
        return
    owner, repo_name = parts
    try:
        with_install_token_retry(
            install_id,
            lambda token: reconcile_required_checks(
                token, owner, repo_name, default_branch, install_id, repo_id,
            ),
            purpose=TokenPurpose.RULESET,
        )
    except Exception as e:
        if isinstance(e, httpx.HTTPStatusError):
            _invalidate_if_stale_status(install_id, e)
        log.warning(
            "enforcement_reconcile_failed",
            extra={"install_id": install_id, "repo_id": repo_id,
                   "full_name": full_name},
            exc_info=True,
        )


def _required_checks_changed(
    previous_cfg: dict[str, Any], updated_fields: dict[str, Any],
) -> bool:
    """True when a save changes which persona checks the ruleset must
    require. `updated_fields` is set_repo_config's return: only the fields
    the save actually wrote, so it is merged over the stored config."""
    from enforcement import required_persona_checks  # type: ignore

    merged = {**previous_cfg, **updated_fields}
    return required_persona_checks(previous_cfg) != required_persona_checks(merged)


@router.get("/installations/{install_id}/activity")
def list_activity(
    install_id: int,
    user: Annotated[UserIdentity, Depends(require_authenticated)],
    verdict: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Activity feed (PRD #301): the install's recent Check verdicts,
    newest-first. The `verdict` badge is DERIVED server-side from each row's
    raw facts via the single `review_types.verdict` mapper (ADR-0003) — the
    frontend renders it verbatim, never re-derives, so a mapping change heals
    history on read. Optional `?verdict=` filters to one badge; `limit` caps
    the result (default 50, clamped 1..200)."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    # Clamp the client-controlled limit in-function (not via Query(ge/le)) so
    # the route stays directly callable in unit tests — the repo's endpoint
    # tests invoke route fns directly, where a Query() default wouldn't resolve.
    limit = max(1, min(limit, 200))
    # Push both verdict and limit into SQL so Postgres returns at most `limit`
    # matching rows newest-first; the loop still re-derives the badge from raw
    # facts (ADR-0003) and enforces the filter defensively.
    fetched = list_check_verdicts(install_id, limit=limit, verdict=verdict)
    out: list[dict[str, Any]] = []
    for r in fetched:
        v = derive_verdict(
            conclusion=r["conclusion"],
            findings_count=r["findings_count"],
            degraded_reason=r.get("degraded_reason"),
        )
        if verdict is not None and v != verdict:
            continue
        out.append({
            "persona": r["persona"],
            "repo": r["repo"],
            "pr_number": r["pr_number"],
            "head_sha": r["head_sha"],
            "verdict": v,
            "summary": r["summary"],
            "findings_count": r["findings_count"],
            "created_at": r["created_at"],
            # Elder rows of a footer-named author only (grug#1437).
            **{k: r[k] for k in ("author_family", "reviewer_family") if k in r},
        })
        if len(out) >= limit:
            break
    return {"activity": out}


@router.get("/installations/{install_id}/ledger")
def list_ledger(
    install_id: int,
    repo: str,
    user: Annotated[UserIdentity, Depends(require_authenticated)],
    verdict: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Review-findings ledger (#361): the stored findings for `repo`, read with
    the same install-owner gate and `?verdict=` / `limit` shape as the
    activity feed. Ledger rows are repo-scoped, so `repo` must belong to the
    install's account (404 otherwise - never confirm another account's repo)."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    if not _repo_owned_by_install(install, repo):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="repo not found")
    limit = max(1, min(limit, 200))
    # The store filters before its LIMIT: filtering the capped rows here would
    # let a sparse `?verdict=` under-return (matches stranded past the cap).
    return {"ledger": list_ledger_rows(repo, limit=limit, verdict=verdict)}


@router.post(
    "/installations/{install_id}/rerun",
    status_code=status.HTTP_202_ACCEPTED,
)
def rerun_check(
    install_id: int,
    body: RerunRequest,
    user: Annotated[UserIdentity, Depends(require_allowlisted)],
) -> dict[str, str]:
    """Re-run one persona's check on a PR (#305, ADR-0004). Enqueues to
    `grug-rerun-jobs` and returns 202; the webhook re-runs on the PR's CURRENT
    head and upserts the verdict (heal-in-place / append). Caller must own the
    install. The re-run acts with the INSTALL's GitHub token, and `repo` must
    belong to the install (404 otherwise), so a junk repo never reaches the
    queue and retries into its DLQ (grug#1628)."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    _ensure_install_allowlisted(install_id, user)
    if not _repo_belongs_to_install(install_id, install, body.repo):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="repo not found")

    from rerun import enqueue_rerun

    try:
        enqueue_rerun(
            install_id=install_id,
            repo=body.repo,
            pr_number=body.pr_number,
            persona=body.persona,
        )
    except RuntimeError as e:
        log.error("rerun_enqueue_misconfigured", extra={"detail": str(e)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="re-run queue not available",
        ) from e
    return {"status": "queued"}


@router.post(
    "/installations/{install_id}/rerun-all",
    status_code=status.HTTP_202_ACCEPTED,
)
def rerun_all_errored(
    install_id: int,
    user: Annotated[UserIdentity, Depends(require_allowlisted)],
) -> dict[str, int]:
    """Re-run EVERY currently-`errored` row for an install (#306) — the
    outage-recovery move ("Elder failed on 12 PRs → one click"). Fans each
    DISTINCT `(repo, pr, persona)` errored row into `grug-rerun-jobs`; the
    per-install FIFO `MessageGroupId` paces the batch (no concurrent LLM burst)
    and content-dedup drops any row already in-flight from a single re-run.
    Returns the count queued. The verdict is re-derived server-side (ADR-0003),
    so the set heals if the verdict mapping changes."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    _ensure_install_allowlisted(install_id, user)

    from rerun import enqueue_rerun

    seen: set[tuple[str, int, str]] = set()
    # Fetched at most once, and only if some row's owner does not match.
    visible: set[str] | None = None
    queued = 0
    for r in list_check_verdicts(install_id, limit=None, verdict="errored"):
        v = derive_verdict(
            conclusion=r["conclusion"],
            findings_count=r["findings_count"],
            degraded_reason=r.get("degraded_reason"),
        )
        if v != "errored":
            continue
        key = (r["repo"], int(r["pr_number"]), r["persona"])
        if key in seen:  # same (repo,pr,persona) across heads → one job (dedup)
            continue
        seen.add(key)
        if not _repo_owned_by_install(install, r["repo"]):
            if visible is None:
                visible = _install_repo_names(install_id)
            if str(r["repo"]).lower() not in visible:
                log.warning(
                    "rerun_all_skipped_foreign_repo",
                    extra={"install_id": install_id, "repo": r["repo"]},
                )
                continue
        try:
            enqueue_rerun(
                install_id=install_id,
                repo=r["repo"],
                pr_number=int(r["pr_number"]),
                persona=r["persona"],
            )
        except RuntimeError as e:
            log.error("rerun_all_enqueue_misconfigured", extra={"detail": str(e)})
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="re-run queue not available",
            ) from e
        queued += 1
    return {"queued": queued}


def _sync_enforcement_after_save(
    install_id: int, repo_id: int, full_name: str, default_branch: str,
    previous_cfg: dict[str, Any], cfg: dict[str, Any],
) -> None:
    """Bring the repo's ruleset in line with a settings save: a tpm toggle
    creates or deletes it; otherwise a change to the required persona set
    reconciles it (grug#1202). Pulled out of update_repo_config to keep that
    route under the complexity cap."""
    was_enabled = previous_cfg.get("tpm_enabled", True)
    # Read the MERGED config, not the request body: on a sparse update the
    # body's tpm_enabled is None and the stored value is what actually
    # applies. Reading the body here would treat "not mentioned" as a change
    # (FLINT, PR #751).
    now_enabled = cfg.get("tpm_enabled", was_enabled)
    if now_enabled and not was_enabled:
        _toggle_enforcement(install_id, repo_id, full_name, default_branch, enable=True)
        _invalidate_enforcement_cache(install_id, repo_id)
    elif was_enabled and not now_enabled:
        _toggle_enforcement(install_id, repo_id, full_name, default_branch, enable=False)
        _invalidate_enforcement_cache(install_id, repo_id)
    elif now_enabled and _required_checks_changed(previous_cfg, cfg):
        # grug#1202: a persona mode flip (e.g. Elder WARN -> BLOCK) changes
        # which checks the ruleset must require. Reconcile here, on the save
        # itself, so the dashboard flip takes effect without a Fix click.
        # The two branches above already cover a tpm toggle: enable runs
        # ensure_enforcement (which applies the modes), disable deletes.
        _reconcile_required_checks(install_id, repo_id, full_name, default_branch)
        _invalidate_enforcement_cache(install_id, repo_id)


@router.put("/installations/{install_id}/repos/{repo_id}/config")
def update_repo_config(
    install_id: int,
    repo_id: int,
    body: RepoConfigPayload,
    user: Annotated[UserIdentity, Depends(require_allowlisted)],
) -> dict[str, Any]:
    """Upsert per-repo persona toggle. Caller must own the install."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    _ensure_install_allowlisted(install_id, user)

    # Verify repo really belongs to the install — stops a caller from
    # setting overrides for repos they can't reach.
    #
    # Seer CRITICAL on PR #43: earlier check used `GET /repositories/{id}`
    # which returns 200 for ANY public repo regardless of install access.
    # Now enumerate via `GET /installation/repositories` (the dedicated
    # endpoint that lists ONLY this install's repos) and verify
    # membership — checking the short-lived installation repo index first,
    # and falling back to an uncapped early-exit scan on cache miss so
    # repositories beyond page 10 remain writable.
    cached = _lookup_cached_repo(install_id, repo_id)
    if cached is not None:
        full_name, default_branch = cached
    else:
        def _lookup(token: str) -> tuple[str, str] | None:
            return _resolve_repo_from_github(
                token,
                install_id,
                repo_id,
                max_pages=None,
                raise_on_malformed=True,
                malformed_context="update_repo_config",
            )

        found = with_install_token_retry(install_id, _lookup)
        if found is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="repo not visible to install",
            )
        full_name, default_branch = found

    previous_cfg = get_repo_config(install_id, repo_id)
    cfg = set_repo_config(
        install_id=install_id, repo_id=repo_id,
        repo_full_name=full_name, tpm_enabled=body.tpm_enabled,
        updated_by_user_id=user.github_user_id,
        code_reviewer_enabled=body.code_reviewer_enabled,
        code_reviewer_blocking=body.code_reviewer_blocking,
        guard_enabled=body.guard_enabled,
        guard_blocking=body.guard_blocking,
        warder_enabled=body.warder_enabled,
        warder_gate_blocking=body.warder_gate_blocking,
        sentinel_enabled=body.sentinel_enabled,
        pulse_enabled=body.pulse_enabled,
        pulse_delivery=body.pulse_delivery,
        pulse_comment_nudge_enabled=body.pulse_comment_nudge_enabled,
        smasher_enabled=body.smasher_enabled,
        walkthrough_enabled=body.walkthrough_enabled,
        dep_watch_enabled=body.dep_watch_enabled,
        reopen_watch_enabled=body.reopen_watch_enabled,
        guard_hygiene_watch_enabled=body.guard_hygiene_watch_enabled,
        issue_dor_enabled=body.issue_dor_enabled,
        check_run_reconcile_enabled=body.check_run_reconcile_enabled,
        tpm_in_scope_blocking=body.tpm_in_scope_blocking,
        complexity_cyclomatic_cap=body.complexity_cyclomatic_cap,
        complexity_cognitive_cap=body.complexity_cognitive_cap,
    )
    log.info(
        "repo_config_updated",
        extra={
            "install_id": install_id, "repo_id": repo_id,
            "full_name": full_name, "by_user": user.login,
            **cfg,
        },
    )

    _sync_enforcement_after_save(
        install_id, repo_id, full_name, default_branch, previous_cfg, cfg,
    )

    return {"repo_id": repo_id, "full_name": full_name, "config": cfg}


def _degraded_enforcement_result(
    install_id: int,
    repo_id: int,
    cfg: Mapping[str, Any],
    exc: Exception,
) -> dict[str, Any]:
    """Build the degraded enforcement response from stored repo config."""
    stored_id = cfg.get("enforcement_ruleset_id")
    fallback_state = "grug_managed" if stored_id is not None else "unknown"
    log.warning(
        "enforcement_detect_fallback",
        extra={
            "install_id": install_id,
            "repo_id": repo_id,
            "kind": type(exc).__name__,
            "status": getattr(getattr(exc, "response", None), "status_code", None),
            "fallback_state": fallback_state,
        },
    )
    return {"repo_id": repo_id, "enforcement_state": fallback_state, "degraded": True}


def _resolve_batch_repo_index(
    token: str,
    install_id: int,
    needed_ids: Sequence[int],
) -> tuple[dict[int, tuple[str, str]], bool]:
    """Resolve repo metadata for a batch of repo_ids using the two-tier
    installation repo index first, falling back to one paginated scan."""
    index = _repo_index_cache.get(install_id)
    if index is None:
        try:
            shared = get_install_repo_index(install_id)
        except (DatabaseUrlMissingError, psycopg.Error) as e:
            _log_repo_index_store_error("read", install_id, e)
            shared = None
        if shared is not None:
            _repo_index_cache.put(install_id, shared, merge=False)
            index = shared
    if index is not None and all(rid in index for rid in needed_ids):
        return index, True
    try:
        repos = paginate_all(
            token,
            f"{_GH_API}/installation/repositories",
            item_key="repositories",
            max_pages=10,
        )
    except GitHubMalformedPayload:
        return {}, False
    scanned = _index_from_github_repos(repos)
    if scanned:
        _store_install_repo_index(install_id, scanned, merge=False)
    return scanned, False


def _detect_repo_in_batch(
    token: str,
    install_id: int,
    repo_id: int,
    full_name: str,
    default_branch: str,
    from_cache: bool,
    cfg: Mapping[str, Any],
    detect_fn: Any,
    check_name: str,
) -> tuple[dict[str, Any], bool, bool]:
    """Run live enforcement detection for one repo inside a batch worker.

    Returns `(result_dict, cacheable, stale_repo_index)`. Re-raises 401 so
    `with_install_token_retry` can refresh the installation token once.
    """
    owner, repo_name = full_name.split("/", 1)
    try:
        state = detect_fn(
            token, owner, repo_name, default_branch, check_name,
        ).state
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code == 401:
            raise
        stale = from_cache and e.response is not None and e.response.status_code in (403, 404)
        return _degraded_enforcement_result(install_id, repo_id, cfg, e), False, stale
    except httpx.RequestError as e:
        return _degraded_enforcement_result(install_id, repo_id, cfg, e), False, False
    stale = from_cache and state == "permission_denied"
    return {"repo_id": repo_id, "enforcement_state": state}, True, stale


def _fan_out_batch_detection(
    token: str,
    install_id: int,
    visible_missed: Sequence[int],
    repo_index: Mapping[int, tuple[str, str]],
    from_cache: bool,
    configs: Mapping[int, Mapping[str, Any]],
    detect_fn: Any,
    check_name: str,
) -> dict[int, dict[str, Any]]:
    """Fan out live enforcement detection across visible cache-missed repos
    using a bounded ThreadPoolExecutor and write non-degraded hits to cache."""
    batch_out: dict[int, dict[str, Any]] = {}
    fresh_to_cache: dict[int, str] = {}
    stale_index = False
    auth_error: httpx.HTTPStatusError | None = None
    workers = min(_ENFORCEMENT_BATCH_MAX_WORKERS, len(visible_missed))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _detect_repo_in_batch,
                token,
                install_id,
                rid,
                repo_index[rid][0],
                repo_index[rid][1],
                from_cache,
                configs.get(rid, {}),
                detect_fn,
                check_name,
            ): rid
            for rid in visible_missed
        }
        for fut in as_completed(futures):
            rid = futures[fut]
            try:
                item, cacheable, stale = fut.result()
            except httpx.HTTPStatusError as e:
                if auth_error is None:
                    auth_error = e
                continue
            batch_out[rid] = item
            if cacheable:
                fresh_to_cache[rid] = item["enforcement_state"]
            if stale:
                stale_index = True

    if auth_error is not None:
        raise auth_error
    if stale_index:
        _invalidate_install_repo_index(install_id)
    if fresh_to_cache:
        _store_enforcement_states(install_id, fresh_to_cache)
    return batch_out


@router.post("/installations/{install_id}/enforcement/batch")
def get_enforcement_batch(
    install_id: int,
    body: EnforcementBatchRequest,
    user: Annotated[UserIdentity, Depends(require_authenticated)],
) -> dict[str, Any]:
    """Batch live enforcement detection backed by the two-tier 60s cache."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)

    repo_ids = list(dict.fromkeys(body.repo_ids))
    if not repo_ids:
        return {"results": []}

    cached = _get_cached_enforcement_states(install_id, repo_ids)
    missed_ids = [rid for rid in repo_ids if rid not in cached]
    if not missed_ids:
        return {
            "results": [
                {"repo_id": rid, "enforcement_state": cached[rid]}
                for rid in repo_ids
            ],
        }

    from enforcement import GRUG_DOR_CHECK_NAME  # type: ignore
    from github_rulesets_client import detect_enforcement  # type: ignore

    configs = get_repo_configs(install_id)
    visible_missed_ref: list[int] | None = None

    def _detect_batch(token: str) -> dict[int, dict[str, Any]]:
        nonlocal visible_missed_ref
        repo_index, from_cache = _resolve_batch_repo_index(token, install_id, missed_ids)
        visible_missed = [rid for rid in missed_ids if rid in repo_index]
        visible_missed_ref = visible_missed
        if not visible_missed:
            return {}
        return _fan_out_batch_detection(
            token,
            install_id,
            visible_missed,
            repo_index,
            from_cache,
            configs,
            detect_enforcement,
            GRUG_DOR_CHECK_NAME,
        )

    try:
        detected = with_install_token_retry(
            install_id, _detect_batch, purpose=TokenPurpose.RULESET,
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        fallback_ids = visible_missed_ref if visible_missed_ref is not None else missed_ids
        detected = {
            rid: _degraded_enforcement_result(install_id, rid, configs.get(rid, {}), e)
            for rid in fallback_ids
        }

    results: list[dict[str, Any]] = []
    for rid in repo_ids:
        if rid in cached:
            results.append({"repo_id": rid, "enforcement_state": cached[rid]})
        elif rid in detected:
            results.append(detected[rid])
    return {"results": results}


@router.get("/installations/{install_id}/repos/{repo_id}/enforcement")
def get_enforcement(
    install_id: int,
    repo_id: int,
    user: Annotated[UserIdentity, Depends(require_authenticated)],
) -> dict[str, Any]:
    """Live enforcement detection — queries GitHub Rulesets + legacy BP."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)

    cached = _get_cached_enforcement_states(install_id, (repo_id,))
    if repo_id in cached:
        return {"repo_id": repo_id, "enforcement_state": cached[repo_id]}

    from enforcement import GRUG_DOR_CHECK_NAME  # type: ignore
    from github_rulesets_client import detect_enforcement  # type: ignore

    def _detect(token: str) -> dict[str, Any]:
        resolved = _resolve_repo_with_source(token, install_id, repo_id)
        if not resolved:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="repo not found")
        full_name, default_branch, from_cache = resolved
        owner, repo_name = full_name.split("/", 1)
        try:
            # #686: detect_enforcement now also returns the live-matched ruleset
            # id. This endpoint's HTTP response shape is unchanged - callers get
            # the state string only.
            state = detect_enforcement(
                token, owner, repo_name, default_branch, GRUG_DOR_CHECK_NAME,
            ).state
        except httpx.HTTPStatusError as e:
            if from_cache:
                _invalidate_if_stale_status(install_id, e)
            raise
        if from_cache and state == "permission_denied":
            _invalidate_install_repo_index(install_id)
        return {"repo_id": repo_id, "enforcement_state": state}

    try:
        res = with_install_token_retry(install_id, _detect, purpose=TokenPurpose.RULESET)
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        # Resilient fallback (dashboard 429 storm). GitHub rate-limited the
        # LIVE detection even after the client's bounded jittered retries.
        # Rather than 500 — or let the UI render a false "⚠ not enforced" off
        # a missing answer — degrade to the last-known STORED state: if Grug
        # has a stored ruleset id it created, report grug_managed; otherwise
        # we genuinely don't know → "unknown" (the badge shows "checking…",
        # never a false warning). `degraded` flags it for the client + DD.
        cfg = get_repo_config(install_id, repo_id)
        return _degraded_enforcement_result(install_id, repo_id, cfg, e)
    _store_enforcement_states(install_id, {repo_id: res["enforcement_state"]})
    return res


@router.post("/installations/{install_id}/repos/{repo_id}/enforcement")
def fix_enforcement(
    install_id: int,
    repo_id: int,
    user: Annotated[UserIdentity, Depends(require_allowlisted)],
) -> dict[str, Any]:
    """Create Grug-managed enforcement ruleset (the "Fix" button)."""
    install = get_installation(install_id)
    if not install:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="install not found")
    _ensure_can_access(install, user)
    _ensure_install_allowlisted(install_id, user)

    from enforcement import ensure_enforcement  # type: ignore

    def _fix(token: str) -> dict[str, Any]:
        resolved = _resolve_repo_with_source(token, install_id, repo_id)
        if not resolved:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="repo not found")
        full_name, default_branch, from_cache = resolved
        owner, repo_name = full_name.split("/", 1)
        try:
            state = ensure_enforcement(token, owner, repo_name, default_branch, install_id, repo_id)
        except httpx.HTTPStatusError as e:
            if from_cache:
                _invalidate_if_stale_status(install_id, e)
            raise
        if from_cache and state == "permission_denied":
            _invalidate_install_repo_index(install_id)
        return {"repo_id": repo_id, "enforcement_state": state}

    try:
        res = with_install_token_retry(install_id, _fix, purpose=TokenPurpose.RULESET)
    except httpx.HTTPStatusError as e:
        # GitHub rejected the ruleset create/update (e.g. 422 validation:
        # duplicate name, invalid rule, or the App lacks administration:write).
        # Surface an ACTIONABLE error instead of a raw 500 — the old behavior
        # made the dashboard "fix" button silently do nothing. The GitHub body
        # carries the reason; pass a trimmed version through to the client.
        gh_status = e.response.status_code
        detail = (e.response.text or "")[:300]
        log.warning(
            "fix_enforcement_github_rejected",
            extra={"install_id": install_id, "repo_id": repo_id,
                   "gh_status": gh_status, "detail": detail},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"GitHub rejected the ruleset ({gh_status}): {detail}",
        ) from e
    except httpx.RequestError as e:
        # Transport-level failure (DNS, connect/read timeout, connection
        # reset) reaching GitHub, even after with_install_token_retry's
        # bounded retries. Unlike HTTPStatusError this carries NO response -
        # GitHub is unreachable, not rejecting - so the old code let it
        # propagate as an opaque 500 (#331). Return 503 (retryable) with a
        # structured log so the dashboard "Fix" button shows an actionable
        # "try again" and DD can alert. Mirrors get_enforcement's
        # (HTTPStatusError, RequestError) handling on this same resource.
        log.warning(
            "fix_enforcement_transport_error",
            extra={"install_id": install_id, "repo_id": repo_id,
                   "kind": type(e).__name__, "err": str(e)},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub unreachable while applying enforcement; please retry.",
        ) from e
    _invalidate_enforcement_cache(install_id, repo_id)
    return res


def _resolve_repo_from_github(
    token: str,
    install_id: int,
    repo_id: int,
    *,
    max_pages: int | None = 10,
    raise_on_malformed: bool = False,
    malformed_context: str = "",
) -> tuple[str, str] | None:
    """Query `/installation/repositories` with early exit for `repo_id`,
    update the cached installation index with discovered repos, and return
    `(full_name, default_branch)` if found or None."""
    try:
        repos = paginate_all(
            token,
            f"{_GH_API}/installation/repositories",
            item_key="repositories",
            max_pages=max_pages,
            stop_when=lambda r: r.get("id") == repo_id,
        )
    except GitHubMalformedPayload:
        if raise_on_malformed:
            log.error(
                "gh_install_repos_malformed",
                extra={"install_id": install_id, "context": malformed_context},
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="gh_upstream_malformed",
            ) from None
        # Preserve the old lenient shape for enforcement routes: a malformed
        # page reads as empty, so the repo simply isn't found and the caller 404s.
        return None
    scanned = _index_from_github_repos(repos)
    if scanned:
        _store_install_repo_index(install_id, scanned, merge=True)
    return scanned.get(repo_id)


def _resolve_repo_with_source(
    token: str,
    install_id: int,
    repo_id: int,
    *,
    max_pages: int | None = 10,
) -> tuple[str, str, bool] | None:
    """Resolve `(full_name, default_branch, from_cache)` for `repo_id` within
    `install_id`, checking the short-lived installation index before calling
    GitHub."""
    cached = _lookup_cached_repo(install_id, repo_id)
    if cached is not None:
        return cached[0], cached[1], True
    found = _resolve_repo_from_github(
        token, install_id, repo_id, max_pages=max_pages,
    )
    if found is None:
        return None
    return found[0], found[1], False


def _resolve_repo(
    token: str, install_id: int, repo_id: int,
) -> tuple[str, str] | None:
    """Find repo full_name + default_branch from the installation's repos.

    Checks the short-lived installation repo index first; on a miss, scans
    `/installation/repositories` with early exit, capped at 10 pages
    (1000 repos) — same limit as `_fetch` — so a large install can't exhaust
    the api request budget on a repo not found in its first N pages.
    """
    resolved = _resolve_repo_with_source(token, install_id, repo_id, max_pages=10)
    if resolved is None:
        return None
    return resolved[0], resolved[1]
