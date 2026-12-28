"""GitHub App auth — JWT signing + install token exchange (cached).

Per PRD #21 Q17: warm-container module-scope cache. Cold start re-signs.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from enum import Enum

import httpx
import jwt

import http_pool
from ports.token_cache import InMemoryTokenCache

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.github_app_auth")

_cache = InMemoryTokenCache()
_GH_API = "https://api.github.com"
_JWT_TTL_SECONDS = 9 * 60  # GitHub allows up to 10min; refresh at 9min

# grug#946: bounded retry for a transient GitHub outage. 5 attempts at
# base=1s/factor=2 is 1+2+4+8=15s of backoff before the 5th and final
# try - long enough to ride out a short blip, short enough that a
# sustained outage (2026-08-17: tens of minutes of GraphQL 503s) still
# fails in well under a minute and falls back to the existing durable
# redrive/DLQ machinery instead of blocking a worker.
_RETRY_MAX_ATTEMPTS = 5
_RETRY_BASE_SECONDS = 1.0
_RETRY_BACKOFF_FACTOR = 2.0
# GitHub's own secondary-rate-limit guidance: honor Retry-After literally
# rather than out-guessing it with exponential backoff, but still capped -
# an uncapped Retry-After would let GitHub's response dictate how long a
# worker blocks.
_RETRY_MAX_SLEEP_SECONDS = 30.0
_RETRYABLE_STATUS = frozenset({500, 502, 503, 504})
_RATE_LIMIT_STATUS = frozenset({403, 429})

# Keep this permission inventory aligned with docs/app-permissions.md. The
# docs test reads the marked table rows below so the operator instructions
# and runtime diagnostic cannot drift apart.
REQUIRED_APP_PERMISSIONS = {
    "contents": ("write", "Read code and resolve fixed review threads"),
    "pull_requests": ("write", "Read PRs, publish reviews, and manage review threads"),
    "issues": ("write", "Read and update issues and issue comments"),
    "checks": ("write", "Publish Elder and other persona check runs"),
    "metadata": ("read", "Required repository metadata access"),
}
_permission_lock = threading.Lock()
_checked_install_permissions: set[int] = set()
_missing_install_permissions: dict[int, tuple[str, ...]] = {}


def missing_install_permissions(installation_id: int) -> tuple[str, ...]:
    """Missing permission names for an installation checked in this process."""
    with _permission_lock:
        return _missing_install_permissions.get(installation_id, ())


def installation_permission_summary_note(installation_id: int) -> str:
    """Elder summary note for a missing permission that changes thread cleanup."""
    if "contents" not in missing_install_permissions(installation_id):
        return ""
    level = REQUIRED_APP_PERMISSIONS["contents"][0]
    return (
        f"\n\nResolving fixed threads needs Contents: {level}; "
        "threads are collapsed instead"
    )


def _record_install_permissions(
    installation_id: int, payload: dict, *, force: bool = False,
) -> None:
    """Record which required permissions the installation lacks. Checked
    once per process per installation; `force` (a token refresh after a
    401/403) re-reads the grant, so a permission the operator added after
    boot stops being reported as missing without a restart."""
    with _permission_lock:
        if installation_id in _checked_install_permissions and not force:
            return
        granted = payload.get("permissions") or {}
        missing = tuple(
            name for name, (level, _) in REQUIRED_APP_PERMISSIONS.items()
            if _permission_rank(granted.get(name)) < _permission_rank(level)
        )
        previous = _missing_install_permissions.get(installation_id)
        _checked_install_permissions.add(installation_id)
        _missing_install_permissions[installation_id] = missing
    # Reported once per distinct gap, not on every refresh of an unchanged
    # grant.
    if missing and missing != previous:
        log.warning(
            "app_permissions_missing",
            extra={
                "installation_id": installation_id,
                "missing": [
                    {"permission": name, "required_level": REQUIRED_APP_PERMISSIONS[name][0],
                     "feature": REQUIRED_APP_PERMISSIONS[name][1]}
                    for name in missing
                ],
            },
        )


def _permission_rank(level: object) -> int:
    return {"none": 0, "read": 1, "write": 2, "admin": 3}.get(str(level), 0)


def _app_id() -> str:
    from secrets_loader import _get_ssm_secure_string  # type: ignore
    # Strip: unlike several other SSM reads in secrets_loader.py, this raw
    # fetch has no normalization - a stray trailing newline in the SSM
    # parameter would make every performed_via_github_app.id string
    # comparison in _find_marker_comment (#554/#560/#561) fail forever,
    # silently duplicating marker comments instead of matching our own
    # (LORE review, PR #694).
    return _get_ssm_secure_string(os.environ["GITHUB_APP_ID_SSM"]).strip()


def get_app_id() -> str:
    """Public accessor for our OWN app's numeric GitHub App ID - needed
    beyond JWT signing to verify a webhook comment's `performed_via_
    github_app.id` is genuinely OURS, not merely "some GitHub App"
    (#554 peer review round 3, codex: a decoy comment from a DIFFERENT
    installed app would otherwise pass a bare non-null check)."""
    return _app_id()


def _app_private_key() -> str:
    from secrets_loader import _get_ssm_secure_string  # type: ignore
    return _get_ssm_secure_string(os.environ["GITHUB_APP_PRIVATE_KEY_SSM"])


def get_app_jwt() -> str:
    """Return a fresh App JWT (cached up to ~9min)."""
    cached = _cache.get("app_jwt")
    if cached:
        return cached.value
    now = datetime.now(timezone.utc)
    payload = {
        "iat": int((now - timedelta(seconds=60)).timestamp()),  # 60s clock skew
        "exp": int((now + timedelta(seconds=_JWT_TTL_SECONDS)).timestamp()),
        "iss": _app_id(),
    }
    token = jwt.encode(payload, _app_private_key(), algorithm="RS256")
    _cache.put("app_jwt", token, _JWT_TTL_SECONDS - 30)
    return token


class TokenPurpose(str, Enum):
    """What a minted installation token is for (grug#1577).

    The App's grant includes `administration: write` (rulesets) and
    `contents: write` (pushes, thread resolution). A token minted with the
    full grant lets any call path do both, so each purpose caps the
    dangerous permissions and leaves the rest at the installation's level.
    """

    REVIEW = "review"
    RULESET = "ruleset"
    COMMIT = "commit"


# Ceiling per purpose. Writes are an allowlist: a permission named here is
# capped at its level, and any other granted permission is capped at "read",
# so a later grant (secrets, actions, environments) never reaches a token as
# a write. Reads pass through, so a read the review path depends on is never
# silently lost. "none" drops the permission.
_DEFAULT_CEILING = "read"
_SHARED_WRITES = {
    "checks": "write", "issues": "write", "pull_requests": "write",
    "statuses": "write",
}
_SHARED_DROPS = {"secrets": "none", "workflows": "none"}
_PURPOSE_CEILINGS: dict[TokenPurpose, dict[str, str]] = {
    TokenPurpose.REVIEW: {
        **_SHARED_WRITES, **_SHARED_DROPS,
        "administration": "none", "contents": "read",
    },
    TokenPurpose.RULESET: {
        **_SHARED_WRITES, **_SHARED_DROPS,
        "administration": "write", "contents": "read",
    },
    TokenPurpose.COMMIT: {
        **_SHARED_WRITES, **_SHARED_DROPS,
        "administration": "none", "contents": "write",
    },
}
_GRANT_TTL_SECONDS = 55 * 60


def purpose_permissions(purpose: TokenPurpose, granted: dict) -> dict[str, str]:
    """The permissions to request for `purpose`: each granted permission at
    the lower of its granted level and the purpose's ceiling. Requesting
    only what the installation holds means an install without
    `administration` gets a ruleset token without it, not a 422."""
    ceiling = _PURPOSE_CEILINGS[TokenPurpose(purpose)]
    wanted: dict[str, str] = {}
    for name, level in (granted or {}).items():
        cap = ceiling.get(name, _DEFAULT_CEILING)
        if _permission_rank(cap) < _permission_rank(level):
            level = cap
        if _permission_rank(level) > 0:
            wanted[name] = str(level)
    return wanted


def _installation_grant(installation_id: int, *, force_refresh: bool = False) -> dict:
    """The installation's granted permissions, read with the App JWT and
    cached with the token TTL. A refresh after a 401/403 re-reads it so a
    permission change takes effect without a restart."""
    key = f"install_grant:{installation_id}"
    if force_refresh:
        _cache.invalidate(key)
    else:
        cached = _cache.get(key)
        if cached:
            return json.loads(cached.value)
    resp = http_pool.github_get(
        f"{_GH_API}/app/installations/{installation_id}",
        headers={
            "Authorization": f"Bearer {get_app_jwt()}",
            "Accept": "application/vnd.github+json",
        },
        timeout=10,
    )
    resp.raise_for_status()
    try:
        payload = resp.json()
        granted = payload["permissions"]
        if not isinstance(granted, dict) or not granted:
            raise TypeError("permissions is empty or not an object")
    except (ValueError, KeyError, TypeError) as e:
        log.warning(
            "install_grant_malformed_response",
            extra={"installation_id": installation_id, "error": type(e).__name__},
        )
        raise RuntimeError(
            "GitHub returned no usable permission grant "
            f"(installation {installation_id}): {type(e).__name__}"
        ) from e
    _record_install_permissions(installation_id, payload, force=force_refresh)
    _cache.put(key, json.dumps(granted), ttl_seconds=_GRANT_TTL_SECONDS)
    return granted


def get_install_token(
    installation_id: int,
    *,
    force_refresh: bool = False,
    purpose: TokenPurpose = TokenPurpose.REVIEW,
) -> str:
    """Return a fresh installation access token for `purpose` (cached up to
    ~55min per installation and purpose).

    GitHub installation tokens last 1hr; cache for 55min to leave skew.
    Pass `force_refresh=True` after observing a 401 from GitHub to skip
    the cache (Codex post-review #50). Use `with_install_token_retry`
    instead of calling this directly when wrapping API calls.

    The token is down-scoped to `purpose_permissions(purpose, grant)`
    (grug#1577): a review token cannot write rulesets or push.
    """
    purpose = TokenPurpose(purpose)
    key = f"install_token:{installation_id}:{purpose.value}"
    if force_refresh:
        _cache.invalidate(key)
    else:
        cached = _cache.get(key)
        if cached:
            return cached.value

    granted = _installation_grant(installation_id, force_refresh=force_refresh)
    permissions = purpose_permissions(purpose, granted)
    if not permissions:
        # An empty `permissions` body would not narrow anything; never send it.
        raise RuntimeError(
            f"installation {installation_id} grants nothing usable for {purpose.value}"
        )
    resp = http_pool.github_post(
        f"{_GH_API}/app/installations/{installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {get_app_jwt()}",
            "Accept": "application/vnd.github+json",
        },
        json={"permissions": permissions},
        timeout=10,
    )
    resp.raise_for_status()
    # raise_for_status() validates only the HTTP status, not the body schema.
    # A 200 can still carry a truncated body, a gateway interstitial that
    # parses as JSON-without-`token`, or an unexpected schema. Guard the parse
    # + key access so this hot path fails with an actionable typed error and a
    # structured log line instead of a bare KeyError/ValueError opaque 500
    # (which, on the webhook side, makes GitHub retry the delivery). Mirrors
    # the defensive parsing in llm_client._parse_envelope. The response body is
    # NOT logged (it may contain a token-shaped value).
    try:
        payload = resp.json()
        token = payload["token"]
    except (ValueError, KeyError, TypeError) as e:
        log.warning(
            "install_token_exchange_malformed_response",
            extra={"installation_id": installation_id, "error": type(e).__name__},
        )
        raise RuntimeError(
            "GitHub returned a 200 without a usable installation token "
            f"(installation {installation_id}): {type(e).__name__}"
        ) from e
    response_permissions = payload.get("permissions")
    if not isinstance(response_permissions, dict) or not all(
        isinstance(name, str) and isinstance(level, str)
        for name, level in response_permissions.items()
    ):
        response_permissions = None
    log.info(
        "install_token_minted",
        extra={
            "installation_id": installation_id,
            "purpose": purpose.value,
            "permissions": response_permissions,
        },
    )
    # GitHub returns expires_at ISO; default 1hr from creation.
    _cache.put(key, token, ttl_seconds=55 * 60)
    return token


def get_scoped_install_token(
    installation_id: int,
    *,
    repositories: list[str],
    permissions: dict[str, str],
) -> str:
    """Mint a fresh installation token DOWN-SCOPED to specific repositories +
    permissions (#469). GitHub's token-create API narrows a token when the body
    carries `repositories` / `permissions` subsets - the resulting token can do
    strictly LESS than the installation's full grant. Used to hand the Smasher
    Trial sandbox a `contents:read`-only, single-repo token (ADR-0013).

    NOT cached: a scoped token is minted per Trial for a one-shot clone and must
    never be reused as if it were the full-scope cached token. The response body
    is never logged (it carries a token-shaped value)."""
    resp = http_pool.github_post(
        f"{_GH_API}/app/installations/{installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {get_app_jwt()}",
            "Accept": "application/vnd.github+json",
        },
        json={"repositories": repositories, "permissions": permissions},
        timeout=10,
    )
    resp.raise_for_status()
    try:
        return resp.json()["token"]
    except (ValueError, KeyError, TypeError) as e:
        log.warning(
            "scoped_install_token_malformed_response",
            extra={"installation_id": installation_id, "error": type(e).__name__},
        )
        raise RuntimeError(
            "GitHub returned a 200 without a usable scoped installation token "
            f"(installation {installation_id}): {type(e).__name__}"
        ) from e


def _is_secondary_rate_limit(response: httpx.Response) -> bool:
    """GitHub's secondary rate limit is a 403/429 that is NOT the primary
    per-hour limit. The primary limit carries `X-RateLimit-Remaining: 0`;
    the secondary one is everything else in that status range - a
    `Retry-After` header, or a body naming it, per GitHub's own docs.
    Treated as retryable either way: both mean "slow down", not "denied"."""
    if response.headers.get("Retry-After"):
        return True
    try:
        text = response.text.lower()
    except Exception:
        return False
    return "secondary rate limit" in text or "abuse detection" in text


def _is_retryable_github_error(response: httpx.Response) -> bool:
    status = response.status_code
    if status in _RETRYABLE_STATUS:
        return True
    if status in _RATE_LIMIT_STATUS:
        return _is_secondary_rate_limit(response)
    return False


def is_github_permission_denied(response: httpx.Response) -> bool:
    """Identify a GitHub 403 without primary or secondary rate-limit signals."""
    return (
        response.status_code == 403
        and response.headers.get("X-RateLimit-Remaining") != "0"
        and not _is_secondary_rate_limit(response)
    )


def _retry_sleep_seconds(attempt: int, response: httpx.Response) -> float:
    """Exponential backoff + jitter, but a server-supplied `Retry-After`
    wins when it asks for longer - GitHub's guidance for its own
    secondary rate limit is to honor that value, not out-guess it.
    Jitter avoids every retrying worker waking on the same tick."""
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            server_wait = float(retry_after)
        except ValueError:
            server_wait = 0.0
    else:
        server_wait = 0.0
    backoff = _RETRY_BASE_SECONDS * (_RETRY_BACKOFF_FACTOR ** (attempt - 1))
    jitter = random.uniform(0, backoff * 0.5)  # noqa: S311 - retry timing jitter, not a security use
    return min(max(backoff + jitter, server_wait), _RETRY_MAX_SLEEP_SECONDS)


_APP_INSTALLATIONS_MAX_PAGES = 10  # 1000 installations - generous cap, log + truncate never spin


def list_app_installations() -> list[dict]:
    """Enumerate every installation of THIS GitHub App (`GET /app/installations`,
    paginated, App-JWT authed - not `with_install_token_retry`: an install
    missing from our own store has no cached install token to retry with,
    which is exactly the gap this exists to find, grug#842).

    Returns GitHub's raw installation objects (`id`, `account`, ...) - no
    field here identifies WHO installed it (that only ever arrives on the
    `installation.created` webhook's `sender`), so a caller repairing a
    missing store row from this list has no real `installed_by_user_id` to
    give `record_installation`. Page cap mirrors `list_installation_repos`:
    log + truncate, never spin.
    """
    out: list[dict] = []
    for page in range(1, _APP_INSTALLATIONS_MAX_PAGES + 1):
        resp = http_pool.github_get(
            f"{_GH_API}/app/installations",
            params={"per_page": 100, "page": page},
            headers={
                "Authorization": f"Bearer {get_app_jwt()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=10,
        )
        resp.raise_for_status()
        page_items = resp.json() or []
        if not page_items:
            break
        out.extend(page_items)
    return out


def _emit_github_api_result(ok: bool) -> None:
    """grug#948: a DENSE error gauge (1.0 = this call ended in error after
    exhausting retries, 0.0 = it succeeded), emitted on EVERY call through
    `with_install_token_retry` - never only on the bad case.
    `grug.check_publish.transient_retries_exhausted` (publish_check.py)
    only ever fires on failure, which is fine for a one-off "the budget
    ran out" ping but cannot answer "what fraction of calls are failing" -
    that needs the successes in the same series too, or a quiet healthy
    stretch and a quiet fully-broken stretch look identical to a monitor.
    Same reasoning as `emit_enforcement_metric` (ADR-0022): threshold the
    VALUE, never gate emission on the outcome. Best-effort; telemetry must
    never affect the retry path itself."""
    try:
        from observability import emit_gauge  # type: ignore
        emit_gauge("grug.github_api.error", 0.0 if ok else 1.0)
    except Exception as e:  # noqa: BLE001 - telemetry never breaks a GitHub call
        log.debug("github_api_error_gauge_emit_failed", extra={"kind": type(e).__name__})


def _log_if_primary_rate_limit(installation_id: int, response: httpx.Response) -> None:
    """Name the installation's hourly budget running out.

    On 2026-10-05 the budget was exhausted twice and the only trace was an
    anonymous 403 per call: every read and write fails, no Retry-After, and a
    fresh token does not help, until the window resets. This is the log line
    that says so, with when it ends. Best-effort; never raises."""
    try:
        if response.status_code not in (403, 429):
            return
        if response.headers.get("X-RateLimit-Remaining") != "0":
            return
        reset = response.headers.get("X-RateLimit-Reset", "")
        log.error(
            "github_primary_rate_limit_exhausted",
            extra={
                "installation_id": installation_id,
                "resource": response.headers.get("X-RateLimit-Resource", ""),
                "reset_epoch": int(reset) if reset.isdigit() else None,
            },
        )
    except Exception as e:  # noqa: BLE001 - diagnostics never mask the original error
        log.debug("rate_limit_log_failed", extra={"kind": type(e).__name__})


def primary_rate_limit_reset_epoch(response: httpx.Response) -> int:
    """The epoch second at which the installation's hourly GitHub budget
    resets, or 0 when this response is not a primary rate-limit refusal.

    The primary limit is the per-installation hourly quota: a 403/429 that
    carries `X-RateLimit-Remaining: 0` plus an `X-RateLimit-Reset` stamp.
    A plain permission 403 carries neither, so it is NOT a budget problem
    and must never be answered by waiting for the window to reset
    (grug#1270): the command it refused has to be KEPT and re-run at the
    reset, not dropped and not retried into the same wall."""
    if response.status_code not in (403, 429):
        return 0
    if response.headers.get("X-RateLimit-Remaining") != "0":
        return 0
    reset = response.headers.get("X-RateLimit-Reset", "")
    return int(reset) if reset.isdigit() else 0


def core_rate_limit(token: str) -> tuple[int, int, int] | None:
    """(remaining, limit, reset_epoch) of the installation's core REST
    budget, or None when it cannot be read.

    `GET /rate_limit` does NOT count against the limit, so asking is free -
    which is what makes it usable as a PACING gate: a burst of re-runs can
    be held back while there is budget left, instead of discovering the wall
    by getting 403'd (grug#1270)."""
    try:
        resp = http_pool.github_get(
            f"{_GH_API}/rate_limit",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        resp.raise_for_status()
        core = (resp.json() or {})["resources"]["core"]
        return (
            int(core["remaining"]),
            int(core["limit"]),
            int(core.get("reset") or 0),
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


# grug#2232: the consumer binds this to a durable review's deadline event.
# The retry backoff below can wait up to 4 x 30s, and an uncancellable wait
# there uses up most of the watchdog's grace after a review's deadline, past
# which the whole pod restarts. While an event is bound, the backoff waits on it,
# and a fired event ends the retries at once.
retry_abort: ContextVar[threading.Event | None] = ContextVar(
    "github_retry_abort", default=None,
)


def _retry_wait(seconds: float) -> bool:
    """Back off for `seconds`. False when the bound abort event fired."""
    abort = retry_abort.get()
    if abort is None:
        time.sleep(seconds)
        return True
    return not abort.wait(seconds)


def with_install_token_retry(
    installation_id: int, fn, *, purpose: TokenPurpose = TokenPurpose.REVIEW,
):
    """Run `fn(token)`, retrying transient failures.

    `purpose` picks the down-scoped token (grug#1577). The default review
    token cannot write rulesets or push; ruleset writers pass
    `TokenPurpose.RULESET` and branch writers `TokenPurpose.COMMIT`.

    On httpx 401, or a 403 that is not a rate limit, invalidate the cached
    token and retry once - GitHub
    revokes tokens out-of-band on App reinstall, perm change, or secret
    rotation, and the long-lived process would otherwise reuse the bad
    cached token until the 55-min TTL elapsed (Codex post-review #50).

    On a 5xx or secondary rate limit (grug#946 - the 2026-08-17 GraphQL
    degradation aborted an in-flight review outright instead of riding
    out a transient blip), retry with bounded exponential backoff and
    jitter, honoring a server `Retry-After` when it asks for longer.
    Any other 4xx (permission denied, not found, unprocessable) is
    PERMANENT - the identical request would fail identically forever, so
    retrying it only wastes the same budget grug#770 exists to protect.
    """
    token = get_install_token(installation_id, purpose=purpose)
    refreshed_401 = False
    for attempt in range(1, _RETRY_MAX_ATTEMPTS + 1):
        try:
            result = fn(token)
        except httpx.RequestError:
            # A transport failure (DNS, connect, timeout) never reaches
            # raise_for_status(), so it would otherwise escape this
            # function without ever recording grug.github_api.error -
            # exactly the "grug.lol answered 200 while its GitHub calls
            # were failing" shape #948 exists to make visible. Not
            # retried here (unchanged from before this metric existed);
            # only observed, then re-raised untouched.
            _emit_github_api_result(False)
            raise
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            # A stale cached token answers 401, and also 403 "Resource not
            # accessible by integration" after an App permission change:
            # live 2026-10-05, every check-run POST from the webhook pods
            # 403'd for 35 minutes while a fresh token for the same
            # installation posted fine. One retry on a freshly minted token
            # covers both; a genuine denial fails again and raises.
            if (
                status in (401, 403)
                and not refreshed_401
                and not _is_retryable_github_error(e.response)
                # The primary hourly limit is per installation: a fresh
                # token for it cannot help.
                and e.response.headers.get("X-RateLimit-Remaining") != "0"
            ):
                refreshed_401 = True
                token = get_install_token(
                    installation_id, force_refresh=True, purpose=purpose,
                )
                continue
            if attempt < _RETRY_MAX_ATTEMPTS and _is_retryable_github_error(e.response):
                sleep_seconds = _retry_sleep_seconds(attempt, e.response)
                log.warning(
                    "github_api_retry",
                    extra={
                        "installation_id": installation_id,
                        "status": status,
                        "attempt": attempt,
                        "sleep_seconds": round(sleep_seconds, 2),
                    },
                )
                if _retry_wait(sleep_seconds):
                    continue
                log.warning(
                    "github_api_retry_abandoned",
                    extra={
                        "installation_id": installation_id,
                        "status": status,
                        "attempt": attempt,
                    },
                )
            _log_if_primary_rate_limit(installation_id, e.response)
            _emit_github_api_result(False)
            raise
        else:
            _emit_github_api_result(True)
            return result
