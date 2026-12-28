"""Postgres install store - exact-API port of the DDB install_store.

Same public surface, same single-table layout (see the "Single-table
layout (grug_kv)" glossary row in CONTEXT.md / specs/DESIGN.md for the
PK/SK shapes); storage is the grug_kv table from pg_base.py. Since the
#354 swap install_store.py is a facade re-exporting this module (no
runtime dual-backend seam: the rollback seam is git + the image tag -
rule-of-three, ADR-0001).

Semantics deliberately preserved from the DDB adapter:
- record_installation: atomic upsert that PRESERVES the original
  installed_at under concurrent duplicate deliveries (DDB
  if_not_exists -> single-statement jsonb upsert here).
- claim_delivery: win-once atomic claim (DDB conditional put ->
  INSERT ... ON CONFLICT with expired-row takeover; DDB's TTL machinery
  would have deleted an expired claim, Postgres must treat it as free).
- All reads filter TTL-expired rows (pg_base.TTL_LIVE) - DDB expiry is
  lazy-delete, ours is read-filter + hourly opportunistic purge.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, Optional, TypedDict, cast

from psycopg import sql
from psycopg.types.json import Jsonb

from adapters import pg_base
from adapters.pg_base import TTL_LIVE, decode_item, encode_attrs, get_pool
from ledger import SECOND_LINEAGE_REVIEWER
from review_types import verdict as _derive_verdict  # leaf import (no cycle)

log = logging.getLogger("grug.adapters.pg_install_store")


def _inst_pk(install_id: int | str) -> str:
    return f"INST#{install_id}"


def _user_pk(github_user_id: int | str) -> str:
    return f"USER#{github_user_id}"


def _get_item(pk: str, sk: str) -> dict[str, Any] | None:
    with get_pool().connection() as conn:
        row = conn.execute(
            f"SELECT pk, sk, data FROM grug_kv WHERE pk = %s AND sk = %s AND {TTL_LIVE}",
            (pk, sk),
        ).fetchone()
    if not row:
        return None
    return decode_item(row[0], row[1], row[2])


def record_installation(
    *,
    install_id: int,
    account_login: str,
    account_type: str,
    installed_by_user_id: int,
) -> None:
    """Idempotent upsert of INST#<id> META row on `installation:created`.

    Single-statement upsert: concurrent duplicate webhook deliveries
    cannot race-overwrite the original install timestamp (the jsonb
    merge keeps the existing installed_at when present - same guarantee
    the DDB if_not_exists expression gave).
    """
    now = datetime.now(timezone.utc).isoformat()
    attrs = {
        "account_login": account_login,
        "account_type": account_type,
        "installed_by_user_id": str(installed_by_user_id),
        "GSI1PK": str(installed_by_user_id),
        "GSI1SK": _inst_pk(install_id),
        "installed_at": now,
    }
    pg_base.maybe_purge_expired()
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, gsi1pk, gsi1sk)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(g1pk)s, %(g1sk)s)
            ON CONFLICT (pk, sk) DO UPDATE SET
                data = (grug_kv.data || %(data)s)
                       || jsonb_build_object(
                              'installed_at',
                              COALESCE(grug_kv.data->'installed_at',
                                       %(data)s->'installed_at')),
                gsi1pk = %(g1pk)s,
                gsi1sk = %(g1sk)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": "META",
                "data": encode_attrs(attrs),
                "g1pk": attrs["GSI1PK"],
                "g1sk": attrs["GSI1SK"],
            },
        )


def delete_installation(install_id: int) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), "META"),
        )


def get_installation(install_id: int) -> dict[str, Any] | None:
    return _get_item(_inst_pk(install_id), "META")


def is_install_allowlisted(install_id: int) -> bool:
    """Return True iff INST#<id> exists AND its installer is allowlisted.

    Two-hop lookup, same shape + logging as the DDB adapter (callers
    and dashboards grep these event names).
    """
    inst = get_installation(install_id)
    if not inst:
        log.info("allowlist_miss_no_install", extra={"install_id": install_id})
        return False
    user_id = inst.get("installed_by_user_id")
    if not user_id:
        log.warning(
            "allowlist_install_missing_user_id",
            extra={"install_id": install_id},
        )
        return False
    # PROJECTED read (audit H2): the DDB original used
    # ProjectionExpression="allowlisted" so the webhook NEVER holds the
    # OAuth blobs that live on the same row; Postgres has no IAM
    # projection, so this query is the enforcement now.
    with get_pool().connection() as conn:
        row = conn.execute(
            f"SELECT data->'allowlisted' FROM grug_kv "
            f"WHERE pk = %s AND sk = 'META' AND {TTL_LIVE}",
            (_user_pk(user_id),),
        ).fetchone()
    user = {"allowlisted": row[0]} if row is not None else None
    if not user:
        log.info(
            "allowlist_miss_no_user",
            extra={"install_id": install_id, "user_id": user_id},
        )
        return False
    allowlisted = bool(user.get("allowlisted", False))
    if not allowlisted:
        log.info(
            "allowlist_miss_user_not_allowlisted",
            extra={"install_id": install_id, "user_id": user_id},
        )
    return allowlisted


def list_all_install_ids() -> list[int]:
    """Every live INST#<id> row's id, regardless of allowlist status
    (grug#842: reconciliation needs the UNFILTERED set - a row whose
    installer fell off the allowlist is still a row that exists, and an
    install missing from GitHub entirely is exactly what this compares
    against `list_app_installations()` to find)."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            sql.SQL(
                "SELECT pk FROM grug_kv WHERE sk = 'META' AND pk LIKE 'INST#%' AND {ttl}"
            ).format(ttl=sql.SQL(TTL_LIVE)),
        ).fetchall()
    install_ids: list[int] = []
    for (pk,) in rows:
        _, sep, id_str = pk.partition("#")
        if not sep:
            continue
        try:
            install_ids.append(int(id_str))
        except (TypeError, ValueError):
            log.warning("install_pk_unparsable", extra={"pk": pk})
    return install_ids


def list_allowlisted_installs() -> list[int]:
    """Install_ids whose installer is allowlisted (poller batch, #247b).

    The DDB version SCANned; here a single WHERE does it. The per-id
    re-check via is_install_allowlisted is kept for log parity (the
    allowlist_miss_* events are how the operator debugs poller gaps).
    """
    return [iid for iid in list_all_install_ids() if is_install_allowlisted(iid)]


# ---------------------------------------------------------------------------
# Per-repo persona toggles
# ---------------------------------------------------------------------------

# Repo-level flags that are NOT persona enable/blocking pairs (those live
# in _DEFAULT_PERSONA_CONFIG, locked to the registry). Writable through
# set_repo_config; read with an explicit default in get_repo_config.
_EXTRA_REPO_FLAGS = frozenset(
    {
        "dep_watch_enabled",
        "reopen_watch_enabled",
        "guard_hygiene_watch_enabled",
        # Chief's ISSUE-time DoR advisory. Its OWN flag, not `tpm_enabled`:
        # turning Chief on for pull requests must not silently start
        # commenting on every issue in the repo. Default OFF.
        "issue_dor_enabled",
        # grug#947: opt-in for the check-run sweep/reconcile periodic pass -
        # same store-driven targeting as dep_watch/pulse, not a blanket
        # every-repo scan. Default OFF.
        "check_run_reconcile_enabled",
        # Chief's `in-scope` row: advisory unless this is set, then it blocks.
        # Default OFF.
        "tpm_in_scope_blocking",
        # Chief's `open-box` row, the same way. Default OFF.
        "tpm_open_box_blocking",
    }
)

# Repo-level flags whose value is a STRING, not a bool (the persona flags and
# _EXTRA_REPO_FLAGS are all bool). elder_voice (#288/#578) is "caveman" | "sage".
# These are exempt from the bool-only value check and validated per-flag below.
_STR_REPO_FLAGS = frozenset({"elder_voice", "pulse_delivery"})

# Repo-level flags whose value is a list of strings. guard_hygiene_dead_ref_
# patterns (#778) is per-install infrastructure data (decommissioned host/
# path names) - it CANNOT ship as a hardcoded list in this PUBLIC repo the
# way workflow_hygiene.py's diff-time list does, so it is read back here
# from the store instead. Exempt from the bool-only value check; validated
# per-flag below (list of non-empty str, or None to leave unchanged).
_LIST_REPO_FLAGS = frozenset({"guard_hygiene_dead_ref_patterns"})

# Repo-level flags whose value is a positive INTEGER (grug#1041: the Elder
# complexity caps). Unset reads back as None, which the scanner resolves to its
# env default, so the default is defined in exactly one place. The upper bound
# keeps a typo from silently disabling the source.
_INT_REPO_FLAGS = frozenset({"complexity_cyclomatic_cap", "complexity_cognitive_cap"})
_INT_REPO_FLAG_MAX = 1000

# Repo-level flags whose value is a non-negative INTEGER SECONDS duration
# (learning approval delay). Zero means "immediate / active on teach".
_DURATION_REPO_FLAGS = frozenset({"learning_approval_delay_seconds"})
_LEARNING_APPROVAL_DELAY_MAX_SECONDS = 30 * 86400  # 30 days cap

_DEFAULT_PERSONA_CONFIG = {
    "tpm_enabled": True,
    "code_reviewer_enabled": True,
    "code_reviewer_blocking": True,  # Elder blocks on real findings (fails open on degraded); matches registry blocking_default
    "guard_enabled": True,
    "guard_blocking": False,
    "warder_enabled": False,
    "warder_gate_blocking": False,  # grug#533: SLO/monitor deploy-gate, advisory by default
    "sentinel_enabled": True,  # safety net, not an opt-in tracer (grug#721)
    "pulse_enabled": False,
    "pulse_comment_nudge_enabled": False,  # #656: suggested-fix replies on stale threads
    "smasher_enabled": False,  # execution tracer (#469): opt-in per repo
    "walkthrough_enabled": True,  # Teller PR-walkthrough comment (#554)
}


def _repo_sk(repo_id: int | str) -> str:
    return f"REPO#{repo_id}"


def list_user_installations(github_user_id: str) -> list[dict[str, Any]]:
    """INST# rows installed by this user - the GSI1 query becomes an
    indexed column lookup."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE gsi1pk = %s AND gsi1sk LIKE 'INST#%%' AND {TTL_LIVE}
            """,
            (str(github_user_id),),
        ).fetchall()
    return [decode_item(*r) for r in rows]


def _read_int_repo_flag(flag: str, raw: Any) -> int | None:
    """The stored value of an _INT_REPO_FLAGS flag, or None when it is absent or
    not an int in [1, _INT_REPO_FLAG_MAX] (the same range the write path
    enforces). Never raises; a present-but-unreadable value is logged so a bad
    cell does not silently fall back to the default."""
    if raw is None:
        return None
    if not isinstance(raw, bool) and isinstance(raw, int) and 1 <= raw <= _INT_REPO_FLAG_MAX:
        return raw
    log.warning(
        "repo_config_int_flag_invalid",
        extra={"flag": flag, "kind": type(raw).__name__},
    )
    return None


def _decode_repo_config(item: Mapping[str, Any]) -> dict[str, Any]:
    """Decode a stored REPO# row (or an empty mapping for defaults) into
    the normalized repo-config dict.

    A missing row and an empty row are the same shape: every field
    falls through to its default below (no separate early-return to
    keep in sync). Persona flags derive from _DEFAULT_PERSONA_CONFIG's
    keys (#465, ADR-0010): adding a persona's flags to the default
    dict makes them flow through this read path with no edit here.
    """
    rid = item.get("enforcement_ruleset_id")
    cfg: dict[str, Any] = {
        flag: bool(item.get(flag, default))
        for flag, default in _DEFAULT_PERSONA_CONFIG.items()
    }
    cfg["enforcement_ruleset_id"] = int(rid) if rid is not None else None
    cfg["force_disable_enforcement"] = bool(
        item.get("force_disable_enforcement", False)
    )
    # Learning approval delay: seconds a newly-taught learning stays pending
    # before becoming active. Zero (default) = active immediately.
    cfg["learning_approval_delay_seconds"] = int(
        item.get("learning_approval_delay_seconds") or 0
    )
    # Derived from _EXTRA_REPO_FLAGS rather than one hand-written line per
    # flag (#655). The old form needed an edit in TWO places to add a flag,
    # and nothing enforced the pair - a flag added to _EXTRA_REPO_FLAGS but
    # missed here would validate on write and then read back as absent,
    # silently disabling the feature it gates. All such flags default False.
    for _flag in _EXTRA_REPO_FLAGS:
        cfg[_flag] = bool(item.get(_flag, False))
    # Elder voice pack (#288/#578): stored only for entitled installs that
    # opted in; every other repo reads the caveman free default.
    cfg["elder_voice"] = str(item.get("elder_voice") or "caveman")
    cfg["pulse_delivery"] = str(item.get("pulse_delivery") or "label")
    # Guard hygiene-watch dead-ref patterns (#778): absent row/field reads
    # back as (), the same "unconfigured, not clean" shape scan_dead_refs
    # already treats as a no-op - the visibility fix is the caller logging
    # that empty state, not this read path.
    cfg["guard_hygiene_dead_ref_patterns"] = tuple(
        str(p) for p in (item.get("guard_hygiene_dead_ref_patterns") or ())
    )
    # grug#1041: None = unset; the scanner applies its env default. A stored
    # value that is not a clean in-range int (hand-edited row, legacy bool) also
    # reads back as unset: callers like the dashboard listing and the
    # enforcement pass have no fallback around this read.
    for _flag in _INT_REPO_FLAGS:
        cfg[_flag] = _read_int_repo_flag(_flag, item.get(_flag))
    return cfg


def default_repo_config() -> dict[str, Any]:
    """Return a fresh normalized default repo-config dict."""
    return _decode_repo_config({})


def get_repo_config(install_id: int, repo_id: int) -> dict[str, Any]:
    item = _get_item(_inst_pk(install_id), _repo_sk(repo_id)) or {}
    return _decode_repo_config(item)


def get_repo_configs(install_id: int) -> dict[int, dict[str, Any]]:
    """Fetch all stored per-repo configs for an installation in one query,
    keyed by repo_id. Repos without a stored row are omitted; callers fall
    back to `default_repo_config()`."""
    pk = _inst_pk(install_id)
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"SELECT sk, data FROM grug_kv WHERE pk = %s AND sk LIKE 'REPO#%%' AND {TTL_LIVE}",  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
            (pk,),
        ).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for sk, data in rows:
        _, sep, id_str = sk.partition("#")
        if not sep:
            continue
        try:
            repo_id = int(id_str)
        except (TypeError, ValueError):
            log.warning("repo_config_sk_unparsable", extra={"pk": pk, "sk": sk})
            continue
        item = decode_item(pk, sk, data)
        out[repo_id] = _decode_repo_config(item)
    return out


