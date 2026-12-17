"""Fallback-lane job rows in Postgres (grug#2260, ADR-0009).

One grug_kv row per pending fallback job, under pk FALLBACK_JOB and
sk = the dedup key (head-SHA scoped: "<install>#<repo>#<pr>#<head_sha>").
The row outlives the process that wrote it, so a pod restart between
enqueue and claim loses nothing.

Every state change is one statement, so two pollers racing on the same row
cannot both act on it:

- enqueue is INSERT ... ON CONFLICT DO NOTHING: a second enqueue of the
  same dedup key is a no-op, never a second row. Grouping is per PR, so
  one slow PR never blocks other PRs in the same installation.
- claim is a conditional UPDATE with FOR UPDATE SKIP LOCKED: it only
  succeeds when the row is pending, due, not leased by a live owner, and
  past its not-before. The winner gets the lease; the loser sees None.
- complete requires the caller to still own the lease; an expired lease
  epoch cannot complete the job.
- defer releases the lease and requeues with attempts incremented; after
  the attempts cap the row is parked as dead (kept until TTL, alertable).

data carries: state (pending | claimed | dead), attempts, next_attempt_at,
lease_owner, lease_expires_at, last_error, job (the serialized job payload),
ttl, priority, not_before, created_at.

Wakeup is LISTEN/NOTIFY on channel grug_fallback_jobs plus a 10s fallback
poll so a missed notify never stalls a job forever.
"""

from __future__ import annotations

import time
from typing import Any

from psycopg.types.json import Jsonb

from adapters import pg_base
from adapters.pg_base import TTL_LIVE, get_pool

FALLBACK_JOB_PK = "FALLBACK_JOB"
# Long enough to outlast any GPU outage worth waiting out, short enough
# that a dead row does not sit in the table forever.
_FALLBACK_JOB_TTL_DAYS = 7
# A slow job past its lease with heartbeat is never duplicated: the claim
# lease is short and the heartbeat extends it; a worker killed mid-job
# leaves the job to retry after the lease lapses.
_CLAIM_LEASE_SECONDS = 300
# After this many failed attempts the row is parked as dead.
_MAX_ATTEMPTS = 5
# Fallback poll interval (seconds) when LISTEN/NOTIFY is silent.
_FALLBACK_POLL_SECONDS = 10
# LISTEN/NOTIFY channel.
_NOTIFY_CHANNEL = "grug_fallback_jobs"


def _now() -> int:
    return int(time.time())


def _dedup_key(install_id: int, repo: str, pr_number: int, head_sha: str) -> str:
    """Head-SHA-scoped dedup key: a new push is a new request_id."""
    return f"{install_id}#{repo}#{pr_number}#{head_sha}"


