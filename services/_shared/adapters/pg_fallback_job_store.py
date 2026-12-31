"""Fallback review jobs as Postgres rows (#2260).

One `grug_fallback_job` row per job. `cave_fallback.enqueue_fallback` stores
them when the lane's switch is on, and `pg_fallback_worker` works them off.
The switch is off by default, so the lane still runs on its SQS queues.

The table is its own (DDL in pg_base._SCHEMA), not a pk inside `grug_kv`, so
that a worker's database role can be granted this table and nothing else.
`grug_kv` also holds the sign-in tokens and every repo's settings.

Life of a row: pending -> leased -> done, or back to pending after a failure
or a lost lease, or dead once MAX_ATTEMPTS claims are spent.

- The request id is the dedup key: installation, repo, pull request and head
  SHA. A second enqueue of the same head is a no-op while its row exists,
  whatever state that row is in. A dead row therefore holds its head until
  retention removes it.
- At most one job per PULL REQUEST is leased at a time, so a slow one holds
  back only its own pull request. The claim skips a pull request that has a
  leased job, and the unique index grug_fallback_job_one_lease_per_pr settles
  the race between two claims that cannot see each other.
- Every claim raises `lease_epoch`. Complete, heartbeat and fail need the
  current epoch and an unexpired lease, so a worker that lost its lease can
  change nothing.
- Every time comparison uses the database clock, never a worker's.

`payload` and `result` are json, not jsonb: a diff or a model answer can hold
U+0000, which jsonb rejects.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Json

from adapters.pg_base import get_pool

log = logging.getLogger("grug.adapters.pg_fallback_job_store")

# The jobs queue's own limits (infra/pulumi/__main__.py, grug-cave-jobs), so
# the switch to rows changes neither: maxReceiveCount and 14 days of retention.
MAX_ATTEMPTS = 5
RETENTION_DAYS = 14
# Short, because a worker renews it with heartbeat_fallback_job while it runs.
LEASE_SECONDS = 120
# Rows one reap or purge call touches, so neither holds many locks at once.
_SWEEP_LIMIT = 100
# Lost races for one pull request's lease before a claim gives up for now.
_CLAIM_TRIES = 5

_ENQUEUE_SQL = """
INSERT INTO grug_fallback_job
    (request_id, install_id, repo, pr_number, head_sha, payload)
VALUES (%(request_id)s, %(install_id)s, %(repo)s, %(pr_number)s, %(head_sha)s,
        %(payload)s)