# ---------------------------------------------------------------------------
# Short-lived installation repository index cache (grug_kv TTL row)
# ---------------------------------------------------------------------------

_REPO_INDEX_SK = "REPO_INDEX"
INSTALL_REPO_INDEX_TTL_SECONDS = 60


def put_install_repo_index(
    install_id: int,
    repos: Mapping[int, tuple[str, str]],
    *,
    ttl_seconds: int = INSTALL_REPO_INDEX_TTL_SECONDS,
    merge: bool = False,
) -> None:
    """Store a short-lived `repo_id -> (full_name, default_branch)` index
    for an installation in `grug_kv`.

    `merge=False` (default, used by `list_install_repos`) atomically replaces
    the cached snapshot. `merge=True` (used after an early-exit cache-miss
    scan) merges newly discovered entries into any live cached snapshot and
    refreshes its TTL, or replaces an expired/absent row.
    """
    ttl = int(datetime.now(timezone.utc).timestamp() + ttl_seconds)
    encoded_repos = {
        str(int(repo_id)): {"full_name": str(full_name), "default_branch": str(default_branch or "main")}
        for repo_id, (full_name, default_branch) in repos.items()
    }
    attrs: dict[str, Any] = {"repos": encoded_repos, "ttl": ttl}
    params = {
        "pk": _inst_pk(install_id),
        "sk": _REPO_INDEX_SK,
        "data": encode_attrs(attrs),
        "ttl": ttl,
    }
    with get_pool().connection() as conn:
        if merge:
            conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl)
                VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
                ON CONFLICT (pk, sk) DO UPDATE SET
                    data = CASE
                        WHEN (grug_kv.ttl IS NULL OR grug_kv.ttl > EXTRACT(EPOCH FROM now()))
                        THEN jsonb_set(
                            %(data)s,
                            '{repos}',
                            COALESCE(grug_kv.data->'repos', '{}'::jsonb)
                            || COALESCE(%(data)s->'repos', '{}'::jsonb)
                        )
                        ELSE %(data)s
                    END,
                    ttl = %(ttl)s
                """,
                params,
            )
        else:
            conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl)
                VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
                ON CONFLICT (pk, sk) DO UPDATE
                    SET data = %(data)s, ttl = %(ttl)s
                """,
                params,
            )


def get_install_repo_index(install_id: int) -> dict[int, tuple[str, str]] | None:
    """Return the live cached `repo_id -> (full_name, default_branch)` index
    for an installation, or None if absent/expired."""
    item = _get_item(_inst_pk(install_id), _REPO_INDEX_SK)
    if not item:
        return None
    raw_repos = item.get("repos")
    if not isinstance(raw_repos, dict):
        return None
    out: dict[int, tuple[str, str]] = {}
    for raw_id, entry in raw_repos.items():
        if not isinstance(entry, dict):
            continue
        full_name = entry.get("full_name")
        if not isinstance(full_name, str) or not full_name:
            continue
        try:
            repo_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        default_branch = entry.get("default_branch")
        branch_str = str(default_branch) if isinstance(default_branch, str) and default_branch else "main"
        out[repo_id] = (full_name, branch_str)
    return out