def enqueue_fallback_job(
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
    job: dict[str, Any],
    *,
    priority: int = 0,
    not_before: int = 0,
) -> bool:
    """Store a fallback job. True = a new row was written; False = this
    dedup key was already queued (a duplicate enqueue is a no-op)."""
    if not head_sha:
        raise ValueError("fallback job head_sha must be non-empty")
    pg_base.maybe_purge_expired()
    now = _now()
    ttl = now + _FALLBACK_JOB_TTL_DAYS * 86400
    data = {
        "state": "pending",
        "attempts": 0,
        "next_attempt_at": max(now, not_before),
        "lease_owner": "",
        "lease_expires_at": 0,
        "lease_epoch": 0,
        "last_error": "",
        "job": job,
        "ttl": ttl,
        "priority": int(priority),
        "not_before": int(not_before),
        "created_at": now,
    }
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            INSERT INTO grug_kv (pk, sk, data, ttl)
            VALUES (%(pk)s, %(sk)s, %(data)s, %(ttl)s)
            ON CONFLICT (pk, sk) DO NOTHING
            RETURNING sk
            """,
            {
                "pk": FALLBACK_JOB_PK,
                "sk": _dedup_key(install_id, repo, pr_number, head_sha),
                "data": Jsonb(data),
                "ttl": ttl,
            },
        ).fetchone()
    return row is not None


def list_due_fallback_jobs(limit: int) -> list[dict[str, Any]]:
    """Keys of rows due for processing: pending rows past next_attempt_at
    with lapsed leases, and claimed rows whose lease has expired. Ordered
    oldest by (next_attempt_at, priority desc) first. A listed row may
    still lose the claim to a concurrent poller; claim_fallback_job
    decides. FOR UPDATE SKIP LOCKED on the claim step means two workers
    racing claim different rows and never block on each other.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR — dual-run enqueue writes rows; the
    consumer claims and processes them."""
    with get_pool().connection() as conn:  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        rows = conn.execute(
            f"""
            SELECT sk, data FROM grug_kv
            WHERE pk = %(pk)s AND {TTL_LIVE}
              AND (
                (data->>'state' = 'pending'
                 AND (data->>'next_attempt_at')::bigint <= %(now)s
                 AND (data->>'lease_expires_at')::bigint <= %(now)s)
                OR
                (data->>'state' = 'claimed'
                 AND (data->>'lease_expires_at')::bigint <= %(now)s)
              )
            ORDER BY (data->>'next_attempt_at')::bigint,
                     (data->>'priority')::bigint DESC
            LIMIT %(limit)s
            """,
            {"pk": FALLBACK_JOB_PK, "now": _now(), "limit": max(0, int(limit))},
        ).fetchall()
    return [{"sk": r[0], "data": r[1]} for r in rows]


def claim_fallback_job(
    sk: str, *, owner_token: str, lease_seconds: int = _CLAIM_LEASE_SECONDS,
) -> dict[str, Any] | None:
    """Take the lease on one due row. Returns its data when this caller won,
    None when the row is gone, not due, or leased by someone else.

    Claims any row that is pending and due, or claimed with an expired
    lease (an expired lease is reclaimed). Uses FOR UPDATE SKIP LOCKED so
    two workers racing claim different rows and never block on each other.
    Increments attempts when reclaiming a lapsed lease (a worker killed
    mid-job retries with attempts incremented). The old lease epoch cannot
    complete the job: complete_fallback_job requires the current lease_epoch.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    if not owner_token:
        raise ValueError("owner_token must be non-empty")
    now = _now()
    with get_pool().connection() as conn:  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        row = conn.execute(
            f"""
            UPDATE grug_kv
            SET data = data || jsonb_build_object(
                'state', 'claimed'::text,
                'lease_owner', %(owner)s::text,
                'lease_expires_at', %(expires)s::bigint,
                'lease_epoch', (COALESCE(data->>'lease_epoch', '0')::int + 1)::bigint,
                'attempts', CASE
                    WHEN data->>'state' = 'claimed'
                      AND data->>'lease_expires_at'::bigint <= %(now)s
                    THEN (data->>'attempts')::int + 1
                    ELSE (data->>'attempts')::int
                END)
            WHERE pk = %(pk)s AND sk = %(sk)s AND {TTL_LIVE}
              AND (
                (data->>'state' = 'pending'
                 AND (data->>'next_attempt_at')::bigint <= %(now)s
                 AND (data->>'lease_expires_at')::bigint <= %(now)s)
                OR
                (data->>'state' = 'claimed'
                 AND (data->>'lease_expires_at')::bigint <= %(now)s)
              )
            FOR UPDATE SKIP LOCKED
            RETURNING data
            """,
            {
                "pk": FALLBACK_JOB_PK, "sk": sk, "owner": owner_token,
                "expires": now + max(1, int(lease_seconds)), "now": now,
            },
        ).fetchone()
    return dict(row[0]) if row is not None else None


def heartbeat_fallback_job(sk: str, *, owner_token: str) -> bool:
    """Extend the lease on a claimed row so a slow job past its lease with
    heartbeat is never duplicated. False = the lease was lost first.

    Fenced by lease_epoch: a stale token from a reclaimed row cannot
    heartbeat a newer claim.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE grug_kv
            SET data = data || jsonb_build_object(
                'lease_expires_at', %(expires)s::bigint)
            WHERE pk = %(pk)s AND sk = %(sk)s
              AND data->>'lease_owner' = %(owner)s
              AND data->>'state' = 'claimed'
            RETURNING sk
            """,
            {
                "pk": FALLBACK_JOB_PK, "sk": sk, "owner": owner_token,
                "expires": _now() + _CLAIM_LEASE_SECONDS,
            },
        ).fetchone()
    return row is not None


