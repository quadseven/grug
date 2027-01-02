"""Shared Postgres plumbing for the single-table store port (#354).

Replaces DynamoDB's single-table (PK/SK + attrs + GSI1 + ttl) with an
EXACT-parity Postgres table:

    grug_kv(pk, sk, data jsonb, gsi1pk, gsi1sk, ttl)

Parity rules (the migration's correctness contract):
- Items round-trip as {"PK": pk, "SK": sk, **attrs}; attrs live in
  `data` jsonb. GSI1PK/GSI1SK and ttl are LIFTED into columns (indexed)
  AND kept in `data` when present, mirroring DDB where they are
  ordinary attributes that the index/TTL machinery reads.
- Binary attrs (the KMS-encrypted oauth_*_blob values) cannot ride
  jsonb raw; they are encoded as {"__b64__": "<base64>"} sentinels by
  the codec below and decoded back to `bytes` on read - callers see
  bytes exactly as boto3 returned them (modulo DDB's Binary wrapper,
  which callers already unwrap defensively).
- DDB TTL deletes rows lazily; Postgres has no reaper, so EVERY read
  filters `ttl IS NULL OR ttl > now()` (the `_TTL_LIVE` predicate) and
  writers that must atomically take over an expired row (claim_delivery)
  encode that in their ON CONFLICT clause. An opportunistic purge runs
  at most once per process-hour to keep the table bounded.

Connection: GRUG_DATABASE_URL (postgresql://...). Lazy pool init with
double-checked locking - same rationale as the DDB _LazyTable (env vars
are monkeypatched after import in tests; eager init would break them).
Schema bootstrap is idempotent (CREATE TABLE IF NOT EXISTS) and runs on
first pool acquisition; concurrent bootstrappers are safe (IF NOT EXISTS
+ advisory lock).
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import threading
import time
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

log = logging.getLogger("grug.adapters.pg_base")

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()
_last_purge: float = 0.0
_PURGE_INTERVAL_SECONDS = 3600

# One arbitrary-but-fixed key for the schema-bootstrap advisory lock.
_BOOTSTRAP_LOCK_KEY = 0x6772_7567  # "grug"

# grug_fallback_job and grug_rerun_job are job queues beside grug_kv. The
# payload-free grug_learn_shadow is separate from both queues so the worker's
# claim SQL can never run a comparison copy.
#
# Targeted indexes on grug_kv:
# - grug_kv_inst_meta_pk: text_pattern_ops for list_all_install_ids (pk LIKE 'INST#%')
#   on non-C locales.
# - grug_kv_pk_sk_pattern: text_pattern_ops prefix index for list_learning_repos,
#   list_all_learnings, and other LIKE prefix scans on non-C locales.
# - grug_kv_act_created_at: newest-first partial index for list_check_verdicts.
# - grug_kv_learning_source_comment: point lookup for get_learning_by_source_comment.
# - grug_kv_learning_order: ordered partial index for list_learnings.
#
# Production rollout note: _SCHEMA uses CREATE INDEX IF NOT EXISTS for fresh
# environments and tests. On an existing production database, pre-create these
# indexes without blocking writes using CONCURRENTLY before deploying:
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS grug_kv_inst_meta_pk
#       ON grug_kv (pk text_pattern_ops) WHERE sk = 'META';
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS grug_kv_pk_sk_pattern
#       ON grug_kv (pk text_pattern_ops, sk text_pattern_ops);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS grug_kv_act_created_at
#       ON grug_kv (pk, ((data->>'created_at') COLLATE "C") DESC)
#       WHERE sk LIKE 'ACT#%';
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS grug_kv_learning_source_comment
#       ON grug_kv (pk, (data->>'source_comment_id'))
#       WHERE sk LIKE 'LEARNING#%';
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS grug_kv_learning_order
#       ON grug_kv (
#           (pk COLLATE "C"),
#           (COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE "C"),
#           (sk COLLATE "C")
#       ) WHERE sk LIKE 'LEARNING#%';
_SCHEMA = """
CREATE TABLE IF NOT EXISTS grug_kv (
    pk      text NOT NULL,
    sk      text NOT NULL,
    data    jsonb NOT NULL DEFAULT '{}'::jsonb,
    gsi1pk  text,
    gsi1sk  text,
    ttl     bigint,
    PRIMARY KEY (pk, sk)
);
CREATE INDEX IF NOT EXISTS grug_kv_gsi1
    ON grug_kv (gsi1pk, gsi1sk) WHERE gsi1pk IS NOT NULL;
CREATE INDEX IF NOT EXISTS grug_kv_ttl
    ON grug_kv (ttl) WHERE ttl IS NOT NULL;