def delete_install_repo_index(install_id: int) -> None:
    """Invalidate the cached installation repository index."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), _REPO_INDEX_SK),
        )


# ---------------------------------------------------------------------------
# Short-lived installation enforcement state cache (grug_kv TTL row)
# ---------------------------------------------------------------------------

_ENFORCEMENT_CACHE_SK = "ENFORCEMENT_CACHE"
INSTALL_ENFORCEMENT_CACHE_TTL_SECONDS = 60
_VALID_ENFORCEMENT_STATES = frozenset({
    "grug_managed",
    "external",
    "none",
    "unknown",
    "permission_denied",
})


def put_install_enforcement_cache(
    install_id: int,
    states: Mapping[int, str],
    *,
    ttl_seconds: int = INSTALL_ENFORCEMENT_CACHE_TTL_SECONDS,
    merge: bool = True,
) -> None:
    """Store short-lived `repo_id -> enforcement_state` entries for an
    installation under `PK = INST#{install_id}`, `SK = ENFORCEMENT_CACHE`.

    Each entry carries its own `expires_at` timestamp so merging new misses
    into a live row does not extend older entries past their TTL.
    """
    now = datetime.now(timezone.utc).timestamp()
    expires_at = now + ttl_seconds
    ttl = int(expires_at)
    encoded_states = {
        str(int(repo_id)): {"state": str(state), "expires_at": expires_at}
        for repo_id, state in states.items()
        if str(state) in _VALID_ENFORCEMENT_STATES
    }
    if not encoded_states:
        return
    attrs: dict[str, Any] = {"states": encoded_states, "ttl": ttl}
    params = {
        "pk": _inst_pk(install_id),
        "sk": _ENFORCEMENT_CACHE_SK,
        "data": encode_attrs(attrs),
        "ttl": ttl,
    }
    with get_pool().connection() as conn:
        if merge:
            conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl)
                VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
                ON CONFLICT (pk, sk) DO UPDATE SET
                    data = CASE
                        WHEN (grug_kv.ttl IS NULL OR grug_kv.ttl > EXTRACT(EPOCH FROM now()))
                        THEN jsonb_set(
                            %(data)s,
                            '{states}',
                            COALESCE(grug_kv.data->'states', '{}'::jsonb)
                            || COALESCE(%(data)s->'states', '{}'::jsonb)
                        )
                        ELSE %(data)s
                    END,
                    ttl = %(ttl)s
                """,
                params,
            )
        else:
            conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl)
                VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
                ON CONFLICT (pk, sk) DO UPDATE
                    SET data = %(data)s, ttl = %(ttl)s
                """,
                params,
            )


def get_install_enforcement_cache(install_id: int) -> dict[int, str] | None:
    """Return live cached `repo_id -> enforcement_state` entries for an
    installation, or None if the row is absent/expired."""
    item = _get_item(_inst_pk(install_id), _ENFORCEMENT_CACHE_SK)
    if not item:
        return None
    raw_states = item.get("states")
    if not isinstance(raw_states, dict):
        return None
    now = datetime.now(timezone.utc).timestamp()
    out: dict[int, str] = {}
    for raw_id, entry in raw_states.items():
        if not isinstance(entry, dict):
            continue
        state = entry.get("state")
        if not isinstance(state, str) or state not in _VALID_ENFORCEMENT_STATES:
            continue
        exp = entry.get("expires_at")
        if isinstance(exp, (int, float)) and exp <= now:
            continue
        try:
            repo_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        out[repo_id] = state
    return out


def delete_install_enforcement_cache(
    install_id: int,
    repo_id: int | None = None,
) -> None:
    """Invalidate the cached enforcement state for an installation or a single
    repository within it."""
    pk = _inst_pk(install_id)
    with get_pool().connection() as conn:
        if repo_id is None:
            conn.execute(
                "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
                (pk, _ENFORCEMENT_CACHE_SK),
            )
        else:
            conn.execute(
                """
                UPDATE grug_kv
                SET data = jsonb_set(
                    data,
                    '{states}',
                    COALESCE(data->'states', '{}'::jsonb) - %(repo_key)s
                )
                WHERE pk = %(pk)s AND sk = %(sk)s
                """,
                {"pk": pk, "sk": _ENFORCEMENT_CACHE_SK, "repo_key": str(int(repo_id))},
            )


def _merge_attrs(pk: str, sk: str, attrs: dict[str, Any]) -> None:
    """Sparse jsonb merge-upsert (DDB update_item SET parity: creates the
    row when absent, merges fields when present).

    Known divergence (audit L8, deliberate): merging into a TTL-EXPIRED
    row does not clear its ttl - the write lands on a row reads ignore
    and the purge later removes. DDB would resurrect a sparse live row
    (its own latent bug: such rows KeyError in the list readers). The
    PG behavior is the safer of the two."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data) VALUES (%(pk)s, %(sk)s, %(data)s)
            ON CONFLICT (pk, sk) DO UPDATE SET data = grug_kv.data || %(data)s
            """,
            {"pk": pk, "sk": sk, "data": encode_attrs(attrs)},
        )


def _validate_str_repo_flags(persona_flags: dict[str, Any], install_id: int) -> None:
    """Per-flag validation for _STR_REPO_FLAGS values, split out of
    set_repo_config (#778, Elder: cyclomatic 17 > cap 15) so a scalar
    flag's semantics live in one seam instead of growing the write path
    every time a new kind of flag is added.

    elder_voice (#288/#578): must be "caveman" or "sage", and "sage" is a
    paid pack gated on the install allowlist. Runs AFTER the caller has
    already confirmed the flag is known (it is in _STR_REPO_FLAGS)."""
    voice = persona_flags.get("elder_voice")
    if voice is not None and voice not in ("caveman", "sage"):
        raise ValueError(
            f"elder_voice must be one of ('caveman', 'sage'), got {voice!r}"
        )
    if voice == "sage" and not is_install_allowlisted(install_id):
        raise ValueError(
            f"elder_voice='sage' requires an allowlisted (paid) "
            f"installation; install {install_id} is not entitled"
        )
    delivery = persona_flags.get("pulse_delivery")
    if delivery is not None and delivery not in ("label", "comment"):
        raise ValueError("pulse_delivery must be 'label' or 'comment'")


def _validate_list_repo_flags(persona_flags: dict[str, Any]) -> None:
    """Per-flag validation for _LIST_REPO_FLAGS values, split out of
    set_repo_config for the same reason as _validate_str_repo_flags: the
    write path's branching should not grow with every new flag KIND.

    Loops over _LIST_REPO_FLAGS rather than naming
    guard_hygiene_dead_ref_patterns directly, so the next list-valued
    flag needs no new branch here - only a new frozenset member. Each
    supplied value must be a list of non-empty strings; guard_hygiene_
    dead_ref_patterns (#778) is the first of these - decommissioned-infra
    names that are the ONLY writer path into the store (they never
    appear in this repo's source, see hygiene_watch.py's module
    docstring), so a typo here is silent for the whole category rather
    than caught by a linter."""
    for flag in _LIST_REPO_FLAGS:
        value = persona_flags.get(flag)
        if value is None:
            continue
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item for item in value
        ):
            raise ValueError(
                f"{flag} must be a list of non-empty strings, got {value!r}"
            )


def _validate_int_repo_flags(persona_flags: dict[str, Any]) -> None:
    """Each supplied _INT_REPO_FLAGS value must be an int in
    [1, _INT_REPO_FLAG_MAX]. bool is an int subclass, so it is refused
    explicitly."""
    for flag in _INT_REPO_FLAGS:
        value = persona_flags.get(flag)
        if value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= _INT_REPO_FLAG_MAX
        ):
            raise ValueError(
                f"{flag} must be a positive integer <= {_INT_REPO_FLAG_MAX}, "
                f"got {value!r}"
            )


def _validate_duration_repo_flags(persona_flags: dict[str, Any]) -> None:
    """Each supplied _DURATION_REPO_FLAGS value must be a non-negative int
    of seconds, capped at _LEARNING_APPROVAL_DELAY_MAX_SECONDS. Zero means
    "active immediately" (the default)."""
    for flag in _DURATION_REPO_FLAGS:
        value = persona_flags.get(flag)
        if value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= _LEARNING_APPROVAL_DELAY_MAX_SECONDS
        ):
            raise ValueError(
                f"{flag} must be a non-negative integer of seconds "
                f"<= {_LEARNING_APPROVAL_DELAY_MAX_SECONDS}, got {value!r}"
            )


def set_repo_config(
    *,
    install_id: int,
    repo_id: int,
    repo_full_name: str,
    updated_by_user_id: str,
    **persona_flags: bool | int | str | list[str] | None,
) -> dict[str, Any]:
    """Upsert per-repo override; returns the FIELDS THAT WERE UPDATED
    (same contract as the DDB adapter). Sparse merge preserves fields
    managed by other writers (enforcement_ruleset_id).

    Persona flags arrive as keyword arguments validated against
    _DEFAULT_PERSONA_CONFIG's keys (#465, ADR-0010): any key in the
    default dict is writable, so a new persona's flags work here with
    no edit; an unknown key raises TypeError, preserving the explicit-
    signature era's unexpected-keyword behavior (typo protection).
    None = leave the stored value alone (sparse merge)."""
    unknown = (
        set(persona_flags)
        - set(_DEFAULT_PERSONA_CONFIG)
        - _EXTRA_REPO_FLAGS
        - _STR_REPO_FLAGS
        - _LIST_REPO_FLAGS
        - _INT_REPO_FLAGS
        - _DURATION_REPO_FLAGS
    )
    if unknown:
        raise TypeError(
            f"set_repo_config() got unknown persona flag(s) {sorted(unknown)}; "
            f"known flags: {sorted(_DEFAULT_PERSONA_CONFIG)}"
        )
    # Values get the same rigor as keys (audit #477 M3): bool(value)
    # would silently store True for a truthy non-bool like "false" if a
    # caller ever passed a query-string value through. String-valued flags
    # (_STR_REPO_FLAGS, e.g. elder_voice) and list-valued flags
    # (_LIST_REPO_FLAGS, e.g. guard_hygiene_dead_ref_patterns) are exempt
    # here and validated by their own per-kind helper below.
    non_bool = {
        flag: value
        for flag, value in persona_flags.items()
        if flag not in _STR_REPO_FLAGS
        and flag not in _LIST_REPO_FLAGS
        and flag not in _INT_REPO_FLAGS
        and flag not in _DURATION_REPO_FLAGS
        and value is not None
        and not isinstance(value, bool)
    }
    if non_bool:
        raise TypeError(
            f"set_repo_config() persona flags must be bool or None; got {non_bool!r}"
        )
    _validate_str_repo_flags(persona_flags, install_id)
    _validate_list_repo_flags(persona_flags)
    _validate_int_repo_flags(persona_flags)
    _validate_duration_repo_flags(persona_flags)
    now = datetime.now(timezone.utc).isoformat()
    updated_fields: dict[str, Any] = {
        flag: value for flag, value in persona_flags.items() if value is not None
    }
    attrs: dict[str, Any] = {
        "repo_full_name": repo_full_name,
        "updated_at": now,
        "updated_by_user_id": str(updated_by_user_id),
        **updated_fields,
    }
    _merge_attrs(_inst_pk(install_id), _repo_sk(repo_id), attrs)
    return updated_fields


def refresh_repo_name(
    install_id: int, repo_id: int, stale_full_name: str, repo_full_name: str
) -> bool:
    """Store a verified rename on an already configured repository row.

    UPDATE-only, unlike `set_repo_config`'s merge-upsert: a deleted or
    TTL-expired row stays gone, and the jsonb merge touches only
    `repo_full_name`, so a configuration edit that landed after the stale
    name was read (flags, enforcement id, updated_by_user_id) survives.
    The write is conditional on `stale_full_name`, the name the caller
    read, so a newer rename or edit that already changed the stored name
    is never overwritten by this pass; that predicate also keeps a sparse
    row written by another writer (enforcement only, never configured)
    from gaining a name.
    Returns whether a live configured row was updated. Callers own the
    identity proof: this must only be called for a rename verified
    against the same installation and numeric repository ID (#2250).
    """
    with get_pool().connection() as conn:
        cur = conn.execute(
            f"UPDATE grug_kv SET data = data || %(data)s WHERE pk = %(pk)s AND sk = %(sk)s AND {TTL_LIVE} AND data->>'repo_full_name' = %(stale)s",  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input; every value is a bound parameter
            {
                "pk": _inst_pk(install_id),
                "sk": _repo_sk(repo_id),
                "stale": stale_full_name,
                "data": encode_attrs({"repo_full_name": repo_full_name}),
            },
        )
    return cur.rowcount == 1


def get_enforcement_id(install_id: int, repo_id: int) -> int | None:
    item = _get_item(_inst_pk(install_id), _repo_sk(repo_id))
    if not item:
        return None
    val = item.get("enforcement_ruleset_id")
    return int(val) if val is not None else None


def set_enforcement_id(
    install_id: int,
    repo_id: int,
    ruleset_id: int | None,
) -> None:
    """Update only enforcement_ruleset_id (REMOVE semantics for None)."""
    if ruleset_id is not None:
        _merge_attrs(
            _inst_pk(install_id),
            _repo_sk(repo_id),
            {"enforcement_ruleset_id": ruleset_id},
        )
    else:
        with get_pool().connection() as conn:
            conn.execute(
                """
                UPDATE grug_kv SET data = data - 'enforcement_ruleset_id'
                WHERE pk = %s AND sk = %s
                """,
                (_inst_pk(install_id), _repo_sk(repo_id)),
            )


def is_persona_enabled_in_config(cfg: Mapping[str, Any], persona: str) -> bool:
    key = f"{persona}_enabled"
    return bool(cfg.get(key, _DEFAULT_PERSONA_CONFIG.get(key, True)))


def is_persona_enabled(install_id: int, repo_id: int, persona: str) -> bool:
    cfg = get_repo_config(install_id, repo_id)
    return is_persona_enabled_in_config(cfg, persona)


# ---------------------------------------------------------------------------
# Elder reaction-poll comment records (#245)
# ---------------------------------------------------------------------------


class CommentFindingOrigin(TypedDict):
    backend: str
    model: str
    review_span_context: Optional[dict]


class CommentRecord(TypedDict):
    comment_id: int
    repo: str
    pr_number: int
    review_span_context: Optional[dict]
    finding_tags: dict[str, str]
    finding_origins: NotRequired[list[CommentFindingOrigin]]
    finding_text: NotRequired[str]
    head_sha: NotRequired[str]
    author_login: NotRequired[str]
    trust_reactors: NotRequired[bool]
    last_verdict: NotRequired[Optional[str]]
    # Living review (#1187): the finding's annotated state, `{"state":
    # "addressed"|"resolved"|"dismissed", "sha": <short sha or "">}`, or
    # absent/None while the finding is open.
    resolution: NotRequired[Optional[dict[str, str]]]
    # Epoch seconds when the record expires (created + the record TTL); the
    # reaction poll derives a comment's age from it.
    ttl: NotRequired[int]


def _comment_record_sk(comment_id: int | str) -> str:
    return f"CRCOMMENT#{comment_id}"


_COMMENT_RECORD_TTL_DAYS = 30


def put_comment_record(
    *,
    install_id: int,
    comment_id: int,
    repo: str,
    pr_number: int,
    review_span_context: Optional[dict],
    finding_tags: dict[str, str],
    finding_origins: Optional[list[CommentFindingOrigin]] = None,
    finding_text: str = "",
    head_sha: str = "",
    author_login: str = "",
    trust_reactors: bool = True,
) -> None:
    ttl = int(datetime.now(timezone.utc).timestamp() + _COMMENT_RECORD_TTL_DAYS * 86400)
    attrs = {
        "comment_id": int(comment_id),
        "repo": repo,
        "pr_number": int(pr_number),
        "review_span_context": review_span_context,
        "finding_tags": finding_tags,
        "ttl": ttl,
    }
    if finding_origins:
        attrs["finding_origins"] = finding_origins
    if finding_text:
        attrs["finding_text"] = finding_text
    if head_sha:
        attrs["head_sha"] = head_sha
    if author_login:
        attrs["author_login"] = author_login
    if trust_reactors:
        attrs["trust_reactors"] = True
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _comment_record_sk(comment_id),
                "data": encode_attrs(attrs),
                "ttl": ttl,
            },
        )


class CheckVerdictRecord(TypedDict):
    persona: str
    repo: str
    pr_number: int
    head_sha: str
    conclusion: str
    summary: str
    findings_count: int
    blocking: bool
    verdict: str
    created_at: str
    degraded_reason: NotRequired[Optional[str]]
    author_family: NotRequired[str]
    reviewer_family: NotRequired[str]


_CHECK_VERDICT_TTL_DAYS = 90


def _check_verdict_sk(head_sha: str, persona: str) -> str:
    return f"ACT#{head_sha}#{persona}"


def put_check_verdict(
    *,
    install_id: int,
    persona: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    conclusion: str,
    summary: str,
    findings_count: int,
    blocking: bool,
    created_at: str,
    degraded_reason: Optional[str] = None,
    author_family: Optional[str] = None,
    reviewer_family: Optional[str] = None,
) -> None:
    """Upsert a Check verdict; the denormalized `verdict` badge is DERIVED
    via review_types.verdict (never a parameter) - ADR-0003 invariant
    enforced by construction, identical to the DDB adapter."""
    ttl = int(datetime.now(timezone.utc).timestamp() + _CHECK_VERDICT_TTL_DAYS * 86400)
    attrs: dict[str, Any] = {
        "persona": persona,
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "conclusion": conclusion,
        "summary": summary,
        "findings_count": int(findings_count),
        "blocking": bool(blocking),
        "verdict": _derive_verdict(
            conclusion=conclusion,
            findings_count=int(findings_count),
            degraded_reason=degraded_reason,
        ),
        "created_at": created_at,
        "ttl": ttl,
    }
    if degraded_reason:
        attrs["degraded_reason"] = degraded_reason
    if author_family:
        attrs["author_family"] = author_family
    if reviewer_family:
        attrs["reviewer_family"] = reviewer_family
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _check_verdict_sk(head_sha, persona),
                "data": encode_attrs(attrs),
                "ttl": ttl,
            },
        )


def get_check_verdict(
    install_id: int,
    head_sha: str,
    persona: str,
) -> Optional[CheckVerdictRecord]:
    """One persona's stored Check verdict for one commit, or None if that
    persona never posted a verdict for this head_sha (or it has expired
    past its 90-day TTL). Direct pk+sk point lookup - same shape as
    `get_comment_record` - so a caller checking "did Elder's last review
    on this PR still have blocking findings" costs one row read, not a
    bulk `list_check_verdicts` scan."""
    item = _get_item(_inst_pk(install_id), _check_verdict_sk(head_sha, persona))
    return cast("Optional[CheckVerdictRecord]", item) if item else None


# Mirrors review_types.verdict from raw JSONB columns (ADR-0003) so SQL
# filtering heals on read identically to Python when mapping rules change.
_DERIVED_VERDICT_SQL = """
CASE
    WHEN COALESCE(data->>'degraded_reason', '') <> '' THEN 'errored'
    WHEN COALESCE(data->>'conclusion', '') = 'failure' THEN 'block'
    WHEN COALESCE(data->>'conclusion', '') NOT IN ('success', 'neutral') THEN 'errored'
    WHEN (
        CASE WHEN data->>'findings_count' ~ '^-?[0-9]+$'
             THEN (data->>'findings_count')::int
             ELSE 0
        END
    ) <> 0 THEN 'warn'
    ELSE 'pass'
END
""".strip()


def list_check_verdicts(
    install_id: int,
    limit: int | None = 50,
    verdict: str | None = None,
) -> list[CheckVerdictRecord]:
    """An install's Check verdicts, newest-first. Sorting, optional `verdict`
    filtering (derived from raw columns per ADR-0003), and `limit` run in SQL
    so reads stay bounded by `limit` instead of the full 90-day partition."""
    verdict_clause = (
        sql.SQL("")
        if verdict is None
        else sql.SQL("AND ({derived}) = %(verdict)s").format(
            derived=sql.SQL(_DERIVED_VERDICT_SQL)
        )
    )
    limit_clause = sql.SQL("") if limit is None else sql.SQL("LIMIT %(limit)s")
    params: dict[str, Any] = {
        "pk": _inst_pk(install_id),
        "verdict": verdict,
        "limit": None if limit is None else max(0, int(limit)),
    }
    query_sql = sql.SQL(
        "SELECT pk, sk, data FROM grug_kv "
        "WHERE pk = %(pk)s AND sk LIKE 'ACT#%%' AND {ttl} "
        "{verdict_clause} "
        "ORDER BY (data->>'created_at') COLLATE \"C\" DESC "
        "{limit_clause}"
    ).format(
        ttl=sql.SQL(TTL_LIVE),
        verdict_clause=verdict_clause,
        limit_clause=limit_clause,
    )
    with get_pool().connection() as conn:
        rows = conn.execute(query_sql, params).fetchall()
    out: list[CheckVerdictRecord] = []
    for pk, sk, data in rows:
        item = decode_item(pk, sk, data)
        rec: CheckVerdictRecord = {
            "persona": str(item["persona"]),
            "repo": str(item["repo"]),
            "pr_number": int(item["pr_number"]),
            "head_sha": str(item["head_sha"]),
            "conclusion": str(item["conclusion"]),
            "summary": str(item.get("summary", "")),
            "findings_count": int(item.get("findings_count", 0)),
            "blocking": bool(item.get("blocking", False)),
            "verdict": str(item.get("verdict", "")),
            "created_at": str(item["created_at"]),
        }
        if "degraded_reason" in item:
            rec["degraded_reason"] = item["degraded_reason"]
        for family_key in ("author_family", "reviewer_family"):
            if family_key in item:
                rec[family_key] = str(item[family_key])
        out.append(rec)
    return out


# --- Living Hunt: last completed Elder head per PR (#557) -----------------
# After a successful Elder pass we remember the head we reviewed so the next
# synchronize can scope the LLM to the delta (last..head) instead of the full
# PR base..head. SK is install-scoped; data carries the full repo name.

_ELDER_LAST_TTL_DAYS = 90


def _elder_last_sk(repo: str, pr_number: int) -> str:
    return f"ELDER#LAST#{repo}#{int(pr_number)}"


def put_elder_last_reviewed(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
    patch_id: str = "",
    context_id: str = "",
    change_id: str = "",
    thread_state: str = "",
) -> None:
    """Record the head Elder just finished reviewing for this PR.

    `patch_id` and `context_id` (#1648) let a later head whose PR diff and
    review context are unchanged carry this head's verdict; `change_id`
    (#2146) lets a base merge that only moved context lines carry it.
    `thread_state` (#2268) is a digest of the PR's review threads at that
    head, so a repeat `/grug improve` is answered before it is queued only
    when no thread has changed since."""
    if not head_sha:
        return
    ttl = int(datetime.now(timezone.utc).timestamp() + _ELDER_LAST_TTL_DAYS * 86400)
    attrs = {
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }
    if patch_id:
        attrs["patch_id"] = patch_id
        attrs["context_id"] = context_id
        if change_id:
            attrs["change_id"] = change_id
        if thread_state:
            attrs["thread_state"] = thread_state
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _elder_last_sk(repo, pr_number),
                "data": encode_attrs(attrs),
                "ttl": ttl,
            },
        )


def get_elder_last_reviewed(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
) -> str | None:
    """Return the last Elder-reviewed head for this PR, or None."""
    item = _get_item(_inst_pk(install_id), _elder_last_sk(repo, pr_number))
    if not item:
        return None
    head = item.get("head_sha")
    return str(head) if head else None


def get_elder_carry_record(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
) -> dict[str, str] | None:
    """The last Elder-reviewed head with its patch, context, change and thread
    ids (#1648, #2146, #2268); a record written before one of them lacks it."""
    item = _get_item(_inst_pk(install_id), _elder_last_sk(repo, pr_number))
    if not item or not item.get("head_sha"):
        return None
    return {
        key: str(item.get(key) or "")
        for key in ("head_sha", "patch_id", "context_id", "change_id", "thread_state")
    }


# --- Hunt Board: canonical review session per PR (grug#1207) --------------
# One row per PR holding `review_session.to_dict` output. Writes are
# compare-and-swap on the session's `version` so concurrent personas never
# overwrite each other (`review_session.update_session` re-reads and
# re-applies on a lost race). Install-scoped like ELDER#LAST.

_REVIEW_SESSION_TTL_DAYS = 90


def _review_session_sk(repo: str, pr_number: int) -> str:
    return f"HUNT#{repo}#{int(pr_number)}"


def get_review_session(
    *, install_id: int, repo: str, pr_number: int,
) -> dict[str, Any] | None:
    """The stored session dict (with its `version`), or None for none yet."""
    item = _get_item(_inst_pk(install_id), _review_session_sk(repo, pr_number))
    if not item:
        return None
    item.pop("PK", None)
    item.pop("SK", None)
    item.pop("ttl", None)
    return item


def put_review_session(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    data: dict[str, Any],
    expected_version: int,
) -> bool:
    """Store `data` only if the stored version is still `expected_version`
    (0 = no live row). Returns False when another writer got there first.

    An expired row counts as absent, the same takeover rule as
    claim_delivery, since reads already treat it as gone.
    """
    ttl = int(datetime.now(timezone.utc).timestamp() + _REVIEW_SESSION_TTL_DAYS * 86400)
    params = {
        "pk": _inst_pk(install_id),
        "sk": _review_session_sk(repo, pr_number),
        "data": encode_attrs({**data, "ttl": ttl}),
        "ttl": ttl,
        "expected": str(int(expected_version)),
    }
    with get_pool().connection() as conn:
        if int(expected_version) == 0:
            cur = conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl)
                VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
                ON CONFLICT (pk, sk) DO UPDATE
                    SET data = EXCLUDED.data, ttl = EXCLUDED.ttl
                    WHERE grug_kv.ttl IS NOT NULL
                      AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
                """,
                params,
            )
        else:
            cur = conn.execute(
                f"""
                UPDATE grug_kv SET data = %(data)s, ttl = %(ttl)s
                WHERE pk = %(pk)s AND sk = %(sk)s
                  AND data->>'version' = %(expected)s
                  AND {TTL_LIVE}
                """,  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
                params,
            )
        return cur.rowcount == 1


# --- Elder auto-pause: push log + pause row per PR (grug#1188) -----------
# Two rows beside ELDER#LAST. The push log holds the epoch seconds of the
# PR's recent pushes; the pause row exists while Elder is paused. Both are
# install-scoped like ELDER#LAST.


def _elder_pushes_sk(repo: str, pr_number: int) -> str:
    return f"ELDER#PUSHES#{repo}#{int(pr_number)}"


def _elder_paused_sk(repo: str, pr_number: int) -> str:
    return f"ELDER#PAUSED#{repo}#{int(pr_number)}"


def record_elder_push(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    window_seconds: int,
    pushed_at: int | None = None,
) -> int:
    """Append one push and return how many pushes fall inside the window.

    One atomic statement: rapid pushes arrive as concurrent webhook
    deliveries, and a read-modify-write would drop some of them. Entries
    older than the window are pruned on the same write. The row's TTL is
    one window past the newest push, so an expired row only holds pushes
    the cutoff would drop anyway.
    """
    now = int(pushed_at if pushed_at is not None else datetime.now(timezone.utc).timestamp())
    cutoff = now - int(window_seconds)
    attrs = {"repo": repo, "pr_number": int(pr_number), "pushes": [now]}
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = jsonb_set(
                        grug_kv.data, '{pushes}',
                        COALESCE(
                            (SELECT jsonb_agg(p)
                             FROM jsonb_array_elements(grug_kv.data->'pushes') AS p
                             WHERE p::numeric > %(cutoff)s),
                            '[]'::jsonb
                        ) || to_jsonb(%(now)s::bigint)
                    ),
                    ttl = %(ttl)s
            RETURNING jsonb_array_length(data->'pushes')
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _elder_pushes_sk(repo, pr_number),
                "data": encode_attrs(attrs),
                "ttl": now + int(window_seconds),
                "cutoff": cutoff,
                "now": now,
            },
        ).fetchone()
    return int(row[0]) if row else 1


def pause_elder(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> bool:
    """Pause Elder's per-push reviews for this PR. True only for the caller
    that moved it from not paused to paused, so the pause note posts once.
    An expired pause row reads as free (same TTL takeover as claim_delivery).
    """
    ttl = int(datetime.now(timezone.utc).timestamp() + _ELDER_LAST_TTL_DAYS * 86400)
    attrs = {
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "paused_at": datetime.now(timezone.utc).isoformat(),
    }
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _elder_paused_sk(repo, pr_number),
                "data": encode_attrs(attrs),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def is_elder_paused(*, install_id: int, repo: str, pr_number: int) -> bool:
    """True while Elder's per-push reviews are paused for this PR."""
    return _get_item(_inst_pk(install_id), _elder_paused_sk(repo, pr_number)) is not None


def resume_elder(*, install_id: int, repo: str, pr_number: int) -> bool:
    """Lift the pause and clear the push log. True when a live pause was
    lifted. The push log goes too: pushes made before the resume must not
    re-pause Elder on the first push after it."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            DELETE FROM grug_kv
            WHERE pk = %(pk)s AND sk IN (%(paused)s, %(pushes)s)
            RETURNING sk, {TTL_LIVE}
            """,  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
            {
                "pk": _inst_pk(install_id),
                "paused": _elder_paused_sk(repo, pr_number),
                "pushes": _elder_pushes_sk(repo, pr_number),
            },
        ).fetchall()
    paused_sk = _elder_paused_sk(repo, pr_number)
    return any(sk == paused_sk and live for sk, live in rows)


# --- Last command-triggered Elder run per PR (grug#1430) ------------------
# A `/grug improve` queued behind a review in flight is SERVED by any
# command-triggered Elder run of the same head that started after it was
# posted: that run read every change the commenter made. One row per PR
# holds the latest such start, so the rerun consumer can coalesce a burst of
# commands into one review instead of running the same review N times.

_ELDER_COMMAND_RUN_TTL_SECONDS = 86400


def _elder_command_run_sk(repo: str, pr_number: int) -> str:
    return f"ELDER#CMDRUN#{repo}#{int(pr_number)}"


def record_elder_command_run(
    *, install_id: int, repo: str, pr_number: int, head_sha: str,
    started_at: float, forced: bool = False,
) -> None:
    """Record that a command-triggered Elder run of `head_sha` started at
    `started_at` (epoch seconds), and whether it was `forced` (#2268: only
    such a run serves another forced command). Raises on a database error; the caller
    treats the record as best-effort (a missing row only costs a repeat
    review, never a lost one)."""
    if not head_sha:
        return
    ttl = int(datetime.now(timezone.utc).timestamp() + _ELDER_COMMAND_RUN_TTL_SECONDS)
    attrs = {
        "repo": repo, "pr_number": int(pr_number), "head_sha": head_sha,
        "started_at": float(started_at), "forced": bool(forced),
    }
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _elder_command_run_sk(repo, pr_number),
                "data": encode_attrs(attrs),
                "ttl": ttl,
            },
        )


def get_elder_command_run(
    *, install_id: int, repo: str, pr_number: int,
) -> dict[str, Any] | None:
    """The latest command-triggered Elder run on this PR as
    {"head_sha", "started_at", "forced"}, or None. Raises on a database error."""
    item = _get_item(_inst_pk(install_id), _elder_command_run_sk(repo, pr_number))
    if not item or not item.get("head_sha"):
        return None
    return {
        "head_sha": str(item["head_sha"]),
        "started_at": float(item.get("started_at") or 0),
        "forced": item.get("forced") is True,
    }


# --- Accepted guard removals: one row per PR head (grug#1405) -------------
# `/grug accept-removal <path>` from a trusted maintainer answers a
# `removed-guarded-path` finding. The head SHA is part of the key, so an
# acceptance can never carry over to a new head: a push reads a different
# row, which is empty until someone accepts again.


def _removal_accept_sk(repo: str, pr_number: int, head_sha: str) -> str:
    return f"REMOVAL#ACCEPT#{repo}#{int(pr_number)}#{head_sha}"


def record_removal_acceptance(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
    path: str,
    accepted_by: str,
    comment_id: int,
) -> None:
    """Record that `accepted_by` accepted deleting `path` on `head_sha`.

    One atomic upsert that merges the path into the head's row, so two
    acceptances landing at once both stay. An expired row is replaced, not
    merged into. Raises on a database error; the
    caller tells the commenter it did not take."""
    if not head_sha or not path or not accepted_by:
        raise ValueError("an acceptance needs a head, a path and who accepted it")
    ttl = int(datetime.now(timezone.utc).timestamp() + _ELDER_LAST_TTL_DAYS * 86400)
    entry = {path: {
        "accepted_by": accepted_by,
        "comment_id": int(comment_id),
        "accepted_at": datetime.now(timezone.utc).isoformat(),
    }}
    attrs = {"repo": repo, "pr_number": int(pr_number), "head_sha": head_sha,
             "accepted": entry}
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = CASE
                        WHEN grug_kv.ttl IS NOT NULL
                             AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
                        THEN %(data)s
                        ELSE jsonb_set(
                            grug_kv.data, '{accepted}',
                            COALESCE(grug_kv.data->'accepted', '{}'::jsonb)
                                || %(entry)s
                        )
                    END,
                    ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": _removal_accept_sk(repo, pr_number, head_sha),
                "data": encode_attrs(attrs),
                "entry": encode_attrs(entry),
                "ttl": ttl,
            },
        )


def get_removal_acceptances(
    *, install_id: int, repo: str, pr_number: int, head_sha: str,
) -> dict[str, dict[str, Any]]:
    """The accepted guard removals on exactly this head, by path. Empty for
    any other head. Raises on a database error; the caller keeps the
    finding."""
    if not head_sha:
        return {}
    item = _get_item(_inst_pk(install_id), _removal_accept_sk(repo, pr_number, head_sha))
    accepted = (item or {}).get("accepted")
    if not isinstance(accepted, dict):
        return {}
    return {
        str(path): dict(row) for path, row in accepted.items()
        if isinstance(row, dict) and row.get("accepted_by")
    }


# --- Review-findings ledger (#361 slice 1) ------------------------------
# Ledger rows are REPO-scoped (not install-scoped like the activity feed),
# so they live under their own pk=`LEDGER#<repo>` partition. The access
# pattern is the SAME grug_kv prefix-scan the activity feed uses; the sk
# encodes (class, pr, reviewer, seq) so a class prefix query is natural.


def _ledger_pk(repo: str) -> str:
    return f"LEDGER#{repo}"


def _ledger_sk(finding_class: str, pr: int | None, reviewer: str, digest: str) -> str:
    # zero-pad pr so lexicographic == numeric ordering within a class; the
    # trailing digest is CONTENT-derived (not ingest order) so the same
    # finding always maps to the same key - true idempotency across a
    # reordered corpus (LORE review #536).
    #
    # `pr` may be None (#764): a consensus row written outside a PR context.
    # `NOPR` is deliberately non-numeric - under the `COLLATE "C"` byte
    # ordering the scan uses, 'N' (0x4E) sorts after every digit (0x30-0x39),
    # so unattributed rows land at the end of their class instead of
    # colliding with a real PR number. A zero-pad sentinel like 0000000
    # would be indistinguishable from PR #0.
    pr_part = f"{pr:07d}" if pr is not None else "NOPR"
    return f"{finding_class}#{pr_part}#{reviewer}#{digest}"


def _ledger_digest(row: dict[str, Any], *, preserve_first: bool = False) -> str:
    """Stable 12-hex identity of a finding from its content (finding text +
    timestamp + evidence) - independent of ingest order."""
    import hashlib

    material = "\x1f".join(
        (
            str(row.get("finding", "")),
            "" if preserve_first else str(row.get("ts", "")),
            str(row.get("evidence", "")),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def put_ledger_row(row: dict[str, Any]) -> None:
    """Upsert one ledger finding as a first-class grug_kv row. `row` is the
    raw JSONL dict ({repo, pr, reviewer, severity, class, finding, verdict,
    evidence, ts, commit}). The key is CONTENT-derived, so re-ingesting the
    corpus (even reordered) heals rows in place instead of duplicating."""
    repo = str(row["repo"])
    # A timestamp dates a second-only finding without changing its key,
    # including for older rows written with a blank timestamp.
    preserve_first = (
        row["reviewer"] == SECOND_LINEAGE_REVIEWER and row["verdict"] == "second-only"
    )
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data)
            VALUES (%(pk)s, %(sk)s, %(data)s)
            ON CONFLICT (pk, sk) DO UPDATE SET data = %(data)s
            WHERE NOT %(preserve_first)s
            """,
            {
                "pk": _ledger_pk(repo),
                "sk": _ledger_sk(
                    str(row["class"]),
                    # Mirror parse_row: null/absent pr is a valid row, not a
                    # crash. Without this the store raised TypeError on the
                    # same rows parse_row was silently dropping (#764).
                    int(row["pr"]) if row.get("pr") is not None else None,
                    str(row["reviewer"]),
                    _ledger_digest(row, preserve_first=preserve_first),
                ),
                "data": encode_attrs(dict(row)),
                "preserve_first": preserve_first,
            },
        )


def list_ledger_rows(
    repo: str,
    limit: int | None = None,
    verdict: str | None = None,
) -> list[dict[str, Any]]:
    """Every ledger finding for a repo (the corpus #527 / few-shot read),
    class-ordered. Same prefix-scan shape as list_check_verdicts. `verdict`
    filters in the query, so `limit` counts matches rather than scanned rows."""
    verdict_sql = "" if verdict is None else "AND data->>'verdict' = %(verdict)s"
    limit_sql = "" if limit is None else "LIMIT %(limit)s"
    params = {"pk": _ledger_pk(repo), "verdict": verdict, "limit": limit}
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE pk = %(pk)s AND sk NOT IN ('PRACTICES', 'EXEMPLARS') AND {TTL_LIVE}
            {verdict_sql}
            -- keep the NOT IN list in lockstep with every derived-cache sk
            -- (PRACTICES #527, EXEMPLARS #538): a cached derivation leaking
            -- into the corpus scan feeds Elder its own output as ground truth
            ORDER BY sk COLLATE "C" ASC
            {limit_sql}
            """,
            params,
        ).fetchall()
    return [decode_item(pk, sk, data) for pk, sk, data in rows]


def list_second_lineage_rows(start: date, end: date) -> list[dict[str, Any]]:
    """Read dated second-lineage telemetry across repos in a UTC date range."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE pk LIKE 'LEDGER#%%' AND {TTL_LIVE}
              AND data->>'reviewer' = %s
              AND data->>'ts' >= %s AND data->>'ts' < %s
            """,
            (SECOND_LINEAGE_REVIEWER, start.isoformat(), end.isoformat()),
        ).fetchall()
    return [decode_item(pk, sk, data) for pk, sk, data in rows]


def get_second_lineage_report(week_start: date) -> dict[str, Any] | None:
    return _get_item("SECOND_LINEAGE_REPORT", week_start.isoformat())


def put_second_lineage_report(week_start: date, report: dict[str, Any]) -> bool:
    """Save the weekly report once and tell the caller whether it won."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data) VALUES ('SECOND_LINEAGE_REPORT', %s, %s)
            ON CONFLICT DO NOTHING RETURNING pk
            """,
            (week_start.isoformat(), Jsonb(report)),
        ).fetchone()
    return row is not None


def put_repo_practices(repo: str, practices: list[dict[str, Any]]) -> None:
    """Cache the derived best-practices for a repo (#527) - one row under
    the same LEDGER#<repo> partition, sk='PRACTICES'. Refreshed by the
    ingest/poller pass; read at review time to steer Elder's prompt."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data)
            VALUES (%(pk)s, %(sk)s, %(data)s)
            ON CONFLICT (pk, sk) DO UPDATE SET data = %(data)s
            """,
            {
                "pk": _ledger_pk(repo),
                "sk": "PRACTICES",
                "data": encode_attrs({"practices": practices}),
            },
        )