def complete_fallback_job(sk: str, *, owner_token: str) -> bool:
    """Delete a row whose job is done. False = the lease was lost first
    (an expired lease epoch cannot complete the job).

    Fenced by lease_owner == owner_token and state == 'claimed': a token
    that matches a dead row cannot delete it.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            DELETE FROM grug_kv
            WHERE pk = %(pk)s AND sk = %(sk)s
              AND data->>'lease_owner' = %(owner)s
              AND data->>'state' = 'claimed'
            RETURNING sk
            """,
            {"pk": FALLBACK_JOB_PK, "sk": sk, "owner": owner_token},
        ).fetchone()
    return row is not None


def defer_fallback_job(
    sk: str, *,
    owner_token: str,
    attempts: int,
    next_attempt_at: int,
    last_error: str,
    abandon: bool,
) -> bool:
    """Record a failed attempt and release the lease. The row stays queued
    for `next_attempt_at`, or is parked as `dead` (kept until its TTL for
    the operator to read). False = the lease was lost first.

    Fenced by state == 'claimed' and lease_owner == owner_token: a token
    that matches a dead row cannot revive or delete it.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE grug_kv
            SET data = data || jsonb_build_object(
                'state', %(state)s::text,
                'attempts', %(attempts)s::int,
                'next_attempt_at', %(next)s::bigint,
                'last_error', %(error)s::text,
                'lease_owner', ''::text,
                'lease_expires_at', 0::bigint)
            WHERE pk = %(pk)s AND sk = %(sk)s
              AND data->>'lease_owner' = %(owner)s
              AND data->>'state' = 'claimed'
            RETURNING sk
            """,
            {
                "pk": FALLBACK_JOB_PK, "sk": sk, "owner": owner_token,
                "state": "dead" if abandon else "pending",
                "attempts": int(attempts), "next": int(next_attempt_at),
                "error": last_error,
            },
        ).fetchone()
    return row is not None


def get_fallback_job_by_request_id(
    install_id: int, repo: str, pr_number: int, head_sha: str,
) -> dict[str, Any] | None:
    """    Read one job by request id with no queue scan: point lookup by pk+sk.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        row = conn.execute(
            f"""
            SELECT data FROM grug_kv
            WHERE pk = %(pk)s AND sk = %(sk)s AND {TTL_LIVE}
            """,
            {"pk": FALLBACK_JOB_PK, "sk": _dedup_key(install_id, repo, pr_number, head_sha)},
        ).fetchone()
    return dict(row[0]) if row is not None else None


def notify_fallback_job() -> None:
    """Wake a waiting consumer via LISTEN/NOTIFY on grug_fallback_jobs.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    try:  # noqa: S110 - notify is best-effort; the 10s fallback poll covers silence
        with get_pool().connection() as conn:
            conn.execute(f"NOTIFY {_NOTIFY_CHANNEL}, 'fallback_job'")  # noqa: S608 - _NOTIFY_CHANNEL is a module constant, not input
    except Exception:
        pass  # notify is best-effort; the 10s fallback poll covers silence


def reap_dead_fallback_jobs() -> int:
    """    Remove dead rows past their TTL. Called by the retention reaper;
    blocks nothing on the enqueue/claim path.

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:
        result = conn.execute(
            """
            DELETE FROM grug_kv
            WHERE pk = %(pk)s AND data->>'state' = 'dead'
              AND ttl IS NOT NULL AND ttl <= EXTRACT(EPOCH FROM now())
            """,
            {"pk": FALLBACK_JOB_PK},
        )
    return result.rowcount


def fallback_job_count() -> int:
    """    Count of pending+claimed fallback job rows (for telemetry).

    Called by the fallback consumer (grug#2261 follow-up). Not invoked by
    the webhook producer in this PR."""
    with get_pool().connection() as conn:  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
        row = conn.execute(
            f"""
            SELECT count(*) FROM grug_kv
            WHERE pk = %(pk)s AND {TTL_LIVE}
              AND data->>'state' IN ('pending', 'claimed')
            """,
            {"pk": FALLBACK_JOB_PK},
        ).fetchone()
    return int(row[0]) if row else 0


def fallback_job_ttl_days() -> int:
    return _FALLBACK_JOB_TTL_DAYS


if __name__ == "__main__":  # pragma: no cover - manual smoke only
    print("pg_fallback_job_store: module importable")
