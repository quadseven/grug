"""SSM SecureString loader with module-scope cache.

Lambda warm container reuses the same SSM-fetched secret across
invocations. Cold start pays the SSM round-trip; warm invocations are
in-memory.

Per PRD #21: no plaintext-secret caching across cold starts (i.e. no
DDB-backed cache for plaintext). Module-scope is the in-process cache;
when the container recycles, we fetch fresh from SSM.
"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from typing import Literal, cast, get_args

import boto3

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.secrets")
_ssm = boto3.client("ssm")
_PREVIEW_FALLBACK_SECRET: str | None = None

# The recognized Elder prompt-experiment arms (#191). A value outside this set
# (operator typo / stray whitespace) is treated as "off" — same safe default as
# a missing param — but is LOGGED (unlike the silent "off" default) so a
# fat-fingered toggle is distinguishable from an intentional disable.
# `Mode` is the single source: the runtime allow-list is derived from it, so
# adding an arm updates both the type and the validation at once.
Mode = Literal["off", "split", "all_v2"]
_EXPERIMENT_MODES = frozenset(get_args(Mode))


@lru_cache(maxsize=8)
def _get_ssm_secure_string(name: str) -> str:
    """Fetch a SecureString SSM parameter, cached per warm container."""
    if not name:
        raise RuntimeError("SSM parameter name is empty — env not configured")
    resp = _ssm.get_parameter(Name=name, WithDecryption=True)
    return resp["Parameter"]["Value"]


def get_webhook_secret() -> str:
    # Preview (#500): no SSM access; read the throwaway secret injected
    # into the preview pod's env. Namespace-gated preview_mode() cannot
    # engage in prod, so prod always takes the SSM path.
    from preview_mode import preview_mode
    if preview_mode():
        # The preview workflow always injects a fresh random secret; if it
        # is somehow absent, fall back to a per-PROCESS random value (LORE
        # review on #531) - an unconfigured preview then REJECTS every HMAC
        # rather than accepting a predictable "preview-not-configured".
        env_secret = os.environ.get("GRUG_PREVIEW_WEBHOOK_SECRET")
        if env_secret:
            return env_secret
        global _PREVIEW_FALLBACK_SECRET
        if _PREVIEW_FALLBACK_SECRET is None:
            import secrets as _secrets
            _PREVIEW_FALLBACK_SECRET = _secrets.token_hex(32)
        return _PREVIEW_FALLBACK_SECRET
    name = os.getenv("GITHUB_APP_WEBHOOK_SECRET_SSM", "")
    return _get_ssm_secure_string(name)


def get_app_id() -> str:
    name = os.getenv("GITHUB_APP_ID_SSM", "")
    return _get_ssm_secure_string(name)


def get_openrouter_api_key() -> str:
    name = os.getenv("GRUG_OPENROUTER_API_KEY_SSM", "")
    return _get_ssm_secure_string(name)


def get_poolside_api_key() -> str:
    name = os.getenv("GRUG_POOLSIDE_API_KEY_SSM", "")
    return _get_ssm_secure_string(name)


def get_subscription_lane_token() -> str:
    """Bearer for the subscription lane, or "" when no SSM path is set."""
    name = os.getenv("GRUG_SUBSCRIPTION_TOKEN_SSM", "")
    return _get_ssm_secure_string(name) if name else ""


def get_opencode_go_api_key() -> str:
    """grug#910. SSM param `/infra/llm/opencode_go_api_key` per this repo's
    `/infra/llm/<provider>_api_key` convention."""
    name = os.getenv("GRUG_OPENCODE_GO_API_KEY_SSM", "")
    return _get_ssm_secure_string(name)


@lru_cache(maxsize=1)
def get_prompt_experiment_mode() -> Mode:
    """The Elder prompt-A/B experiment mode (#191), from the
    `/grug/elder-prompt-experiment` SSM param (plain String). One of
    `off` (all installs → v1), `split` (orthogonal-to-backend per-install
    v1/v2), or `all_v2`. Cached per warm container.

    FALLBACK-SAFE: returns `off` (the safe default — everyone on the
    shipped v1 prompt) on a missing/unreadable param or any SSM error.
    The experiment must never break a review (the #253 lesson: a missing
    SSM param should degrade, not raise). `no redeploy` switching takes
    effect on the next cold start / container recycle (the cache is
    warm-container-scoped)."""
    name = os.getenv("GRUG_PROMPT_EXPERIMENT_SSM", "")
    if not name:
        return "off"
    try:
        resp = _ssm.get_parameter(Name=name)
        # Strip so a console-pasted value with a trailing newline ("split\n")
        # still matches — otherwise it would silently degrade to v1.
        value = resp["Parameter"]["Value"].strip()
    except Exception as e:  # noqa: BLE001 — best-effort config; never break review
        log.warning(
            "prompt_experiment_mode_fetch_failed",
            extra={"param": name, "kind": type(e).__name__},
        )
        return "off"
    if value not in _EXPERIMENT_MODES:
        # Fetched fine, but the value is not a known arm — an operator typo.
        # Degrade to "off" (control) but LOG it: otherwise the operator sees
        # 100% v1 in DD and can't tell a typo'd "split" from an intentional
        # disable (the silent-failure trap silent-failure-hunter flagged).
        log.warning(
            "prompt_experiment_mode_unrecognized",
            extra={"param": name, "mode": value},
        )
        return "off"
    # Narrowed: `value` passed the `_EXPERIMENT_MODES` (== get_args(Mode)) gate.
    return cast("Mode", value)


_ACCEPTOR_RE = re.compile(r"([A-Za-z0-9-]+):([A-Za-z0-9-]+)")


@lru_cache(maxsize=1)
def get_removal_acceptors() -> frozenset[tuple[str, str]]:
    """The trusted operators who may accept a guarded removal (#1405) beside
    an admin: (owner, login) pairs, lower case, from the plain String SSM
    param that GRUG_REMOVAL_ACCEPTORS_SSM names, written `owner:login`
    separated by commas or whitespace. A personal account's repos cannot
    give a collaborator admin, so the owner lists them here, outside any
    repo a pull request could edit.

    FAILS CLOSED: an unset env, a missing or unreadable param, or a
    malformed entry adds nobody, so only admins accept. Cached per warm
    container, like the prompt experiment."""
    name = os.getenv("GRUG_REMOVAL_ACCEPTORS_SSM", "")
    if not name:
        return frozenset()
    try:
        value = _ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001 - best-effort config; fail closed
        log.warning("removal_acceptors_fetch_failed", extra={"param": name, "kind": type(e).__name__})
        return frozenset()
    pairs = set()
    for word in re.split(r"[\s,]+", value.strip()):
        found = _ACCEPTOR_RE.fullmatch(word)
        if found:
            pairs.add((found.group(1).lower(), found.group(2).lower()))
        elif word:
            log.warning("removal_acceptor_malformed", extra={"param": name, "entry": word[:64]})
    return frozenset(pairs)


def get_dd_api_key() -> str:
    """DD API key for Omen's read queries (#470). Empty env = feature off."""
    name = os.getenv("GRUG_DD_API_KEY_SSM", "")
    return _get_ssm_secure_string(name) if name else ""


def get_dd_app_key() -> str:
    """DD APPLICATION key for Omen (#470) - scope it logs_read_data only."""
    name = os.getenv("GRUG_DD_APP_KEY_SSM", "")
    return _get_ssm_secure_string(name) if name else ""


def get_omen_service_map() -> dict[str, str]:
    """Operator-managed repo->DD-service mapping for Omen (#470):
    a JSON object {"owner/repo": "service"} in a plain String param.
    Explicit allow - {} (feature off) on ANY error or malformation,
    logged so a fat-fingered map is distinguishable from an absent one."""
    name = os.getenv("GRUG_OMEN_SERVICE_MAP_SSM", "")
    if not name:
        return {}
    try:
        raw = _ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001 — absent param = feature off
        log.info("omen_service_map_unavailable", extra={"kind": type(e).__name__})
        return {}
    from personas.code_reviewer.omen import _service_map_from_json

    parsed = _service_map_from_json(raw)
    if raw.strip() and not parsed:
        log.warning("omen_service_map_malformed", extra={"param": name})
    return parsed


def get_warder_slo_map() -> dict[str, int]:
    """Operator-managed repo->DD-monitor-id mapping for Warder's deploy
    gate (#533): a JSON object {"owner/repo": monitor_id} in a plain
    String param. Same explicit-allow shape as `get_omen_service_map` -
    {} (feature off) on ANY error or malformation, logged so a
    fat-fingered map is distinguishable from an absent one. Reuses the
    Omen DD-key gate (`get_dd_api_key`/`get_dd_app_key`) - no new secret
    surface, only this new mapping param."""
    name = os.getenv("GRUG_WARDER_SLO_MAP_SSM", "")
    if not name:
        return {}
    try:
        raw = _ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001 — absent param = feature off
        log.info("warder_slo_map_unavailable", extra={"kind": type(e).__name__})
        return {}
    from personas.warder.slo_gate import _slo_map_from_json

    parsed = _slo_map_from_json(raw)
    if raw.strip() and not parsed:
        log.warning("warder_slo_map_malformed", extra={"param": name})
    return parsed


def get_smasher_enabled() -> bool:
    """Global master kill switch for the Smasher Trial (#469), from the
    `/grug/smasher-enabled` SSM param (plain String, e.g. "true").

    FALLBACK-SAFE: returns `False` on a missing/unreadable param, an SSM error,
    or any unrecognized value. Smasher runs PR-author code in a sandbox Job, so
    it stays globally OFF until the operator explicitly flips this master flag
    AND opts a repo in (`smasher_enabled`) - two-key defense in depth
    (ADR-0013). Read on the async Trial path only, so intentionally NOT cached -
    toggling takes effect without a container recycle."""
    name = os.getenv("GRUG_SMASHER_ENABLED_SSM", "")
    if not name:
        return False
    try:
        value = _ssm.get_parameter(Name=name)["Parameter"]["Value"].strip().lower()
    except Exception as e:  # noqa: BLE001 — best-effort config; never break a review
        log.warning(
            "smasher_enabled_fetch_failed",
            extra={"param": name, "kind": type(e).__name__},
        )
        return False
    return value in ("true", "1", "yes", "on")


def get_smasher_network_policy_enforced() -> bool:
    """Whether the operator has AFFIRMED that a policy-enforcing CNI is present,
    from `/grug/smasher-network-policy-enforced` (#469, codex peer-review PR
    #494). FALLBACK-SAFE -> False.

    Smasher's test-pod egress isolation is a NetworkPolicy, which only bites on a
    policy CNI (Calico/Cilium); on flannel it is inert. So enabling Smasher must
    NOT rest on documentation alone (a single config mistake would run author
    pytest with unrestricted egress). This is a DEDICATED fail-closed gate,
    separate from the feature-enable flag: `dispatch_smasher_review` refuses to
    launch author code unless this is explicitly true. The operator sets it once
    they have installed a policy CNI - a deliberate action tied specifically to
    the egress precondition, not folded into the enable switch."""
    name = os.getenv("GRUG_SMASHER_NETPOL_ENFORCED_SSM", "")
    if not name:
        return False
    try:
        value = _ssm.get_parameter(Name=name)["Parameter"]["Value"].strip().lower()
    except Exception as e:  # noqa: BLE001 — best-effort config; never break a review
        log.warning(
            "smasher_netpol_enforced_fetch_failed",
            extra={"param": name, "kind": type(e).__name__},
        )
        return False
    return value in ("true", "1", "yes", "on")


def get_fallback_postgres_enabled() -> bool:
    """Whether the fallback lane writes job rows to Postgres (grug#2260),
    from the `/grug/elder-fallback-postgres-enabled` SSM param (plain
    String, e.g. "true").

    FALLBACK-SAFE: returns `False` on a missing / unreadable param, an SSM
    error, or any unrecognized value. When off, the lane enqueues to SQS
    only (the shipped path). When on, the lane dual-runs: enqueues to both
    Postgres and SQS until the operator flips the cutover flag and removes
    the SQS path. Read only on the rare `all_failed` path, intentionally
    NOT cached — toggling takes effect without a container recycle."""
    name = os.getenv("GRUG_FALLBACK_POSTGRES_ENABLED_SSM", "")
    if not name:
        return False
    try:
        value = _ssm.get_parameter(Name=name)["Parameter"]["Value"].strip().lower()
    except Exception as e:  # noqa: BLE001 — best-effort config; never break a review
        log.warning(
            "fallback_postgres_enabled_fetch_failed",
            extra={"param": name, "kind": type(e).__name__},
        )
        return False
    return value in ("true", "1", "yes", "on")


def get_fallback_enabled() -> bool:
    """Whether the Elder cave-fallback (ADR-0005) is enabled, from the
    `/grug/elder-fallback-enabled` SSM param (plain String, e.g. "true").

    FALLBACK-SAFE in the strongest sense: returns `False` on a missing /
    unreadable param, an SSM error, or any unrecognized value. The fallback
    must never turn ITSELF on by accident (enqueuing to a queue whose connector
    isn't live yet would just pile messages up), and a config blip must never
    break a review. Read only on the rare `all_failed` path, so it is
    intentionally NOT cached — toggling takes effect without a container
    recycle."""
    name = os.getenv("GRUG_FALLBACK_ENABLED_SSM", "")
    if not name:
        return False
    try:
        value = _ssm.get_parameter(Name=name)["Parameter"]["Value"].strip().lower()
    except Exception as e:  # noqa: BLE001 — best-effort config; never break a review
        log.warning(
            "fallback_enabled_fetch_failed",
            extra={"param": name, "kind": type(e).__name__},
        )
        return False
    return value in ("true", "1", "yes", "on")