ON CONFLICT (request_id) DO NOTHING
RETURNING request_id
"""

_CLAIM_SQL = """
WITH next_job AS (
    SELECT request_id FROM grug_fallback_job AS job
    WHERE state = 'pending' AND available_at <= clock_timestamp()
      AND NOT EXISTS (
          SELECT 1 FROM grug_fallback_job AS sibling
          WHERE sibling.state = 'leased'
            AND sibling.install_id = job.install_id
            AND sibling.repo = job.repo
            AND sibling.pr_number = job.pr_number)
    ORDER BY available_at, request_id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
UPDATE grug_fallback_job AS job
SET state = 'leased',
    attempts = job.attempts + 1,
    lease_epoch = job.lease_epoch + 1,
    lease_owner = %(owner)s,
    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    updated_at = clock_timestamp()
FROM next_job
WHERE job.request_id = next_job.request_id
RETURNING job.request_id, job.lease_epoch, job.attempts, job.payload
"""

_HEARTBEAT_SQL = """
UPDATE grug_fallback_job
SET lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
RETURNING request_id
"""

_COMPLETE_SQL = """
UPDATE grug_fallback_job
SET state = 'done', result = %(result)s, last_error = '',
    lease_expires_at = NULL, updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
RETURNING request_id
"""

_FAIL_SQL = """
UPDATE grug_fallback_job
SET state = CASE WHEN attempts >= %(max_attempts)s THEN 'dead' ELSE 'pending' END,
    available_at = clock_timestamp() + make_interval(secs => %(retry_in_seconds)s),
    last_error = %(error)s, lease_expires_at = NULL, updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
RETURNING request_id, state, attempts
"""

_REAP_SQL = """
WITH lost AS (
    SELECT request_id FROM grug_fallback_job
    WHERE state = 'leased' AND lease_expires_at <= clock_timestamp()
    LIMIT %(limit)s
    FOR UPDATE SKIP LOCKED
)
UPDATE grug_fallback_job AS job
SET state = CASE WHEN attempts >= %(max_attempts)s THEN 'dead' ELSE 'pending' END,
    available_at = clock_timestamp(),
    last_error = 'lease expired', lease_expires_at = NULL,
    updated_at = clock_timestamp()
FROM lost
WHERE job.request_id = lost.request_id
RETURNING job.request_id, job.state, job.attempts
"""

_STATUS_SQL = """
SELECT request_id, state, attempts, result, last_error
FROM grug_fallback_job WHERE request_id = %(request_id)s
"""

_PURGE_SQL = """
WITH old AS (
    SELECT request_id FROM grug_fallback_job
    WHERE state <> 'leased'
      AND updated_at < clock_timestamp() - make_interval(days => %(days)s)
    LIMIT %(limit)s
    FOR UPDATE SKIP LOCKED
)
DELETE FROM grug_fallback_job AS job USING old
WHERE job.request_id = old.request_id
RETURNING job.request_id
"""


@dataclass(frozen=True)
class ClaimedJob:
    """A leased job. Hand `lease_epoch` back with every later call."""

    request_id: str
    lease_epoch: int
    attempts: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class JobStatus:
    """What a reader sees. `result` is None until `state` is "done"."""

    request_id: str
    state: str  # pending | leased | done | dead
    attempts: int
    result: dict[str, Any] | None
    last_error: str


def fallback_request_id(
    install_id: int, repo: str, pr_number: int, head_sha: str,
) -> str:
    """The id a job is stored, deduplicated and read under."""
    if not repo or not head_sha:
        raise ValueError("fallback job repo and head_sha must be non-empty")
    return f"{install_id}:{repo}:{pr_number}:{head_sha}"


def enqueue_fallback_job(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
    payload: dict[str, Any],
) -> bool:
    """Store one job. True = a new row; False = this head already has one."""
    request_id = fallback_request_id(install_id, repo, pr_number, head_sha)
    with get_pool().connection() as conn:
        row = conn.execute(_ENQUEUE_SQL, {
            "request_id": request_id, "install_id": install_id, "repo": repo,
            "pr_number": pr_number, "head_sha": head_sha, "payload": Json(payload),
        }).fetchone()
    return row is not None


def claim_fallback_job(
    *, owner: str, lease_seconds: int = LEASE_SECONDS,
) -> ClaimedJob | None:
    """Lease the job that has waited longest, or None when nothing is free.

    Lost leases go back to the queue first, so workers recover each other's
    jobs with no separate reaper running."""
    reap_expired_fallback_leases()
    for _ in range(_CLAIM_TRIES):
        try:
            with get_pool().connection() as conn:
                row = conn.execute(
                    _CLAIM_SQL, {"owner": owner, "lease_seconds": lease_seconds},
                ).fetchone()
        except psycopg.errors.UniqueViolation:
            # Another worker leased a different head of this pull request
            # after our snapshot. Look again: it is visible now.
            log.info("elder_fallback_claim_lost_pr_race")
            continue
        return ClaimedJob(*row) if row is not None else None
    return None


def heartbeat_fallback_job(
    request_id: str, *, lease_epoch: int, lease_seconds: int = LEASE_SECONDS,
) -> bool:
    """Renew the lease for `lease_seconds` from now. False = it was lost:
    stop work, another worker may have the job."""
    with get_pool().connection() as conn:
        row = conn.execute(_HEARTBEAT_SQL, {
            "request_id": request_id, "lease_epoch": lease_epoch,
            "lease_seconds": lease_seconds,
        }).fetchone()
    return row is not None


def complete_fallback_job(
    request_id: str, *, lease_epoch: int, result: dict[str, Any],
) -> bool:
    """Store the result and finish the job. False = the lease was lost and
    nothing was stored."""
    with get_pool().connection() as conn:
        row = conn.execute(_COMPLETE_SQL, {
            "request_id": request_id, "lease_epoch": lease_epoch,
            "result": Json(result),
        }).fetchone()
    return row is not None


def fail_fallback_job(
    request_id: str, *, lease_epoch: int, error: str, retry_in_seconds: int = 0,
) -> bool:
    """Give up this attempt: the job is due again after `retry_in_seconds`,
    or dead when it was the last one. False = the lease was lost."""
    with get_pool().connection() as conn:
        row = conn.execute(_FAIL_SQL, {
            "request_id": request_id, "lease_epoch": lease_epoch, "error": error,
            "retry_in_seconds": retry_in_seconds, "max_attempts": MAX_ATTEMPTS,
        }).fetchone()
    if row is None:
        return False
    _log_if_dead(*row)
    return True


def reap_expired_fallback_leases() -> int:
    """Take back jobs whose worker stopped renewing: due again now, or dead
    when that was the last attempt. Returns how many were taken back."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            _REAP_SQL, {"max_attempts": MAX_ATTEMPTS, "limit": _SWEEP_LIMIT},
        ).fetchall()
    for row in rows:
        _log_if_dead(*row)
    return len(rows)


def get_fallback_job(request_id: str) -> JobStatus | None:
    """One job's state and result, by primary key."""
    with get_pool().connection() as conn:
        row = conn.execute(_STATUS_SQL, {"request_id": request_id}).fetchone()
    return JobStatus(*row) if row is not None else None


def purge_old_fallback_jobs() -> int:
    """Delete rows untouched for RETENTION_DAYS, up to _SWEEP_LIMIT a call:
    done, dead, and pending ones no worker took. A leased row is never
    deleted. Returns how many went."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            _PURGE_SQL, {"days": RETENTION_DAYS, "limit": _SWEEP_LIMIT},
        ).fetchall()
    return len(rows)


def _log_if_dead(request_id: str, state: str, attempts: int) -> None:
    """The event to alert on. The dead row itself stays until retention."""
    if state == "dead":
        log.error(
            "elder_fallback_job_dead",
            extra={"request_id": request_id, "attempts": attempts},
        )