CREATE INDEX IF NOT EXISTS grug_kv_inst_meta_pk
    ON grug_kv (pk text_pattern_ops) WHERE sk = 'META';
CREATE INDEX IF NOT EXISTS grug_kv_pk_sk_pattern
    ON grug_kv (pk text_pattern_ops, sk text_pattern_ops);
CREATE INDEX IF NOT EXISTS grug_kv_act_created_at
    ON grug_kv (pk, ((data->>'created_at') COLLATE "C") DESC)
    WHERE sk LIKE 'ACT#%';
CREATE INDEX IF NOT EXISTS grug_kv_learning_source_comment
    ON grug_kv (pk, (data->>'source_comment_id'))
    WHERE sk LIKE 'LEARNING#%';
CREATE INDEX IF NOT EXISTS grug_kv_learning_order
    ON grug_kv (
        (pk COLLATE "C"),
        (COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE "C"),
        (sk COLLATE "C")
    ) WHERE sk LIKE 'LEARNING#%';
CREATE TABLE IF NOT EXISTS grug_fallback_job (
    request_id       text PRIMARY KEY,
    install_id       bigint NOT NULL,
    repo             text NOT NULL,
    pr_number        integer NOT NULL,
    head_sha         text NOT NULL,
    payload          json NOT NULL,
    result           json,
    state            text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'leased', 'done', 'dead')),
    attempts         integer NOT NULL DEFAULT 0,
    available_at     timestamptz NOT NULL DEFAULT now(),
    lease_epoch      bigint NOT NULL DEFAULT 0,
    lease_owner      text NOT NULL DEFAULT '',
    lease_expires_at timestamptz,
    last_error       text NOT NULL DEFAULT '',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'leased') = (lease_expires_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS grug_fallback_job_one_lease_per_pr
    ON grug_fallback_job (install_id, repo, pr_number) WHERE state = 'leased';
CREATE INDEX IF NOT EXISTS grug_fallback_job_due
    ON grug_fallback_job (available_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS grug_fallback_job_retention
    ON grug_fallback_job (updated_at) WHERE state <> 'leased';
CREATE TABLE IF NOT EXISTS grug_rerun_job (
    request_id       text PRIMARY KEY,
    install_id       bigint NOT NULL,
    repo             text NOT NULL,
    pr_number        integer NOT NULL,
    kind             text NOT NULL,
    persona          text NOT NULL,
    lane             text NOT NULL,
    coalesce_key     text NOT NULL DEFAULT '',
    snapshot_order   bigint NOT NULL DEFAULT 0,
    priority         integer NOT NULL,
    payload          json NOT NULL,
    result           json,
    state            text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'leased', 'done', 'dead', 'superseded')),
    attempts         integer NOT NULL DEFAULT 0,
    available_at     timestamptz NOT NULL DEFAULT now(),
    not_before       timestamptz NOT NULL DEFAULT now(),
    lease_epoch      bigint NOT NULL DEFAULT 0,
    lease_owner      text NOT NULL DEFAULT '',
    lease_expires_at timestamptz,
    last_error       text NOT NULL DEFAULT '',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'leased') = (lease_expires_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS grug_rerun_job_one_lease_per_pr_lane
    ON grug_rerun_job (install_id, repo, pr_number, lane) WHERE state = 'leased';
CREATE UNIQUE INDEX IF NOT EXISTS grug_rerun_job_one_pending_coalesce
    ON grug_rerun_job (install_id, repo, pr_number, lane, coalesce_key)
    WHERE state = 'pending' AND coalesce_key <> '';
CREATE INDEX IF NOT EXISTS grug_rerun_job_due
    ON grug_rerun_job (priority, available_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS grug_rerun_job_retention
    ON grug_rerun_job (updated_at) WHERE state <> 'leased';
CREATE TABLE IF NOT EXISTS grug_learn_shadow (
    dedup_key        text PRIMARY KEY,
    install_id       bigint NOT NULL,
    repo             text NOT NULL,
    pr_number        integer NOT NULL,
    kind             text NOT NULL CHECK (kind = 'learn'),
    first_seen_at    timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS grug_learn_shadow_retention
    ON grug_learn_shadow (first_seen_at);
"""

# SQL fragment: row is live (not TTL-expired). Interpolated as a
# constant fragment, never with user input.
TTL_LIVE = "(ttl IS NULL OR ttl > EXTRACT(EPOCH FROM now()))"


class DatabaseUrlMissingError(RuntimeError):
    """The Postgres store has no configured connection URL."""


def _database_url() -> str:
    url = os.environ.get("GRUG_DATABASE_URL", "")
    if not url:
        raise DatabaseUrlMissingError(
            "GRUG_DATABASE_URL is not set - the Postgres store cannot start. "
            "(k8s injects it from the deployment secret; tests set it from "
            "the testcontainer.)"
        )
    return url


def get_pool() -> ConnectionPool:
    """Lazy, thread-safe pool. Bootstraps the schema on first creation."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                pool = ConnectionPool(
                    _database_url(),
                    min_size=1,
                    max_size=int(os.environ.get("GRUG_PG_POOL_MAX", "5")),
                    open=True,
                    # Validate connections at checkout: long-lived pools
                    # accumulate dead sockets across idle timeouts (and
                    # Lambda freeze/thaw in the interim deploy shape) -
                    # without this the FIRST request per stale socket
                    # 500s (audit M5).
                    check=ConnectionPool.check_connection,
                    max_idle=300,
                )
                try:
                    with pool.connection() as conn:
                        # TRANSACTION-scoped advisory lock (audit C1): the
                        # session-scoped variant is NOT released by abort,
                        # so a failed CREATE would leak the lock into the
                        # orphaned pool and every retry fleet-wide would
                        # block forever inside pg_advisory_lock. The xact
                        # lock auto-releases on commit AND abort, and the
                        # original error stays the visible one.
                        conn.execute(
                            "SELECT pg_advisory_xact_lock(%s)",
                            (_BOOTSTRAP_LOCK_KEY,),
                        )
                        conn.execute(_SCHEMA)
                except BaseException:
                    pool.close()
                    raise
                _pool = pool
    return _pool


def renew_connections() -> None:
    """Replace every connection of the shared pool and keep the pool.

    For a caller whose connection went bad while other threads use the same
    pool: idle connections are closed now, borrowed ones when they come back,
    and whoever waits for one still gets it. `close_pool` would fail them all.
    """
    pool = _pool
    if pool is not None:
        pool.drain()


def close_pool() -> None:
    """Close and forget the shared pool."""
    global _pool, _last_purge
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        _pool = None
        _last_purge = 0.0


reset_pool_for_tests = close_pool


def _encode_value(v: Any) -> Any:
    if isinstance(v, bytes):
        return {"__b64__": base64.b64encode(v).decode("ascii")}
    # boto3 resource-mode returns EVERY DDB number as Decimal; the cutover
    # migration feeds those items straight in and json.dumps would raise
    # on the first row otherwise (audit H3).
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _encode_value(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_encode_value(x) for x in v]
    # DDB's Binary wrapper exposes .value; normalize it here so the
    # migration script can feed boto3 items straight in.
    if hasattr(v, "value") and isinstance(getattr(v, "value"), bytes):
        return {"__b64__": base64.b64encode(v.value).decode("ascii")}
    return v


def _decode_value(v: Any) -> Any:
    if isinstance(v, dict):
        if set(v.keys()) == {"__b64__"} and isinstance(v["__b64__"], str):
            # Guarded decode (audit M6): a colliding/corrupt sentinel in
            # opaque persisted dicts must degrade to the raw dict, not
            # throw binascii.Error inside a whole-batch read.
            try:
                return base64.b64decode(v["__b64__"], validate=True)
            except (binascii.Error, ValueError):
                log.warning("b64_sentinel_decode_failed_returning_raw")
                return v
        return {k: _decode_value(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_decode_value(x) for x in v]
    return v


def encode_attrs(attrs: dict[str, Any]) -> Jsonb:
    """Encode an attr dict for the jsonb column (bytes -> b64 sentinel)."""
    return Jsonb({k: _encode_value(v) for k, v in attrs.items()})


def decode_item(pk: str, sk: str, data: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the DDB-shaped Item dict from a row."""
    item = {k: _decode_value(v) for k, v in data.items()}
    item["PK"] = pk
    item["SK"] = sk
    return item



def maybe_purge_expired() -> None:
    """Opportunistic TTL purge, at most once per process-hour.

    Correctness never depends on this (reads filter TTL_LIVE); it only
    keeps the table from accumulating dead claim/comment rows forever.
    Failures are logged and swallowed - a purge must never take down a
    request path.
    """
    global _last_purge
    now = time.monotonic()
    if _last_purge and now - _last_purge < _PURGE_INTERVAL_SECONDS:
        return
    _last_purge = now
    try:
        with get_pool().connection() as conn:
            conn.execute(
                "DELETE FROM grug_kv WHERE ttl IS NOT NULL "
                "AND ttl <= EXTRACT(EPOCH FROM now())"
            )
    except psycopg.Error:
        log.warning("pg_ttl_purge_failed", exc_info=True)
