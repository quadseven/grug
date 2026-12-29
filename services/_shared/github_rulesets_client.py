"""GitHub Repository Rulesets API client — create/list/delete + enforcement detection.

Wraps the Rulesets endpoints Grug needs for automatic DoR enforcement.
Also queries legacy branch protection for repos that haven't migrated.
Tokens fetched per-installation via github_app_auth.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Literal, NamedTuple
from urllib.parse import quote

import httpx

import http_pool

_GH_API = "https://api.github.com"

GRUG_RULESET_PREFIX = "Grug - "
GRUG_RULESET_PREFIXES = (GRUG_RULESET_PREFIX, "Grug " + "\u2014" + " ")

# `permission_denied` (grug#1001): GitHub 403'd a check for a reason that is
# not a rate limit (the App grant lacks administration access). Grug cannot see
# enforcement there, which is different from "nothing enforces the check".
EnforcementState = Literal["grug_managed", "external", "none", "permission_denied"]


class EnforcementDetection(NamedTuple):
    """What `detect_enforcement` found, and WHICH ruleset it found it in.

    The id is the load-bearing half (#686). Classification can reach
    `grug_managed` through the name-prefix heuristic on a ruleset whose id
    is NOT the one on file - a rename or other drift leaves the stored id
    stale (grug#565). A caller that then self-heals against the STORED id
    calls `get_ruleset(stale_id)`, 404s, gets swallowed by a broad except,
    and silently never heals that repo. Returning the live-matched id is
    what makes the heal target something that exists.

    `ruleset_id` is None whenever no specific ruleset was matched:
    `external` via legacy branch protection, and every `none`.
    """

    state: EnforcementState
    ruleset_id: int | None = None


log = logging.getLogger("grug.rulesets")

_HEADERS_TEMPLATE = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# --- Resilient GET (#272 follow-up: dashboard 429 storm) -------------------
# The dashboard fans out one /enforcement request per repo in parallel, each
# of which calls GitHub's rulesets API; the burst trips GitHub's secondary
# rate limit (429, sometimes 403 + Retry-After). A bare raise_for_status made
# the whole enforcement check fail → the UI showed a false "not enforced".
#
# Budget note: these GETs run inside a user-facing grug-api request, so the
# retry budget is deliberately SMALL — a few jittered, short backoffs to ride
# out a transient burst. A SUSTAINED rate limit is NOT waited out here; it
# exhausts fast and the caller (get_enforcement) falls back to the last-known
# stored state. Resilience = small retries + jitter + graceful fallback, not
# long blocking waits on a user-facing request.
_GET_RETRY_ATTEMPTS = 3          # 1 initial + 2 retries
_GET_RETRY_BASE_DELAY = 0.3      # seconds; grows 0.3 → 0.6 → ...
_GET_RETRY_MAX_DELAY = 2.0       # cap per-attempt sleep (+ caps honored Retry-After)
_GET_RETRYABLE_STATUSES = frozenset((429, 502, 503, 504))


def _auth_headers(install_token: str) -> dict[str, str]:
    return {**_HEADERS_TEMPLATE, "Authorization": f"Bearer {install_token}"}


def _RETRY_SLEEP(seconds: float) -> None:  # noqa: N802 — mockable seam (matches llm_client)
    """Indirection so tests can stub the wait without real time passing."""
    time.sleep(seconds)


def _is_rate_limited(resp: httpx.Response) -> bool:
    """Retryable rate-limit / transient signal. 429 + 5xx always; a 403 only
    when it carries a rate-limit signal (Retry-After, or exhausted primary
    quota via X-RateLimit-Remaining: 0) — NOT a plain permission 403."""
    if resp.status_code in _GET_RETRYABLE_STATUSES:
        return True
    if resp.status_code == 403:
        return (
            "retry-after" in resp.headers
            or resp.headers.get("x-ratelimit-remaining") == "0"
        )
    return False


def _is_permission_denied(resp: httpx.Response) -> bool:
    """A 403 that is NOT a rate-limit signal: the App grant lacks the access."""
    return resp.status_code == 403 and not _is_rate_limited(resp)


def _retry_delay(attempt: int, resp: httpx.Response | None) -> float:
    """Equal-jitter exponential backoff, honoring (capped) Retry-After.

    Equal jitter (`base/2 + rand(0, base/2)`) de-syncs the dashboard's
    parallel retries so they don't re-collide into a fresh burst, while
    still guaranteeing a meaningful minimum wait. Retry-After (seconds) is
    respected but capped at _GET_RETRY_MAX_DELAY to stay inside the request
    budget — a longer limit is handled by the caller's fallback, not a wait.
    """
    base = min(_GET_RETRY_BASE_DELAY * (2 ** attempt), _GET_RETRY_MAX_DELAY)
    if resp is not None:
        retry_after = resp.headers.get("retry-after")
        if retry_after:
            try:
                base = min(max(base, float(int(retry_after))), _GET_RETRY_MAX_DELAY)
            except (TypeError, ValueError):
                pass  # HTTP-date form (rare for GH) — fall back to backoff
    return base / 2 + random.uniform(0, base / 2)


def _get_with_retry(
    url: str, *, install_token: str, timeout: float = 10.0, op: str,
) -> httpx.Response:
    """GET with bounded jittered retries on rate-limit / transient errors.

    Returns the final response (caller decides on `raise_for_status`). Retries
    a rate-limited (429 / rate-limit-403) or 5xx response, and transport
    errors, up to `_GET_RETRY_ATTEMPTS`; logs each retry + an exhausted line so
    the storm is visible in DD. Does NOT swallow — a non-retryable status is
    returned as-is, and a transport error on the final attempt re-raises.
    """
    headers = _auth_headers(install_token)
    last_exc: httpx.RequestError | None = None
    resp: httpx.Response | None = None
    for attempt in range(_GET_RETRY_ATTEMPTS):
        last = attempt == _GET_RETRY_ATTEMPTS - 1
        try:
            resp = http_pool.github_get(url, headers=headers, timeout=timeout)
        except httpx.RequestError as e:
            last_exc = e
            if last:
                log.warning(
                    "rulesets_get_retry_exhausted",
                    extra={"op": op, "attempts": _GET_RETRY_ATTEMPTS,
                           "kind": type(e).__name__},
                )
                raise
            delay = _retry_delay(attempt, None)
            log.warning(
                "rulesets_get_retry",
                extra={"op": op, "attempt": attempt + 1, "kind": type(e).__name__,
                       "delay_s": round(delay, 3)},
            )
            _RETRY_SLEEP(delay)
            continue
        if not last and _is_rate_limited(resp):
            delay = _retry_delay(attempt, resp)
            log.warning(
                "rulesets_get_retry",
                extra={"op": op, "attempt": attempt + 1,
                       "status": resp.status_code,
                       "retry_after": resp.headers.get("retry-after"),
                       "delay_s": round(delay, 3)},
            )
            _RETRY_SLEEP(delay)
            continue
        if _is_rate_limited(resp):
            # Out of attempts on a rate-limited response — surface it (the
            # caller's fallback handles sustained limits). Make it visible.
            log.warning(
                "rulesets_get_retry_exhausted",
                extra={"op": op, "attempts": _GET_RETRY_ATTEMPTS,
                       "status": resp.status_code},
            )
        return resp
    # Unreachable (loop always returns/raises), but satisfies type checkers.
    if resp is not None:
        return resp
    assert last_exc is not None
    raise last_exc


def create_ruleset(
    install_token: str,
    owner: str,
    repo: str,
    name: str,
    status_check_contexts: list[str],
    integration_id: int | None = None,
) -> dict:
    """Create a ruleset requiring status checks on the default branch.

    With `integration_id`, every required check is pinned to that GitHub App,
    so a same-named check from any other App or workflow cannot satisfy it."""
    body = {
        "name": name,
        "target": "branch",
        "enforcement": "active",
        "conditions": {
            "ref_name": {
                "include": ["~DEFAULT_BRANCH"],
                "exclude": [],
            },
        },
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    # OMIT integration_id — GitHub's ruleset schema rejects a
                    # null integration_id ("Invalid property /rules/0: data
                    # matches no possible input", 422), which broke every
                    # enforcement "fix". integration_id is optional; sending
                    # just {context} requires the check by name regardless of
                    # which app reports it. A caller that wants the check
                    # pinned passes a real (non-null) integration_id.
                    "required_status_checks": [
                        {"context": ctx}
                        if integration_id is None
                        else {"context": ctx, "integration_id": integration_id}
                        for ctx in status_check_contexts
                    ],
                },
            },
        ],
    }
    resp = http_pool.github_post(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/rulesets",
        json=body,
        headers=_auth_headers(install_token),
        timeout=10,
    )
    if resp.status_code >= 400:
        # Log GitHub's validation detail before raising — a 422 here is
        # otherwise opaque (raise_for_status drops the body), and it's exactly
        # what the dashboard "fix" button hit. The body names the real cause
        # (duplicate ruleset name / invalid rule param / missing perm).
        log.warning(
            "create_ruleset_rejected",
            extra={
                "owner": owner, "repo": repo, "ruleset_name": name,
                "status": resp.status_code,
                "body": resp.text[:600],
            },
        )
    resp.raise_for_status()
    return resp.json()


def update_ruleset(
    install_token: str,
    owner: str,
    repo: str,
    ruleset_id: int,
    rules: list[dict],
) -> dict:
    """Replace an existing ruleset's rules array.

    Used to heal a Grug-managed ruleset that still names a stale check
    title (e.g. a pre-rename em-dash alias) after the canonical check
    name changes - without this, an already-enrolled repo's required
    check is silently pinned to a title Grug no longer posts as primary.

    Takes the FULL `rules` array (every rule the ruleset has, with only the
    specific rule/contexts the caller means to change actually modified),
    not a synthesized required_status_checks-only list (FLINT #685):
    PUT /rulesets/{id} is not documented as a partial-update endpoint, and
    a body built from only the one rule type this client cares about risks
    silently dropping any OTHER rule (deletion protection, non-fast-forward,
    etc.) an admin added to the same ruleset. The caller is responsible for
    fetching the current ruleset (get_ruleset) and passing back its `rules`
    with the minimal targeted edit applied.
    """
    body = {"rules": rules}
    resp = http_pool.github_put(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/rulesets/{ruleset_id}",
        json=body,
        headers=_auth_headers(install_token),
        timeout=10,
    )
    if resp.status_code >= 400:
        log.warning(
            "update_ruleset_rejected",
            extra={
                "owner": owner, "repo": repo, "ruleset_id": ruleset_id,
                "status": resp.status_code,
                "body": resp.text[:600],
            },
        )
    resp.raise_for_status()
    return resp.json()


def delete_ruleset(
    install_token: str,
    owner: str,
    repo: str,
    ruleset_id: int,
) -> None:
    """Delete a ruleset by ID."""
    resp = http_pool.github_delete(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/rulesets/{ruleset_id}",
        headers=_auth_headers(install_token),
        timeout=10,
    )
    resp.raise_for_status()


# Rulesets are per-repo config, not data: even ruleset-heavy repos carry a
# handful. 5 pages x 100 is far past plausible; the cap exists so a pagination
# bug can never spin (same posture as _INSTALL_REPOS_MAX_PAGES).
_RULESETS_MAX_PAGES = 5


def list_rulesets(
    install_token: str,
    owner: str,
    repo: str,
) -> list[dict]:
    """List all rulesets for a repository. Resilient to GitHub's secondary
    rate limit (the dashboard fan-out burst) via bounded jittered retries.

    Paginated (grug#570): the endpoint defaults to 30 per page, so a repo
    with more rulesets than one page would silently hide the rest from
    enforcement detection. Same log-and-truncate cap posture as
    ``list_installation_repos`` - never spin.

    GitHub's LIST endpoint returns SUMMARIES ONLY - id, name, target,
    enforcement, source, timestamps - it does NOT include ``rules``
    (verified live, grug#567). Callers that need to inspect a ruleset's
    actual rules (e.g. required_status_checks) must fetch full detail
    per candidate via ``get_ruleset()``.
    """
    out: list[dict] = []
    for page in range(1, _RULESETS_MAX_PAGES + 1):
        resp = _get_with_retry(
            f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
            f"/rulesets?per_page=100&page={page}",
            install_token=install_token,
            op="list_rulesets",
        )
        resp.raise_for_status()
        batch = resp.json() or []
        out.extend(batch)
        if len(batch) < 100:
            break
    else:
        log.warning(
            "rulesets_pagination_cap",
            extra={"owner": owner, "repo": repo, "count": len(out)},
        )
    return out


def get_ruleset(
    install_token: str,
    owner: str,
    repo: str,
    ruleset_id: int,
) -> dict:
    """Fetch a single ruleset's FULL detail, including ``rules`` (the
    LIST endpoint omits this - grug#567). Resilient to GitHub's secondary
    rate limit via the same bounded jittered retries as list_rulesets."""
    resp = _get_with_retry(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/rulesets/{ruleset_id}",
        install_token=install_token,
        op="get_ruleset",
    )
    resp.raise_for_status()
    return resp.json()


def _acceptable_names(check_name: str) -> tuple[str, ...]:
    """Primary check title plus cutover aliases (tribe nomenclature)."""
    try:
        from personas.tribe import acceptable_check_names
        return acceptable_check_names(check_name)
    except Exception:  # noqa: BLE001 - rulesets client must not depend on tribe import
        return (check_name,)


def _check_name_in_ruleset(ruleset: dict, check_name: str) -> bool:
    """Return True if any required_status_checks rule matches primary or alias."""
    names = set(_acceptable_names(check_name))
    for rule in ruleset.get("rules", []):
        if rule.get("type") != "required_status_checks":
            continue
        for check in rule.get("parameters", {}).get("required_status_checks", []):
            if check.get("context") in names:
                return True
    return False


def _check_name_in_legacy(legacy_data: dict, check_name: str) -> bool:
    """Check both legacy ``contexts`` and newer ``checks`` array formats."""
    names = set(_acceptable_names(check_name))
    for ctx in legacy_data.get("contexts", []):
        if ctx in names:
            return True
    for check in legacy_data.get("checks", []):
        if isinstance(check, dict) and check.get("context") in names:
            return True
    return False


_INSTALL_REPOS_MAX_PAGES = 10  # 1000 repos - same v1 cap as the api's list_repos


def list_installation_repos(install_token: str) -> list[dict]:
    """Enumerate the repos this installation grants access to
    (``GET /installation/repositories``, paginated).

    Returns ``[{"id", "full_name", "default_branch"}]``. This is the
    GROUND-TRUTH denominator for "repos grug is expected to act on" - the
    #460 re-emission pass discovered live that the store's REPO# rows are
    written only on explicit config changes, so a defaults-only install
    has ZERO rows and any store-driven enumeration is empty. GitHub owns
    the install-repo relationship; the store overlays per-repo opt-outs.
    Page cap mirrors the api's list_repos (log + truncate, never spin).
    """
    out: list[dict] = []
    for page in range(1, _INSTALL_REPOS_MAX_PAGES + 1):
        resp = _get_with_retry(
            f"{_GH_API}/installation/repositories?per_page=100&page={page}",
            install_token=install_token,
            op="installation_repositories",
        )
        resp.raise_for_status()
        repos = (resp.json() or {}).get("repositories", [])
        if not repos:
            break
        for r in repos:
            # ARCHIVED repos are excluded from the denominator. GitHub
            # rejects every write to an archived repo, so grug can never
            # create the ruleset that would make it enforced - it emits
            # `enforcement_type:none` forever and pins the enforcement-gap
            # monitor red permanently. Live proof: `quadseven/grugthink`
            # was archived 2026-07-18 and the monitor has been in Alert
            # since 2026-07-17T21:21, unfixable by any action.
            #
            # This is a DENOMINATOR correctness fix, not a way to hide a
            # gap: an archived repo has no PRs to merge, so there is no
            # enforcement to be missing. The other two repos in that alert
            # are live and genuinely unenforced - they stay counted.
            if r.get("archived"):
                log.info(
                    "installation_repo_archived_skipped",
                    extra={"repo": r.get("full_name", "")},
                )
                continue
            # FORKS of third-party OSS are excluded for the same denominator
            # reason. We fork upstream projects only to carry a patch branch
            # that goes back upstream - the merge target for that work is the
            # PARENT repo, not ours. There is no first-party PR workflow here
            # for a DoR check to gate, so `enforcement_type:none` on a fork is
            # not a gap, and enforcing a DoR body on an upstream-sync merge
            # would be meaningless.
            #
            # Live proof (2026-07-26): the enforcement-gap monitor was red on
            # four repos. Three - gluetun, flood, vibetunnel - are forks with
            # ZERO PRs each; gluetun was forked that afternoon purely so a
            # private build could use an upstream patch branch, and it paged an
            # hour later. The fourth, a first-party repo, is NOT a fork and stays
            # counted - it is a genuine unenforced first-party repo.
            #
            # Note this differs from the archived case above: grug COULD
            # write a ruleset to a fork. This is a deliberate policy call that
            # forks are out of scope, not a capability limit - so it narrows
            # the denominator by intent, and the non-fork gap above survives
            # it, which is the check that it is not hiding anything.
            if r.get("fork"):
                log.info(
                    "installation_repo_fork_skipped",
                    extra={"repo": r.get("full_name", "")},
                )
                continue
            # EMPTY repos are excluded for the same denominator reason.
            # Enforcement creation is deliberately deferred on a repo with
            # no commits (see ensure_enforcement): a required check on an
            # empty repo can never be satisfied, and creating it would
            # deadlock the first push. An empty repo has no PRs to merge,
            # so there is no enforcement to be missing - same logic as the
            # archived exclusion above. The exclusion is self-correcting:
            # `size` only picks the candidates and `_has_no_commit` decides,
            # so a repo rejoins the denominator with its first commit.
            # `size` absent, or an answer that cannot be read, defaults to
            # included (never wrongly exclude).
            if r.get("size", 1) == 0 and _listed_repo_is_empty(install_token, r):
                log.info(
                    "installation_repo_empty_skipped",
                    extra={"repo": r.get("full_name", "")},
                )
                continue
            out.append({
                "id": r.get("id"),
                "full_name": r.get("full_name", ""),
                "default_branch": r.get("default_branch") or "main",
            })
        if len(repos) < 100:
            break
    else:
        log.warning("installation_repos_pagination_cap", extra={"count": len(out)})
    return out


def _has_no_commit(install_token: str, owner: str, repo: str) -> bool:
    """Whether GitHub finds no commit in the repo; it answers 409 for one that
    has none. Raises on any other failure."""
    resp = _get_with_retry(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits?per_page=1",
        install_token=install_token,
        op="repo_has_no_commit",
    )
    if resp.status_code == 409:
        return True
    resp.raise_for_status()
    return resp.json() == []


def _listed_repo_is_empty(install_token: str, listed: dict) -> bool:
    owner, _, name = str(listed.get("full_name") or "").partition("/")
    try:
        return _has_no_commit(install_token, owner, name)
    except Exception as error:  # noqa: BLE001 - one repo must not stop the listing
        log.warning(
            "installation_repo_empty_check_failed",
            extra={"repo": f"{owner}/{name}", "kind": type(error).__name__},
        )
        return False


def repo_is_empty(install_token: str, owner: str, repo: str) -> bool:
    """True when the repo has no commits at all.

    A `size` above 0 on the repo object says that it has some. Size 0 proves
    nothing: GitHub counts in KB, so a repo of a few small files has it too,
    and such a repo never got its required check. Used by enforcement to
    avoid deadlocking brand-new repos (see ensure_enforcement).
    """
    resp = _get_with_retry(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}",
        install_token=install_token,
        op="repo_is_empty",
    )
    resp.raise_for_status()
    if (resp.json() or {}).get("size", 0) != 0:
        return False
    return _has_no_commit(install_token, owner, repo)


def _match_enforcing_ruleset(
    install_token: str,
    owner: str,
    repo: str,
    check_name: str,
    stored_ruleset_id: int | None,
) -> EnforcementDetection | None:
    """Scan the repo's rulesets for one that enforces `check_name`.

    Returns the classification plus the id of the ruleset that produced it,
    or None when no ruleset enforces the check (the caller then falls back to
    legacy branch protection). Extracted from `detect_enforcement` so that
    function stays under the complexity cap once #686 made it track WHICH
    ruleset matched, not just whether one did.
    """
    external_id: int | None = None
    for rs in list_rulesets(install_token, owner, repo):
        if rs.get("enforcement") != "active" or rs.get("target") != "branch":
            continue
        full = get_ruleset(install_token, owner, repo, rs["id"])
        if not _check_name_in_ruleset(full, check_name):
            continue
        matched_stored = (
            stored_ruleset_id is not None and rs.get("id") == stored_ruleset_id
        )
        named_grug = any(
            rs.get("name", "").startswith(p) for p in GRUG_RULESET_PREFIXES
        )
        if matched_stored or named_grug:
            # The id that ACTUALLY produced the classification, which is not
            # necessarily `stored_ruleset_id` - see EnforcementDetection.
            return EnforcementDetection("grug_managed", rs.get("id"))
        if external_id is None:
            external_id = rs.get("id")
    if external_id is not None:
        return EnforcementDetection("external", external_id)
    return None


def detect_enforcement(
    install_token: str,
    owner: str,
    repo: str,
    branch: str,
    check_name: str,
    stored_ruleset_id: int | None = None,
) -> EnforcementDetection:
    """Determine whether check_name is enforced and by whom.

    Checks the Rulesets API first, then falls back to legacy branch
    protection. Returns ``"grug_managed"`` if a ruleset enforces the
    check AND either matches ``stored_ruleset_id`` (the ID Grug itself
    created, tracked in the install store) or matches the ``Grug -`` /
    ``Grug —`` name-prefix heuristic. ``"external"`` if enforced by a
    non-Grug mechanism, or ``"none"`` if not enforced at all.

    The prefix heuristic is consulted for any check-enforcing ruleset
    the stored ID did not already claim - NOT only when no ID is on
    file. This is deliberate and load-bearing: the branch is reached
    only after ``_check_name_in_ruleset`` confirms the ruleset actually
    enforces ``check_name``, so a Grug-named ruleset that enforces the
    check IS grug-managed even when the stored ID is stale (deleted or
    pointing at a different ruleset). Gating the heuristic on
    ``stored_ruleset_id is None`` would misclassify that live ruleset as
    ``external`` and make ``ensure_enforcement`` try to create a second
    one - a guaranteed 422 "Name must be unique" collision.

    The ID check is load-bearing, not cosmetic: a rename, a manual
    rename of the ruleset itself, or any other drift between the
    ruleset's live name and GRUG_RULESET_PREFIX would otherwise
    misclassify an actually-enforcing Grug ruleset as external/none
    (grug#565 - found via a live repo rename,
    ruleset id 15934208 named "Grug TPM gate" doesn't match the prefix).

    list_rulesets() only returns SUMMARIES (grug#567 - verified live,
    no ``rules`` key at all in the LIST response), so each candidate's
    full detail is fetched individually via get_ruleset() before its
    rules are inspected. Bounded to active, branch-target rulesets
    (the only kind that can enforce a branch status check) to keep the
    extra per-ruleset GETs to the handful that could plausibly match -
    most repos have 1-3 rulesets total. Short-circuits on the first
    grug_match, since that already wins the final classification below.
    """
    try:
        ruleset_hit = _match_enforcing_ruleset(
            install_token, owner, repo, check_name, stored_ruleset_id,
        )
    except httpx.HTTPStatusError as e:
        if not _is_permission_denied(e.response):
            raise
        log.warning(
            "enforcement_permission_denied",
            extra={"owner": owner, "repo": repo, "op": "rulesets"},
        )
        return EnforcementDetection("permission_denied", None)
    if ruleset_hit is not None:
        return ruleset_hit

    try:
        legacy_resp = _get_with_retry(
            f"{_GH_API}/repos/{owner}/{repo}/branches/{quote(branch, safe='')}/protection/required_status_checks",
            install_token=install_token,
            op="legacy_branch_protection",
        )
        legacy_resp.raise_for_status()
        if _check_name_in_legacy(legacy_resp.json(), check_name):
            # Legacy branch protection is not a ruleset, so there is no id to
            # heal against.
            return EnforcementDetection("external", None)
    except httpx.HTTPStatusError as e:
        if e.response.status_code not in (404, 403):
            raise
        if _is_permission_denied(e.response):
            log.warning(
                "enforcement_permission_denied",
                extra={"owner": owner, "repo": repo, "op": "legacy_branch_protection"},
            )
            return EnforcementDetection("permission_denied", None)
        log.debug(
            "legacy_branch_protection_unavailable",
            extra={"owner": owner, "repo": repo, "branch": branch,
                   "status": e.response.status_code},
        )
    except httpx.RequestError as e:
        log.warning(
            "legacy_branch_protection_transport_failed",
            extra={
                "owner": owner,
                "repo": repo,
                "branch": branch,
                "kind": type(e).__name__,
            },
        )

    return EnforcementDetection("none", None)