def get_repo_practices(repo: str) -> list[dict[str, Any]]:
    """The cached best-practices for a repo, or [] if none derived yet."""
    item = _get_item(_ledger_pk(repo), "PRACTICES")
    return list(item.get("practices", [])) if item else []


def put_repo_exemplars(repo: str, exemplars: list[dict[str, Any]]) -> None:
    """Cache the few-shot exemplars for a repo (#538) - one row under the
    same LEDGER#<repo> partition, sk='EXEMPLARS'. Refreshed by the ingest
    pass; read at review time for Elder's EXAMPLES section."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data)
            VALUES (%(pk)s, %(sk)s, %(data)s)
            ON CONFLICT (pk, sk) DO UPDATE SET data = %(data)s
            """,
            {
                "pk": _ledger_pk(repo),
                "sk": "EXEMPLARS",
                "data": encode_attrs({"exemplars": exemplars}),
            },
        )


def get_repo_exemplars(repo: str) -> list[dict[str, Any]]:
    """The cached few-shot exemplars for a repo, or [] if none derived."""
    item = _get_item(_ledger_pk(repo), "EXEMPLARS")
    return list(item.get("exemplars", [])) if item else []


# --- Reply-mined learnings (#670 slice 1, ADR-0020) ---------------------
# Learnings are OPERATOR-taught: a maintainer replied to a finding with a
# preference and grug's classifier restated it as a durable rule. They are
# repo-scoped like the ledger but live under their OWN partition
# (LEARN#<repo>) so they never collide with the ledger corpus scan or its
# PRACTICES / EXEMPLARS cache rows. Distinct from the outcome-taught ledger:
# see ADR-0020 for why the two corpora stay separate.


class Learning(TypedDict):
    text: str
    repo: str
    scope_path: NotRequired[str]
    source_pr: NotRequired[int]
    # #1757: every PR an outcome-proposed rule cites as its evidence.
    source_prs: NotRequired[list[int]]
    source_comment_id: NotRequired[int]
    author: NotRequired[str]
    created_at: NotRequired[str]
    usage_count: NotRequired[int]
    last_used_at: NotRequired[str]
    # Cave Drawings (#1203) lifecycle. Absent on rows written before it.
    id: NotRequired[str]
    status: NotRequired[str]
    version: NotRequired[int]
    history: NotRequired[list[dict[str, Any]]]
    supersedes: NotRequired[str]
    superseded_by: NotRequired[str]
    conflicts_with: NotRequired[list[str]]
    approved_by: NotRequired[str]
    approved_at: NotRequired[str]
    last_used_review: NotRequired[str]
    # Governance (#1571): the taught reason and the finding it answered.
    reason: NotRequired[str]
    finding_class: NotRequired[str]
    finding_category: NotRequired[str]


def _learning_pk(repo: str) -> str:
    return f"LEARN#{repo}"


def _learning_digest(text: str) -> str:
    """Stable 12-hex identity of a learning from its rule text, so the same
    preference taught twice heals in place instead of duplicating."""
    from cave_drawings import learning_id

    return learning_id(text)


def _learning_sk(digest: str) -> str:
    return f"LEARNING#{digest}"


def _normalize_utc_iso(stamp: str) -> str:
    """Coerce a timestamp string to UTC ISO-8601 (+00:00), or now() when
    empty/unparseable. Uniform format keeps text ordering == time ordering."""
    if stamp:
        try:
            parsed = datetime.fromisoformat(stamp)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return datetime.now(timezone.utc).isoformat()


# Learnings decay if never reinforced: a taught rule that stays relevant gets
# re-taught (or its finding keeps recurring and the maintainer re-confirms),
# refreshing the TTL; a now-wrong rule ages out on its own. This bounds the
# blast radius of a stale rule in slice 1, which ships no delete command yet
# (the sibling PRACTICES/EXEMPLARS caches that ride the same prompt also expire).
# The row outlives the rule on purpose: `cave_drawings.EXPIRY_DAYS` stops it
# firing at read time, and the TTL purges it once nobody re-affirmed it.
_LEARNING_TTL_DAYS = 180


def put_learning(
    *,
    repo: str,
    text: str,
    scope_path: str = "",
    source_pr: int = 0,
    source_comment_id: int = 0,
    author: str = "",
    created_at: str = "",
    approval_delay_seconds: int = 0,
    active: bool | None = None,
    reason: str = "",
    finding_class: str = "",
    finding_category: str = "",
) -> None:
    """Upsert one durable learning under LEARN#<repo>. Keyed by the rule
    text's content digest. A re-teach of the same text REFRESHES the mutable
    metadata (scope, source, author), the TTL, and `reinforced_at`, but
    PRESERVES the original created_at and usage counters. Listing orders by
    reinforced_at, so a re-taught old rule moves back into the prompt window
    (matching the 'remembered' ack) while first-taught provenance survives.

    `approval_delay_seconds` (org-configurable, default 0) is how long a
    newly-taught learning stays pending before becoming active. Zero =
    active immediately. When `active` is not given it is derived:
    active iff `approval_delay_seconds <= 0`. A pending learning is stored
    but not returned by `list_learnings` until its delay has elapsed."""
    rule = text.strip()
    if not (repo and rule):
        return
    now = _normalize_utc_iso(created_at)
    ttl = int(datetime.now(timezone.utc).timestamp() + _LEARNING_TTL_DAYS * 86400)
    delay = int(approval_delay_seconds)
    is_active = (delay <= 0) if active is None else bool(active)
    activated_at = now if is_active else ""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                -- take the NEW row's fields (incl. a fresh reinforced_at), but
                -- keep the ORIGINAL created_at + usage counters. Refreshes the
                -- TTL (use-it-or-lose-it) and lets a narrowed scope win.
                SET ttl = %(ttl)s,
                    data = EXCLUDED.data || jsonb_build_object(
                        'created_at', grug_kv.data->'created_at',
                        'usage_count', grug_kv.data->'usage_count',
                        'last_used_at', grug_kv.data->'last_used_at'
                    )
                    -- #1203: an operator's lifecycle decision (disabled,
                    -- pending, superseded), its history and its links are
                    -- never undone by the same reply being mined again.
                    || jsonb_strip_nulls(jsonb_build_object(
                        'status', grug_kv.data->'status',
                        'history', grug_kv.data->'history',
                        'version', grug_kv.data->'version',
                        'supersedes', grug_kv.data->'supersedes',
                        'superseded_by', grug_kv.data->'superseded_by',
                        'conflicts_with', grug_kv.data->'conflicts_with',
                        'approved_by', grug_kv.data->'approved_by',
                        'approved_at', grug_kv.data->'approved_at',
                        'last_used_review', grug_kv.data->'last_used_review'
                    ))
            """,
            {
                "pk": _learning_pk(repo),
                "sk": _learning_sk(_learning_digest(rule)),
                "ttl": ttl,
                "data": encode_attrs(
                    {
                        "text": rule,
                        "repo": repo,
                        "scope_path": scope_path,
                        "source_pr": int(source_pr),
                        "source_comment_id": int(source_comment_id),
                        "author": author,
                        "created_at": now,
                        "reinforced_at": now,
                        "reason": reason,
                        "finding_class": finding_class,
                        "finding_category": finding_category,
                        "active": is_active,
                        "approval_delay_seconds": delay,
                        "activated_at": activated_at,
                        "usage_count": 0,
                        "last_used_at": "",
                    }
                ),
            },
        )



def delete_learning(repo: str, digest: str) -> bool:
    """Delete one learning by (repo, text-digest). Returns True if a row
    was removed. Used by the /grug learnings delete command."""
    try:
        with get_pool().connection() as conn:
            cur = conn.execute(
                "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
                (_learning_pk(repo), _learning_sk(digest)),
            )
    except Exception as e:  # noqa: BLE001 - never crash the command path
        log.warning(
            "learning_delete_failed",
            extra={"repo": repo, "digest": digest, "kind": type(e).__name__},
        )
        return False
    return bool(cur.rowcount)


def _iso_ts_sql(key: str) -> str:
    """SQL expression parsing JSONB ISO-8601 timestamp `data->>key` as
    timestamptz (naive timestamps treated as UTC), or NULL if absent/invalid.
    Matches cave_drawings._last_affirmed and _delay_elapsed."""
    expr = f"data->>'{key}'"
    tz_re = (
        r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
        r"[T ][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?(Z|[+-][0-9]{2}:?[0-9]{2})$"
    )
    naive_re = (
        r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
        r"([T ][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?)?$"
    )
    return (
        f"CASE "
        f"WHEN {expr} ~* '{tz_re}' THEN ({expr})::timestamptz "
        f"WHEN {expr} ~* '{naive_re}' THEN ({expr})::timestamp AT TIME ZONE 'UTC' "
        f"ELSE NULL END"
    )


_LEARNING_CREATED_TS_SQL = _iso_ts_sql("created_at")
_LEARNING_LAST_AFFIRMED_SQL = (
    f"GREATEST({_LEARNING_CREATED_TS_SQL}, "
    f"{_iso_ts_sql('reinforced_at')}, "
    f"{_iso_ts_sql('approved_at')})"
)
_LEARNING_DELAY_SQL = (
    "CASE WHEN data->>'approval_delay_seconds' ~ '^-?[0-9]+$' "
    "THEN (data->>'approval_delay_seconds')::bigint ELSE 0 END"
)
# Mirrors cave_drawings._lifecycle_status and cave_drawings.effective_status.
# Uses exact 7776000 seconds (90 * 86400) so expiry matches Python timedelta(days=90)
# regardless of Postgres session TimeZone.
_LEARNING_LIFECYCLE_SQL = f"""
CASE
    WHEN data->>'status' IN ('active', 'pending', 'disabled', 'superseded', 'expired')
        THEN data->>'status'
    WHEN NOT (data ? 'active') OR data->'active' = 'true'::jsonb
        THEN 'active'
    WHEN ({_LEARNING_DELAY_SQL}) > 0
         AND ({_LEARNING_CREATED_TS_SQL}) IS NOT NULL
         AND EXTRACT(EPOCH FROM ({_LEARNING_CREATED_TS_SQL})) + ({_LEARNING_DELAY_SQL})
             <= EXTRACT(EPOCH FROM %(now)s::timestamptz)
        THEN 'active'
    ELSE 'pending'
END
""".strip()

_LEARNING_EFFECTIVE_STATUS_SQL = f"""
CASE
    WHEN ({_LEARNING_LIFECYCLE_SQL}) = 'active'
         AND (
             ({_LEARNING_LAST_AFFIRMED_SQL}) IS NULL
             OR %(now)s::timestamptz
                >= ({_LEARNING_LAST_AFFIRMED_SQL}) + INTERVAL '7776000 seconds'
         )
        THEN 'expired'
    ELSE ({_LEARNING_LIFECYCLE_SQL})
END
""".strip()

# Mirrors cave_drawings.matches_query using literal substring search (STRPOS)
# so LIKE wildcards (%, _, \) never alter match semantics.
_LEARNING_QUERY_SQL = """
STRPOS(
    LOWER(CONCAT_WS(
        ' ',
        COALESCE(data->>'text', ''),
        COALESCE(data->>'scope_path', ''),
        COALESCE(data->>'author', ''),
        COALESCE(data->>'repo', '')
    )),
    %(query)s
) > 0
""".strip()


def _query_learnings(
    *,
    where_scope: str,
    order_by: str,
    scope_params: dict[str, Any],
    limit: int | None,
    include_inactive: bool,
    status: str | None,
    query: str | None,
) -> list[Learning]:
    clauses: list[sql.Composable] = [sql.SQL(where_scope), sql.SQL(TTL_LIVE)]
    params: dict[str, Any] = {**scope_params}
    need_now = False
    if not include_inactive:
        clauses.append(
            sql.SQL("({status_sql}) = 'active'").format(
                status_sql=sql.SQL(_LEARNING_EFFECTIVE_STATUS_SQL)
            )
        )
        need_now = True
    if status:
        clauses.append(
            sql.SQL("({status_sql}) = %(status)s").format(
                status_sql=sql.SQL(_LEARNING_EFFECTIVE_STATUS_SQL)
            )
        )
        params["status"] = status
        need_now = True
    if need_now:
        params["now"] = datetime.now(timezone.utc)
    normalized_q = (query or "").strip().lower()
    if normalized_q:
        clauses.append(sql.SQL(_LEARNING_QUERY_SQL))
        params["query"] = normalized_q
    limit_clause = sql.SQL("")
    if limit is not None:
        limit_clause = sql.SQL("LIMIT %(limit)s")
        params["limit"] = max(0, int(limit))
    query_sql = sql.SQL(
        "SELECT pk, sk, data FROM grug_kv "
        "WHERE {where} "
        "ORDER BY {order} "
        "{limit}"
    ).format(
        where=sql.SQL(" AND ").join(clauses),
        order=sql.SQL(order_by),
        limit=limit_clause,
    )
    with get_pool().connection() as conn:
        rows = conn.execute(query_sql, params).fetchall()
    return [_decode_learning(pk, sk, data) for pk, sk, data in rows]


def list_learnings(
    repo: str,
    limit: int | None = None,
    *,
    include_inactive: bool = False,
    status: str | None = None,
    query: str | None = None,
) -> list[Learning]:
    """Every durable learning for a repo that is ACTIVE now, oldest first.
    Read at review time to steer Elder's prompt (ADR-0020). Empty list when
    none taught (or none yet active) yet. A learning taught with a positive
    org approval delay stays pending until `created_at + delay` has elapsed;
    read-time activation needs no background job.

    `include_inactive=True` returns every live row whatever its status
    (pending, disabled, superseded): the operator view and redelivery
    detection need the whole set (#1203). Optional `status`, `query`, and
    `limit` filters run in SQL.
    """
    return _query_learnings(
        where_scope="pk COLLATE \"C\" = %(pk)s AND sk LIKE 'LEARNING#%%'",
        order_by=(
            "COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE \"C\" ASC, "
            "sk COLLATE \"C\" ASC"
        ),
        scope_params={"pk": _learning_pk(repo)},
        limit=limit,
        include_inactive=include_inactive,
        status=status,
        query=query,
    )


def list_all_learnings(
    limit: int | None = None,
    *,
    include_inactive: bool = False,
    status: str | None = None,
    query: str | None = None,
) -> list[Learning]:
    """Every live learning across all repositories in one query, ordered by
    repo name then reinforced/created time and sort key. Optional `status`,
    `query`, and `limit` filters run in SQL."""
    return _query_learnings(
        where_scope="pk LIKE 'LEARN#%%' AND sk LIKE 'LEARNING#%%'",
        order_by=(
            "pk COLLATE \"C\" ASC, "
            "COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE \"C\" ASC, "
            "sk COLLATE \"C\" ASC"
        ),
        scope_params={},
        limit=limit,
        include_inactive=include_inactive,
        status=status,
        query=query,
    )


def _decode_learning(pk: str, sk: str, data: dict[str, Any]) -> Learning:
    """A learning row with its id (the SK digest) attached, so callers
    address it without recomputing the digest from the text."""
    item = decode_item(pk, sk, data)
    item["id"] = sk.split("#", 1)[1] if "#" in sk else ""
    return cast("Learning", item)


def get_learning_by_source_comment(
    repo: str,
    source_comment_id: int,
) -> Optional[Learning]:
    """The learning taught by a specific reply comment, or None. Lets an SQS
    redelivery detect that this reply was already classified-and-stored, so
    it skips the non-deterministic classifier instead of re-running it and
    possibly storing a second, differently-worded rule (LORE reliability)."""
    if not source_comment_id:
        return None
    # Every status: a reply whose learning is pending or disabled was still
    # already classified, and must not be classified again.
    with get_pool().connection() as conn:
        row = conn.execute(
            sql.SQL(
                "SELECT pk, sk, data FROM grug_kv "
                "WHERE pk = %s AND sk LIKE 'LEARNING#%%' "
                "AND data->>'source_comment_id' = %s "
                "AND {ttl} "
                "LIMIT 1"
            ).format(ttl=sql.SQL(TTL_LIVE)),
            (_learning_pk(repo), str(int(source_comment_id))),
        ).fetchone()
    if row is None:
        return None
    return _decode_learning(row[0], row[1], row[2])


# --- Cave Drawings: learnings lifecycle (#1203) -------------------------
# The operator control plane over the rows above. Every mutation runs in
# one transaction with the row locked (SELECT ... FOR UPDATE), appends an
# entry to the row's `history`, and never touches the usage counters. The
# decisions themselves (which transitions are legal, what an import may
# create, which rows reach a prompt) live in the pure `cave_drawings`
# module; this section only persists them.

# Fields a read adds that must never be written back into the jsonb.
_LEARNING_READ_ONLY = ("PK", "SK", "id")


class LearningImportConflict(RuntimeError):
    """An import collided with a learning that appeared after its dry run.
    The whole import was rolled back."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _learning_ttl() -> int:
    return int(datetime.now(timezone.utc).timestamp() + _LEARNING_TTL_DAYS * 86400)


def _learning_data(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _LEARNING_READ_ONLY}


def _lock_learning(conn: Any, repo: str, learning_id: str) -> Optional[Learning]:
    row = conn.execute(
        f"SELECT pk, sk, data FROM grug_kv WHERE pk = %s AND sk = %s AND {TTL_LIVE} "  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        "FOR UPDATE",
        (_learning_pk(repo), _learning_sk(learning_id)),
    ).fetchone()
    return _decode_learning(row[0], row[1], row[2]) if row else None


def _write_learning(conn: Any, repo: str, learning_id: str, row: Mapping[str, Any]) -> None:
    """Persist an operator's change. The TTL moves with it, so a rule
    re-affirmed late in its row's life is not purged inside its new 90 days."""
    conn.execute(
        "UPDATE grug_kv SET data = %s, ttl = %s WHERE pk = %s AND sk = %s",
        (
            encode_attrs(_learning_data(row)), _learning_ttl(),
            _learning_pk(repo), _learning_sk(learning_id),
        ),
    )


def _history_entry(action: str, actor: str, **extra: Any) -> dict[str, Any]:
    return {"at": _now_iso(), "action": action, "actor": actor, **extra}


def get_learning(repo: str, learning_id: str) -> Optional[Learning]:
    """One learning by id, or None (missing or TTL-expired)."""
    item = _get_item(_learning_pk(repo), _learning_sk(learning_id))
    if not item:
        return None
    item["id"] = learning_id
    return cast("Learning", item)


def get_learnings_by_ids(
    repo: str, learning_ids: Sequence[str],
) -> dict[str, Learning]:
    """Batch-fetch live learnings for `repo` by id in a single query.
    Missing or TTL-expired ids are omitted from the returned mapping."""
    unique_ids = list(dict.fromkeys(learning_ids))
    if not unique_ids:
        return {}
    sks = [_learning_sk(lid) for lid in unique_ids]
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE pk = %s AND sk = ANY(%s) AND {TTL_LIVE}
            """,  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
            (_learning_pk(repo), sks),
        ).fetchall()
    out: dict[str, Learning] = {}
    for pk, sk, data in rows:
        row = _decode_learning(pk, sk, data)
        out[str(row["id"])] = row
    return out


def list_learning_repos() -> list[str]:
    """Every repository that holds at least one live learning, sorted."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            sql.SQL(
                "SELECT DISTINCT pk FROM grug_kv "
                "WHERE pk LIKE 'LEARN#%' AND sk LIKE 'LEARNING#%' AND {ttl}"
            ).format(ttl=sql.SQL(TTL_LIVE)),
        ).fetchall()
    return sorted(pk.split("#", 1)[1] for (pk,) in rows)


def set_learning_status(
    repo: str, learning_id: str, status: str, *, actor: str,
) -> Learning:
    """Approve (-> active) or disable a learning. Approving a learning that
    is already active re-affirms it, which restarts its 90 days. A superseded
    learning is history: it cannot be switched back on (edit the successor).
    Raises LookupError when missing, ValueError on an illegal transition."""
    from cave_drawings import (
        STATUS_ACTIVE, STATUS_DISABLED, STATUS_SUPERSEDED, effective_status,
    )

    if status not in (STATUS_ACTIVE, STATUS_DISABLED):
        raise ValueError(f"status must be {STATUS_ACTIVE} or {STATUS_DISABLED}")
    with get_pool().connection() as conn, conn.transaction():
        row = _lock_learning(conn, repo, learning_id)
        if row is None:
            raise LookupError(learning_id)
        current = effective_status(cast("dict[str, Any]", row))
        if current == STATUS_SUPERSEDED:
            raise ValueError("a superseded learning cannot change status")
        if current == status == STATUS_DISABLED:
            return row
        out: dict[str, Any] = dict(row)
        out["status"] = status
        # Keep the approval-delay flag in step, so a reader of either field
        # sees the operator's decision.
        out["active"] = status == STATUS_ACTIVE
        action = "reaffirmed" if current == status else (
            "approved" if status == STATUS_ACTIVE else "disabled"
        )
        if status == STATUS_ACTIVE:
            out["approved_by"] = actor
            out["approved_at"] = out["activated_at"] = _now_iso()
        out["history"] = [
            *(row.get("history") or []),
            _history_entry(action, actor, previous_status=current),
        ]
        _write_learning(conn, repo, learning_id, out)
    return cast("Learning", out)


def _validated_edit_text(text: str | None, scope_path: str | None) -> str | None:
    """The stripped new text (None = unchanged). Raises ValueError on a
    scope or text that no learning may carry."""
    from cave_drawings import MAX_TEXT_CHARS, validate_scope_path

    reason = validate_scope_path(scope_path) if scope_path is not None else None
    if reason:
        raise ValueError(reason)
    new_text = text.strip() if text is not None else None
    if new_text is not None and not (0 < len(new_text) <= MAX_TEXT_CHARS):
        raise ValueError(f"text must be 1..{MAX_TEXT_CHARS} characters")
    return new_text


def _in_place_changes(
    row: Learning, scope_path: str | None, conflicts_with: list[str] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The row with its new scope and conflict links, and a record of what
    actually changed (for the history entry)."""
    changes: dict[str, Any] = {}
    out: dict[str, Any] = dict(row)
    if scope_path is not None and scope_path != row.get("scope_path", ""):
        changes["scope_path"] = {"from": row.get("scope_path", ""), "to": scope_path}
        out["scope_path"] = scope_path
    if conflicts_with is not None:
        links = sorted(set(conflicts_with))
        if links != sorted(row.get("conflicts_with") or []):
            changes["conflicts_with"] = links
        out["conflicts_with"] = links
    return out, changes


def _clear_expired_learning(conn: Any, repo: str, learning_id: str) -> None:
    """An expired row is gone as far as every read is concerned; delete it
    so it cannot block an insert under the same key."""
    conn.execute(
        f"DELETE FROM grug_kv WHERE pk = %s AND sk = %s AND NOT {TTL_LIVE}",  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        (_learning_pk(repo), _learning_sk(learning_id)),
    )


def _supersede_learning(
    conn: Any, repo: str, row: Learning, edited: dict[str, Any],
    *, new_text: str, actor: str, changes: dict[str, Any],
) -> dict[str, Any]:
    """Insert the successor of `row` carrying `new_text`, and retire `row`
    as superseded. Both rows keep the full history."""
    from cave_drawings import (
        STATUS_ACTIVE, STATUS_EXPIRED, STATUS_SUPERSEDED, effective_status,
        learning_id as _lid,
    )

    old_id = str(row.get("id", ""))
    new_id = _lid(new_text)
    if _lock_learning(conn, repo, new_id) is not None:
        raise ValueError("a learning with that text already exists")
    history = list(row.get("history") or [])
    prior = effective_status(cast("dict[str, Any]", row))
    successor: dict[str, Any] = {
        **_learning_data(edited),
        "text": new_text,
        # The successor keeps the predecessor's state: editing a pending
        # rule does not approve it, editing a disabled one does not switch
        # it back on. An edit is a human affirmation, so an expired rule
        # comes back: `expired` is derived and is never stored.
        "status": STATUS_ACTIVE if prior == STATUS_EXPIRED else prior,
        "version": int(row.get("version") or 1) + 1,
        "supersedes": old_id,
        "reinforced_at": _now_iso(),
        "usage_count": 0,
        "last_used_at": "",
        "last_used_review": "",
        "history": [*history, _history_entry(
            "edited", actor, previous_id=old_id,
            previous_text=row.get("text", ""), changes=changes,
        )],
    }
    successor.pop("superseded_by", None)
    _clear_expired_learning(conn, repo, new_id)
    conn.execute(
        "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
        (_learning_pk(repo), _learning_sk(new_id), encode_attrs(successor), _learning_ttl()),
    )
    retired: dict[str, Any] = {
        **row,
        "status": STATUS_SUPERSEDED,
        "superseded_by": new_id,
        "history": [*history, _history_entry("superseded", actor, superseded_by=new_id)],
    }
    _write_learning(conn, repo, old_id, retired)
    return {**successor, "id": new_id}


def edit_learning(
    repo: str,
    learning_id: str,
    *,
    actor: str,
    text: str | None = None,
    scope_path: str | None = None,
    conflicts_with: list[str] | None = None,
) -> Learning:
    """Edit a learning. Scope and conflict links change in place. A new
    TEXT is a new rule with a new id: the successor row is created with
    `supersedes`, a bumped version and the full history, and the old row
    becomes `superseded` (kept, never injected). One transaction.
    Raises LookupError when missing, ValueError on invalid input."""
    from cave_drawings import STATUS_SUPERSEDED, effective_status

    new_text = _validated_edit_text(text, scope_path)
    with get_pool().connection() as conn, conn.transaction():
        row = _lock_learning(conn, repo, learning_id)
        if row is None:
            raise LookupError(learning_id)
        if effective_status(cast("dict[str, Any]", row)) == STATUS_SUPERSEDED:
            raise ValueError("a superseded learning is history; edit its successor")
        for other in conflicts_with or []:
            if other == learning_id or _lock_learning(conn, repo, other) is None:
                raise ValueError(f"conflicts_with names an unknown learning {other!r}")
        out, changes = _in_place_changes(row, scope_path, conflicts_with)
        if new_text is not None and new_text != row.get("text"):
            return cast("Learning", _supersede_learning(
                conn, repo, row, out, new_text=new_text, actor=actor, changes=changes,
            ))
        if changes:
            out["history"] = [
                *(row.get("history") or []), _history_entry("edited", actor, changes=changes),
            ]
            out["reinforced_at"] = _now_iso()  # an edit is a human affirmation
            _write_learning(conn, repo, learning_id, out)
    return cast("Learning", out)


def import_learnings(
    repo: str, learnings: list[dict[str, Any]], *, actor: str,
) -> list[str]:
    """Apply the `to_create` rows of a clean import plan, all or nothing.
    Every row lands `pending`: nothing an import brings reaches a review
    until an operator approves it. A row that collides with a learning
    created since the dry run aborts the whole import
    (LearningImportConflict) and nothing is written."""
    import psycopg

    from cave_drawings import STATUS_PENDING, learning_id as _lid

    ids: list[str] = []
    now = _now_iso()
    try:
        with get_pool().connection() as conn, conn.transaction():
            for item in learnings:
                text = str(item.get("text", "")).strip()
                lid = _lid(text)
                pk, sk = _learning_pk(repo), _learning_sk(lid)
                _clear_expired_learning(conn, repo, lid)
                data: dict[str, Any] = {
                    "text": text,
                    "repo": repo,
                    "scope_path": str(item.get("scope_path", "") or ""),
                    "source_pr": int(item.get("source_pr") or 0),
                    "source_comment_id": int(item.get("source_comment_id") or 0),
                    "author": str(item.get("author", "") or ""),
                    "created_at": _normalize_utc_iso(str(item.get("created_at", "") or "")),
                    "reinforced_at": now,
                    "usage_count": 0,
                    "last_used_at": "",
                    "reason": str(item.get("reason", "") or ""),
                    "finding_class": str(item.get("finding_class", "") or ""),
                    "finding_category": str(item.get("finding_category", "") or ""),
                    "status": STATUS_PENDING,
                    "active": False,
                    "version": 1,
                    "history": [_history_entry("imported", actor)],
                }
                for field in ("supersedes", "conflicts_with", "source_prs"):
                    if item.get(field):
                        data[field] = item[field]
                conn.execute(
                    "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
                    (pk, sk, encode_attrs(data), _learning_ttl()),
                )
                ids.append(lid)
    except psycopg.errors.UniqueViolation as e:
        raise LearningImportConflict(str(e).splitlines()[0]) from e
    return ids


def put_rule_proposals(proposals: list[Any], *, actor: str = "outcome-proposer") -> list[str]:
    """Persist outcome-proposed rules (#1757) as pending Cave Drawings rows.

    Each row is keyed by `learning_id` of its rule text and written with
    `ON CONFLICT DO NOTHING`, so a rerun over the same outcomes adds no second
    row and never overwrites a decision an operator already made. A pending
    row never reaches a review prompt (`select_for_prompt` selects active
    rows only), so an outcome alone cannot quiet Elder.

    Returns the ids written or already present, in input order.
    """
    from cave_drawings import STATUS_PENDING, learning_id as _lid

    now = _now_iso()
    ids: list[str] = []
    for proposal in proposals:
        data: dict[str, Any] = dict(proposal.as_learning(now=now))
        text = str(data.get("text") or "").strip()
        repo = str(data.get("repo") or "").strip()
        if not (text and repo):
            continue
        lid = _lid(text)
        data.update({
            "text": text,
            "repo": repo,
            "status": STATUS_PENDING,
            "active": False,
            "history": [_history_entry("proposed", actor)],
        })
        with get_pool().connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (pk, sk) DO NOTHING",
                (_learning_pk(repo), _learning_sk(lid), encode_attrs(data), _learning_ttl()),
            )
        ids.append(lid)
    return ids


def _decline_outcome_pk(repo: str) -> str:
    return f"OUTCOME#{repo}"


def put_decline_outcome(repo: str, comment_id: int, outcome: Mapping[str, Any]) -> None:
    """Keep one reasoned-decline outcome (#1757), keyed by the reply comment.

    `ON CONFLICT DO NOTHING`, so a redelivered reply stores nothing twice."""
    if not (repo and comment_id):
        return
    with get_pool().connection() as conn, conn.transaction():
        conn.execute(
            "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (pk, sk) DO NOTHING",
            (
                _decline_outcome_pk(repo), f"DECLINE#{int(comment_id)}",
                encode_attrs(dict(outcome)), _learning_ttl(),
            ),
        )


# One literal, nothing interpolated: the live-row predicate is spelled out
# as pg_base.TTL_LIVE has it, and a test holds the two equal (#1757).
_DECLINE_OUTCOMES_SQL = """
    SELECT pk, sk, data FROM grug_kv
    WHERE pk = %s AND sk LIKE 'DECLINE#%%'
      AND (ttl IS NULL OR ttl > EXTRACT(EPOCH FROM now()))
    ORDER BY sk COLLATE "C" ASC
"""


def list_decline_outcomes(repo: str) -> list[dict[str, Any]]:
    """Every live decline outcome kept for a repo, oldest key first."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            _DECLINE_OUTCOMES_SQL,
            (_decline_outcome_pk(repo),),
        ).fetchall()
    return [dict(decode_item(pk, sk, data)) for pk, sk, data in rows]


def _learning_fired_pk(repo: str) -> str:
    return f"LEARNFIRED#{repo}"


def _learning_fired_sk(review_key: str) -> str:
    return f"REVIEW#{review_key}"


def get_review_fired_learnings(repo: str, review_key: str) -> list[str]:
    """The sorted ids of every learned rule supplied to one review (PR number
    and head sha), [] when none fired. Outlives a rule deleted since."""
    item = _get_item(_learning_fired_pk(repo), _learning_fired_sk(review_key))
    return sorted(str(i) for i in (item or {}).get("rule_ids") or [])


def record_learning_usage(
    repo: str, learning_ids: list[str], *, review_key: str,
) -> int:
    """Count one use of each learning actually supplied to a review.
    Idempotent per `review_key` (PR number and head sha): the several prompt
    builds of one review (chunks, the judge, a backend fallback) count once.
    Also records the rule ids on the review itself (#1571), since a later
    prompt of that review can supply rules the first one did not. Returns how
    many rows were incremented."""
    if not (repo and learning_ids and review_key):
        return 0
    with get_pool().connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE SET data = jsonb_set(
                grug_kv.data, '{rule_ids}', (
                    SELECT jsonb_agg(DISTINCT rule_id)
                    FROM jsonb_array_elements_text(
                        (grug_kv.data->'rule_ids') || (EXCLUDED.data->'rule_ids')
                    ) AS rule_id
                ))
            """,
            {
                "pk": _learning_fired_pk(repo),
                "sk": _learning_fired_sk(review_key),
                "data": encode_attrs({"rule_ids": sorted(set(learning_ids)), "at": _now_iso()}),
                "ttl": _learning_ttl(),
            },
        )
        cur = conn.execute(
            f"""
            UPDATE grug_kv
            SET data = data || jsonb_build_object(
                'usage_count', COALESCE((data->>'usage_count')::int, 0) + 1,
                'last_used_at', %(now)s::text,
                'last_used_review', %(key)s::text
            )
            WHERE pk = %(pk)s AND sk = ANY(%(sks)s) AND {TTL_LIVE}
              AND COALESCE(data->>'last_used_review', '') <> %(key)s
            """,  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
            {
                "now": _now_iso(),
                "key": review_key,
                "pk": _learning_pk(repo),
                "sks": [_learning_sk(i) for i in learning_ids],
            },
        )
        return cur.rowcount or 0


def get_comment_record(
    install_id: int,
    comment_id: int | str,
) -> Optional[CommentRecord]:
    """The stored CommentRecord for one of grug's own finding comments, or
    None. Used to join a maintainer's inline REPLY (via in_reply_to_id) back
    to the finding it answers - the same identity the reaction poller uses,
    but keyed to a single comment instead of scanning the whole install."""
    item = _get_item(_inst_pk(install_id), _comment_record_sk(comment_id))
    return cast("Optional[CommentRecord]", item) if item else None


_DELIVERY_CLAIM_TTL_HOURS = 24


def _delivery_pk(delivery_id: str) -> str:
    return f"DELIVERY#{delivery_id}"


def claim_delivery(delivery_id: str, *, ttl_seconds: int = _DELIVERY_CLAIM_TTL_HOURS * 3600) -> bool:
    """Win-once idempotency claim. True = this caller won; False = the
    delivery was already claimed (redelivery / async retry -> SKIP).

    Atomic single statement. The ON CONFLICT UPDATE arm takes over a row
    ONLY when its claim has TTL-expired - DDB's TTL machinery would have
    deleted such a row, so an expired claim must read as free here too.
    Fails OPEN on empty delivery_id (same reasoning as the DDB adapter:
    a possible double-review beats a silently-skipped one). Any other
    database error propagates - callers degrade explicitly, we never
    swallow into a false 'claimed'. `ttl_seconds` is how long the claim holds.
    """
    if not delivery_id:
        return True
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp() + ttl_seconds)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, 'META', %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _delivery_pk(delivery_id),
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def release_delivery(delivery_id: str) -> None:
    """Give a `claim_delivery` claim back, for a caller whose claimed write
    did not land. Raises on a database error."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_delivery_pk(delivery_id), "META"),
        )


_PULSE_NUDGE_TTL_DAYS = 7


_DEP_WATCH_TTL_DAYS = 7


def claim_dep_watch_report(install_id: int, repo: str) -> bool:
    """Win-once weekly claim for a Guard dependency quarantine report
    (#491) - same shape as claim_pulse_nudge."""
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp() + _DEP_WATCH_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": f"DEPWATCH#{repo}",
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def release_dep_watch_report(install_id: int, repo: str) -> None:
    """Release a dep-watch claim whose report WRITE definitively failed
    (codex PR #492) - the claim must represent a FILED report, not an
    attempt. Best-effort."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), f"DEPWATCH#{repo}"),
        )


def _list_flag_enabled_repos(install_id: int, flag: str) -> list[dict[str, Any]]:
    """Repo rows with `flag`=true - the shared store-driven targeting
    pattern used by Pulse/dep_watch/reopen_watch (FLINT DRY finding,
    PR #744: list_dep_watch_repos and list_reopen_watch_repos were
    identical except for the flag column name)."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT sk, data FROM grug_kv
            WHERE pk = %s AND sk LIKE 'REPO#%%'
              AND data->>%s = 'true' AND {TTL_LIVE}
            """,
            (_inst_pk(install_id), flag),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for sk, data in rows:
        _, sep, id_str = sk.partition("#")
        try:
            rid = int(id_str)
        except (TypeError, ValueError):
            continue
        full = (data or {}).get("repo_full_name", "")
        if sep and full:
            out.append({"id": rid, "full_name": full})
    return out


def list_dep_watch_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with dep_watch_enabled=true (#491) - the Pulse
    store-driven targeting pattern."""
    return _list_flag_enabled_repos(install_id, "dep_watch_enabled")


def list_reopen_watch_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with reopen_watch_enabled=true (grug#730 audit finding) -
    same store-driven targeting pattern as dep_watch/pulse."""
    return _list_flag_enabled_repos(install_id, "reopen_watch_enabled")


def list_check_run_reconcile_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with check_run_reconcile_enabled=true (grug#947) - same
    store-driven targeting pattern as dep_watch/pulse/reopen_watch."""
    return _list_flag_enabled_repos(install_id, "check_run_reconcile_enabled")


def list_hygiene_watch_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with guard_hygiene_watch_enabled=true (#655) - same
    store-driven targeting pattern as dep_watch/pulse."""
    return _list_flag_enabled_repos(install_id, "guard_hygiene_watch_enabled")


_ENFORCEMENT_CHECKS_TTL_DAYS = 30
_HYGIENE_WATCH_TTL_DAYS = 7


def claim_budget_alert(install_id: int, reset_epoch: int) -> bool:
    """Win-once claim for the low-budget alert of one rate-limit window. The
    window's reset time is its name, so the next window claims afresh."""
    pg_base.maybe_purge_expired()
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO NOTHING
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": f"BUDGETALERT#{int(reset_epoch)}",
                "data": Jsonb({}),
                "ttl": int(reset_epoch) + 3600,
            },
        ).fetchone()
    return row is not None


def claim_operator_alert(key: str, ttl_seconds: int) -> bool:
    """Win-once claim for one operator alert issue (grug#818). `key` names
    the alert and its window (for example a backend and a UTC day), so a
    later window claims afresh. Not per install: the alert is about Grug
    itself, not about a customer."""
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp()) + int(ttl_seconds)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": "OPALERT",
                "sk": f"OPALERT#{key}",
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def release_operator_alert(key: str) -> None:
    """Drop an operator-alert claim whose issue write definitely failed, so
    the next occurrence retries. Best-effort."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            ("OPALERT", f"OPALERT#{key}"),
        )


def note_backend_failure_streak(
    backend: str, *, now: float, min_answers: int, min_seconds: float,
) -> dict[str, Any]:
    """Count one unusable answer from `backend` across every pod; returns the
    streak as `{"since", "count", "alerted"}` (grug#2301).

    `alerted` turns true with the answer that makes the streak long enough
    (`min_answers` over `min_seconds`) and then stays true through a recovery,
    until `clear_backend_alert` says the issue is closed. One statement, so
    two pods counting at once lose nothing. The row has no ttl: there is one
    per backend, and an expired one would leave its issue open for good."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data)
            VALUES (%(pk)s, %(sk)s,
                    jsonb_build_object('since', %(now)s::float8, 'count', 1, 'alerted', false))
            ON CONFLICT (pk, sk) DO UPDATE SET
                data = CASE
                    WHEN (grug_kv.data->>'count')::int = 0 THEN
                        EXCLUDED.data || jsonb_build_object('alerted', grug_kv.data->'alerted')
                    ELSE jsonb_build_object(
                        'since', grug_kv.data->'since',
                        'count', (grug_kv.data->>'count')::int + 1,
                        'alerted', (grug_kv.data->>'alerted')::boolean OR (
                            (grug_kv.data->>'count')::int + 1 >= %(min_answers)s
                            AND %(now)s::float8 - (grug_kv.data->>'since')::float8
                                >= %(min_seconds)s::float8))
                    END
            RETURNING data
            """,
            {
                "pk": "OPALERT", "sk": f"OPSTREAK#{backend}", "now": now,
                "min_answers": min_answers, "min_seconds": min_seconds,
            },
        ).fetchone()
    return dict(row[0])


def end_backend_failure_streak(backend: str) -> bool:
    """`backend` answered: end its streak. True when the streak had raised an
    alert whose issue still has to be closed."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE grug_kv SET data = data || jsonb_build_object('count', 0)
            WHERE pk = %s AND sk = %s
            RETURNING (data->>'alerted')::boolean
            """,
            ("OPALERT", f"OPSTREAK#{backend}"),
        ).fetchone()
    return bool(row and row[0])


def backend_streak_is_over(backend: str) -> bool:
    """True when `backend` has answered since its last unusable answer: its
    count is back to zero, or its row is gone because the close finished."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            SELECT (data->>'count')::int FROM grug_kv
            WHERE pk = %s AND sk = %s
            """,
            ("OPALERT", f"OPSTREAK#{backend}"),
        ).fetchone()
    return row is None or row[0] == 0


def clear_backend_alert(backend: str) -> None:
    """The alert issue is closed: forget it, unless a new streak has begun."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            DELETE FROM grug_kv
            WHERE pk = %s AND sk = %s AND (data->>'count')::int = 0
            """,
            ("OPALERT", f"OPSTREAK#{backend}"),
        )


def get_enforcement_checks(install_id: int) -> dict[str, float]:
    """Repo id to the epoch second of its last good enforcement check."""
    item = _get_item(_inst_pk(install_id), "ENFORCEMENTCHECKS") or {}
    return {str(k): float(v) for k, v in (item.get("checks") or {}).items()}


def put_enforcement_checks(install_id: int, checks: Mapping[str, float]) -> None:
    ttl = int(datetime.now(timezone.utc).timestamp() + _ENFORCEMENT_CHECKS_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": "ENFORCEMENTCHECKS",
                "data": encode_attrs({"checks": dict(checks)}),
                "ttl": ttl,
            },
        )


def claim_hygiene_watch_report(install_id: int, repo: str) -> bool:
    """Win-once weekly claim for a Guard hygiene quarantine report (#655) -
    same shape as claim_dep_watch_report. A separate `sk` namespace so the
    two weekly reports never contend for one claim."""
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp() + _HYGIENE_WATCH_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": f"HYGIENEWATCH#{repo}",
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def release_hygiene_watch_report(install_id: int, repo: str) -> None:
    """Release a hygiene-watch claim whose report WRITE definitively failed -
    the claim must represent a FILED report, not an attempt. Best-effort."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), f"HYGIENEWATCH#{repo}"),
        )


def claim_pulse_nudge(install_id: int, repo: str, pr_number: int) -> bool:
    """Win-once claim for a Pulse stuck-PR nudge (#472): True = nudge now;
    False = a nudge inside the TTL window already happened (or a
    concurrent poller run won). Same atomic upsert-if-expired shape as
    claim_delivery. Best-effort caller: any DB error propagates."""
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp() + _PULSE_NUDGE_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": f"PULSE#{repo}#{pr_number}",
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def list_pulse_enabled_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with pulse_enabled=true for an install (codex PR #489):
    Pulse targets CONFIGURED repos from the store instead of paginating
    /installation/repositories - an enabled repo can never be starved by
    a discovery-page prefix, and idle ticks cost zero GitHub calls.
    Returns [{"id": repo_id, "full_name": ...}] (the run_pulse shape)."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT sk, data FROM grug_kv
            WHERE pk = %s AND sk LIKE 'REPO#%%'
              AND data->>'pulse_enabled' = 'true' AND {TTL_LIVE}
            """,
            (_inst_pk(install_id),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for sk, data in rows:
        _, sep, id_str = sk.partition("#")
        try:
            rid = int(id_str)
        except (TypeError, ValueError):
            continue
        full = (data or {}).get("repo_full_name", "")
        if sep and full:
            out.append({"id": rid, "full_name": full})
    return out


def list_comment_nudge_repos(install_id: int) -> list[dict[str, Any]]:
    """Repo rows with pulse_comment_nudge_enabled=true (#656): mirrors
    list_pulse_enabled_repos - store-driven targeting so an enabled repo can
    never be starved by a discovery-page prefix. Returns [{"id", "full_name"}]."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT sk, data FROM grug_kv
            WHERE pk = %s AND sk LIKE 'REPO#%%'
              AND data->>'pulse_comment_nudge_enabled' = 'true'
              AND (ttl IS NULL OR ttl > EXTRACT(EPOCH FROM now()))
            """,
            (_inst_pk(install_id),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for sk, data in rows:
        _, sep, id_str = sk.partition("#")
        try:
            rid = int(id_str)
        except (TypeError, ValueError):
            continue
        full = (data or {}).get("repo_full_name", "")
        if sep and full:
            out.append({"id": rid, "full_name": full})
    return out


_STALE_NEUTRAL_REQUEUE_TTL_DAYS = 30


def claim_stale_neutral_requeue(install_id: int, repo: str, head_sha: str) -> bool:
    """Win-once claim for the check-run reconciler's stale-NEUTRAL Elder
    re-queue (grug#1872): True = re-queue this head now; False = this head
    was already re-queued. Held per head, not per check-run id: the
    re-queued review posts a NEW run, and a blocking-mode Elder that
    concludes NEUTRAL on purpose would otherwise be re-queued every tick.
    A new push is a new head and gets its own single chance. Same atomic
    upsert-if-expired shape as claim_pulse_nudge; DB errors propagate."""
    pg_base.maybe_purge_expired()
    ttl = int(
        datetime.now(timezone.utc).timestamp() + _STALE_NEUTRAL_REQUEUE_TTL_DAYS * 86400
    )
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _inst_pk(install_id),
                "sk": f"STALENEUTRAL#{repo}#{head_sha}",
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def release_stale_neutral_requeue(install_id: int, repo: str, head_sha: str) -> None:
    """Release a stale-NEUTRAL claim whose rerun-queue send failed, so the
    claim stands for a QUEUED re-review, not an attempt, and the next
    poller tick retries."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), f"STALENEUTRAL#{repo}#{head_sha}"),
        )


def release_pulse_nudge(install_id: int, repo: str, pr_number: int) -> None:
    """Release a pulse-nudge claim whose COMMENT POST failed (codex PR
    #489): the claim must represent a COMPLETED nudge, not an attempt -
    otherwise a transient GitHub failure silently burns the weekly slot
    for exactly the stale PR Pulse exists to recover. Best-effort."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (_inst_pk(install_id), f"PULSE#{repo}#{pr_number}"),
        )


_REVIEW_CLAIM_TTL_DAYS = 30
ReviewClaimStatus = Literal["acquired", "completed", "busy"]


def _review_pk(
    install_id: int, repo: str, pr_number: int, persona: str, head_sha: str
) -> str:
    return f"REVIEW#{install_id}:{repo}:{pr_number}:{persona}:{head_sha}"


def claim_review(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
) -> bool:
    """Win-once idempotency claim keyed on one exact review input (#397).

    ``head_sha`` is the historical API name; callers pass the canonical
    snapshot identity covering base, head, title, and body. True means this
    caller won and should review; False means that exact snapshot was already
    claimed. This remains distinct from the per-webhook ``claim_delivery``.

    Atomic single statement with the SAME TTL-takeover semantics as
    claim_delivery (an expired claim reads as free). Fails OPEN on a missing
    identity (a possible double-review beats a silently-skipped one). The
    claim is on ATTEMPT, not completion: an `errored` review heals via the
    rerun queue (#305/#418) and an explicit `/rerun` (#87) both re-run
    through `dispatch_code_review` DIRECTLY, bypassing this webhook-path gate,
    so neither idempotency layer wedges a legitimate re-review. Any other
    database error propagates - run_elder_job's fail-open catch runs the
    review anyway, never swallowing into a false 'claimed'."""
    if not head_sha:
        return True
    pg_base.maybe_purge_expired()
    ttl = int(datetime.now(timezone.utc).timestamp() + _REVIEW_CLAIM_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, 'META', %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE grug_kv.ttl IS NOT NULL
                  AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
            RETURNING pk
            """,
            {
                "pk": _review_pk(install_id, repo, pr_number, persona, head_sha),
                "data": Jsonb({"ttl": ttl}),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def acquire_review_claim(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
    owner_token: str,
    lease_seconds: int,
) -> ReviewClaimStatus:
    """Acquire a recoverable lease for one durable review attempt.

    Unlike ``claim_review``, this separates an in-flight attempt from a
    completed review. If a worker dies before it can release its claim, a later
    SQS delivery can atomically take over after the lease expires. Existing
    rows created by ``claim_review`` have no state marker and are treated as
    completed, preserving same-snapshot deduplication across deployments.
    """
    if not head_sha:
        return "acquired"
    if not owner_token:
        raise ValueError("owner_token must be non-empty")
    lease_seconds = max(1, int(lease_seconds))
    pg_base.maybe_purge_expired()
    now = int(datetime.now(timezone.utc).timestamp())
    lease_expires_at = now + lease_seconds
    row_ttl = now + _REVIEW_CLAIM_TTL_DAYS * 86400
    pk = _review_pk(install_id, repo, pr_number, persona, head_sha)
    in_progress = {
        "review_claim_state": "in_progress",
        "review_claim_owner": owner_token,
        "lease_expires_at": lease_expires_at,
        # Storage retention is deliberately longer than the ownership lease.
        # Otherwise the generic TTL purge can delete a live claim between
        # heartbeats. Takeover keys on lease_expires_at below.
        "ttl": row_ttl,
    }
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, 'META', %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO UPDATE
                SET data = %(data)s, ttl = %(ttl)s
                WHERE (
                    grug_kv.data->>'review_claim_state' = 'in_progress'
                    AND COALESCE(
                        NULLIF(grug_kv.data->>'lease_expires_at', '')::bigint, 0
                    ) <= EXTRACT(EPOCH FROM now())
                ) OR (
                    grug_kv.ttl IS NOT NULL
                    AND grug_kv.ttl <= EXTRACT(EPOCH FROM now())
                )
            RETURNING pk
            """,
            {
                "pk": pk,
                "data": Jsonb(in_progress),
                "ttl": row_ttl,
            },
        ).fetchone()
        if row is not None:
            return "acquired"
        existing = conn.execute(
            "SELECT data->>'review_claim_state' FROM grug_kv "
            "WHERE pk = %s AND sk = 'META'",
            (pk,),
        ).fetchone()
    # A legacy claim or an explicit completed marker both mean that this
    # snapshot already finished. A concurrently released row returns busy so
    # the queue retries instead of incorrectly acknowledging the message.
    if existing is not None and existing[0] in {None, "completed"}:
        return "completed"
    return "busy"


def review_claim_remaining_seconds(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
) -> int:
    """Seconds until a busy claim can be taken over, by the DATABASE's clock,
    the one ``acquire_review_claim`` compares the expiry with. 0 when the claim
    is gone, completed or expired."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            SELECT CEIL(
                COALESCE(NULLIF(data->>'lease_expires_at', '')::bigint, 0)
                - EXTRACT(EPOCH FROM now())
            )::bigint
            FROM grug_kv
            WHERE pk = %s AND sk = 'META'
              AND data->>'review_claim_state' = 'in_progress'
            """,
            (_review_pk(install_id, repo, pr_number, persona, head_sha),),
        ).fetchone()
    return max(0, int(row[0])) if row is not None else 0


def complete_review_claim(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
    owner_token: str,
) -> bool:
    """Convert an owned in-flight lease into a 30-day completed claim."""
    if not head_sha:
        return True
    if not owner_token:
        raise ValueError("owner_token must be non-empty")
    ttl = int(datetime.now(timezone.utc).timestamp() + _REVIEW_CLAIM_TTL_DAYS * 86400)
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE grug_kv
            SET data = %(data)s, ttl = %(ttl)s
            WHERE pk = %(pk)s AND sk = 'META'
              AND data->>'review_claim_state' = 'in_progress'
              AND data->>'review_claim_owner' = %(owner)s
            RETURNING pk
            """,
            {
                "pk": _review_pk(
                    install_id,
                    repo,
                    pr_number,
                    persona,
                    head_sha,
                ),
                "owner": owner_token,
                "data": Jsonb(
                    {
                        "review_claim_state": "completed",
                        "ttl": ttl,
                    }
                ),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def renew_review_claim(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
    owner_token: str,
    lease_seconds: int,
) -> bool:
    """Extend one owned in-flight lease without changing its identity."""
    if not head_sha:
        return True
    if not owner_token:
        raise ValueError("owner_token must be non-empty")
    lease_seconds = max(1, int(lease_seconds))
    now = int(datetime.now(timezone.utc).timestamp())
    lease_expires_at = now + lease_seconds
    row_ttl = now + _REVIEW_CLAIM_TTL_DAYS * 86400
    lease_data = {
        "lease_expires_at": lease_expires_at,
        "ttl": row_ttl,
    }
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE grug_kv
            SET data = data || %(lease_data)s, ttl = %(ttl)s
            WHERE pk = %(pk)s AND sk = 'META'
              AND data->>'review_claim_state' = 'in_progress'
              AND data->>'review_claim_owner' = %(owner)s
            RETURNING pk
            """,
            {
                "pk": _review_pk(
                    install_id,
                    repo,
                    pr_number,
                    persona,
                    head_sha,
                ),
                "owner": owner_token,
                "lease_data": Jsonb(lease_data),
                "ttl": row_ttl,
            },
        ).fetchone()
    return row is not None


def release_review_claim(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    head_sha: str,
    owner_token: str | None = None,
) -> bool:
    """Release one exact review-input claim.

    Durable review workers call this only when the claimed attempt did not
    complete: the snapshot became stale, dispatch raised, or publication
    failed. A later SQS delivery can then claim the same snapshot and finish
    the review. Successful reviews retain the claim and continue to deduplicate
    same-snapshot webhook events for the normal 30-day TTL. When
    ``owner_token`` is provided, deletion is conditional on ownership so a
    slow worker cannot delete a lease that a newer worker took over.
    """
    if not head_sha:
        return True
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            DELETE FROM grug_kv
            WHERE pk = %(pk)s AND sk = 'META'
              AND (CAST(%(owner)s AS text) IS NULL
                   OR data->>'review_claim_owner' = %(owner)s)
            RETURNING pk
            """,
            {
                "pk": _review_pk(
                    install_id,
                    repo,
                    pr_number,
                    persona,
                    head_sha,
                ),
                "owner": owner_token,
            },
        ).fetchone()
    return row is not None


def _decode_comment_record_rows(rows: list[tuple[Any, ...]]) -> list[CommentRecord]:
    out: list[CommentRecord] = []
    for pk, sk, data in rows:
        item = decode_item(pk, sk, data)
        record: CommentRecord = {
            "comment_id": int(item["comment_id"]),
            "repo": item["repo"],
            "pr_number": int(item["pr_number"]),
            "review_span_context": item.get("review_span_context"),
            "finding_tags": item.get("finding_tags", {}),
            "last_verdict": item.get("last_verdict"),
        }
        if item.get("finding_origins"):
            record["finding_origins"] = item["finding_origins"]
        if item.get("finding_text"):
            record["finding_text"] = str(item["finding_text"])
        if item.get("head_sha"):
            record["head_sha"] = str(item["head_sha"])
        if item.get("author_login"):
            record["author_login"] = str(item["author_login"])
        if item.get("trust_reactors"):
            record["trust_reactors"] = True
        if isinstance(item.get("ttl"), (int, float)):
            record["ttl"] = int(item["ttl"])
        if isinstance(item.get("resolution"), dict):
            record["resolution"] = item["resolution"]
        out.append(record)
    return out


def list_comment_records(install_id: int) -> list[CommentRecord]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE pk = %s AND sk LIKE 'CRCOMMENT#%%' AND {TTL_LIVE}
            """,
            (_inst_pk(install_id),),
        ).fetchall()
    return _decode_comment_record_rows(rows)


def list_comment_records_for_pr(
    install_id: int,
    repo: str,
    pr_number: int,
) -> list[CommentRecord]:
    """CommentRecords for one PR (Sentinel's per-finding-resolution check,
    grug#743 audit) - same key shape as list_comment_records, filtered by
    the JSONB repo/pr_number fields rather than pulling the whole
    install's 30-day comment history on every PR close event."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT pk, sk, data FROM grug_kv
            WHERE pk = %s AND sk LIKE 'CRCOMMENT#%%'
              AND data->>'repo' = %s AND (data->>'pr_number')::int = %s AND {TTL_LIVE}
            """,
            (_inst_pk(install_id), repo, pr_number),
        ).fetchall()
    return _decode_comment_record_rows(rows)


def update_comment_record_reaction(
    *,
    install_id: int,
    comment_id: int,
    verdict: str,
) -> None:
    _merge_attrs(
        _inst_pk(install_id),
        _comment_record_sk(comment_id),
        {"last_verdict": verdict},
    )


def update_comment_record_resolution(
    *,
    install_id: int,
    comment_id: int,
    state: Optional[str],
    sha: str = "",
) -> None:
    """Record a finding's living-review state (#1187). `state=None` clears
    it (the finding is open again). Sparse merge, so the reaction fields on
    the same row are untouched."""
    resolution = {"state": state, "sha": sha} if state else None
    _merge_attrs(
        _inst_pk(install_id),
        _comment_record_sk(comment_id),
        {"resolution": resolution},
    )
