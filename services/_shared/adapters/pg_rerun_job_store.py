"""Rerun jobs as Postgres rows (#2261).

One `grug_rerun_job` row per job in the rerun lane, the second lane after the
fallback store (#2260). The live SQS queue still carries every job: nothing
calls this store in production until the rerun lane's worker and flag land.

The table is its own (DDL in pg_base._SCHEMA), not a key inside `grug_kv`, so
a worker's database role can be granted this table and nothing else.
`grug_kv` also holds the sign-in tokens and every repo's settings.

Life of a row: pending -> leased -> done, or back to pending after a failure
or a lost lease, dead once MAX_ATTEMPTS claims are spent, or superseded when
a newer pending snapshot for the same pull request and coalescing group takes
its place.

- `dedup_key` is the request id. A second enqueue of the same key is a no-op
  while its row exists, whatever state that row is in. A row is kept until
  retention, also after superseding, so a repeated old key can never re-enter
  as a new job. The live queue forgets a key after five minutes; this store
  keeps it for RETENTION_DAYS. A plain rerun of the same head carries the
  same key each time, so a second click after `done` would do nothing; the
  producer has to make that key its own.
- Pending rows coalesce per pull request, lane and `coalesce_key`: a newer
  pending snapshot marks an older pending row in the same group `superseded`
  and keeps it until retention. `snapshot_order`, an integer from the caller (the
  snapshot's time or number), gives the order; an older snapshot that arrives
  late is stored as `superseded` at once and never replaces a newer pending
  row. A leased row is never touched by coalescing. A failed or lost lease
  that would return to pending beside a newer pending row becomes `superseded`
  instead; beside an older pending row it returns to pending and supersedes
  the older row.
- At most one job per PULL REQUEST AND LANE is leased at a time, so one slow
  pull request holds back only its own jobs in that lane, and a question does
  not wait for a whole review. Review and rerun of one persona share a lane;
  ask, learn and action each have their own. The claim skips a pull request
  that has a leased job in its lane, and the unique index
  `grug_rerun_job_one_lease_per_pr_lane` settles the race between two claims
  that cannot see each other.
- `priority` orders due work: ask ahead of review ahead of learn. `not_before`
  holds a deferred job until its epoch second, and `available_at` holds a
  failed attempt until its retry time; both comparisons use the database clock.
- Every claim raises `lease_epoch`. Complete, heartbeat and fail need the
  current epoch and an unexpired lease, so a worker that lost its lease can
  change nothing.

`payload` and `result` are json, not jsonb: a diff or a model answer can hold
U+0000, which jsonb rejects.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.types.json import Json

from adapters.pg_base import get_pool
from rerun_queue import (
    KIND_ACTION,
    KIND_ASK,
    KIND_LEARN,
    KIND_REVIEW,
    KIND_RERUN,
)

log = logging.getLogger("grug.adapters.pg_rerun_job_store")

# The rerun queue's own limits today (infra/pulumi/__main__.py):
# maxReceiveCount 5 on grug-rerun-jobs and 14 days of retention on its DLQ.
MAX_ATTEMPTS = 5
RETENTION_DAYS = 14
# Short, because a worker renews it with heartbeat_rerun_job while it runs.
LEASE_SECONDS = 120
# Rows one reap or purge call touches, so neither holds many locks at once.
_SWEEP_LIMIT = 100
# Lost races for one pull request's lease or one pending coalescing group
# before an operation gives up.
_CLAIM_TRIES = 5
_ENQUEUE_TRIES = 10

# Lower runs first. Ticket #2261: "ask ahead of review ahead of learn".
PRIORITY_ASK = 0
PRIORITY_REVIEW = 1
PRIORITY_LEARN = 2
_PRIORITY_BY_KIND = {
    KIND_ASK: PRIORITY_ASK,
    KIND_REVIEW: PRIORITY_REVIEW,
    KIND_RERUN: PRIORITY_REVIEW,
    KIND_ACTION: PRIORITY_REVIEW,
    KIND_LEARN: PRIORITY_LEARN,
}
JOB_KINDS = frozenset(_PRIORITY_BY_KIND)

_EXISTS_SQL = """
SELECT 1 FROM grug_rerun_job WHERE request_id = %(request_id)s
"""

_NEWER_PENDING_SQL = """
SELECT 1 FROM grug_rerun_job
WHERE state = 'pending'
  AND coalesce_key <> ''
  AND coalesce_key = %(coalesce_key)s
  AND install_id = %(install_id)s
  AND repo = %(repo)s
  AND pr_number = %(pr_number)s
  AND lane = %(lane)s
  AND snapshot_order > %(snapshot_order)s
  AND request_id <> %(request_id)s
LIMIT 1
"""

_SUPERSEDE_SQL = """
UPDATE grug_rerun_job
SET state = 'superseded',
    last_error = 'superseded by a newer pending snapshot',
    lease_expires_at = NULL,
    updated_at = clock_timestamp()
WHERE state = 'pending'
  AND coalesce_key <> ''
  AND coalesce_key = %(coalesce_key)s
  AND install_id = %(install_id)s
  AND repo = %(repo)s
  AND pr_number = %(pr_number)s
  AND lane = %(lane)s
  AND snapshot_order <= %(snapshot_order)s
  AND request_id <> %(request_id)s
"""

_ENQUEUE_SQL = """
INSERT INTO grug_rerun_job
    (request_id, install_id, repo, pr_number, kind, persona, lane, coalesce_key,
     snapshot_order, priority, payload, not_before)
VALUES (%(request_id)s, %(install_id)s, %(repo)s, %(pr_number)s, %(kind)s,
        %(persona)s, %(lane)s, %(coalesce_key)s, %(snapshot_order)s,
        %(priority)s, %(payload)s,
        CASE WHEN %(not_before)s > 0 THEN to_timestamp(%(not_before)s)
             ELSE clock_timestamp() END)
ON CONFLICT (request_id) DO NOTHING
RETURNING request_id
"""

_ENQUEUE_SUPERSEDED_SQL = """
INSERT INTO grug_rerun_job
    (request_id, install_id, repo, pr_number, kind, persona, lane, coalesce_key,
     snapshot_order, priority, payload, not_before, state, last_error)
VALUES (%(request_id)s, %(install_id)s, %(repo)s, %(pr_number)s, %(kind)s,
        %(persona)s, %(lane)s, %(coalesce_key)s, %(snapshot_order)s,
        %(priority)s, %(payload)s,
        CASE WHEN %(not_before)s > 0 THEN to_timestamp(%(not_before)s)
             ELSE clock_timestamp() END,
        'superseded', 'superseded by a newer pending snapshot')
ON CONFLICT (request_id) DO NOTHING
RETURNING request_id
"""

_CLAIM_SQL = """
WITH next_job AS (
    SELECT request_id FROM grug_rerun_job AS job
    WHERE state = 'pending'
      AND available_at <= clock_timestamp()
      AND not_before <= clock_timestamp()
      AND NOT EXISTS (
          SELECT 1 FROM grug_rerun_job AS sibling
          WHERE sibling.state = 'leased'
            AND sibling.install_id = job.install_id
            AND sibling.repo = job.repo
            AND sibling.pr_number = job.pr_number
            AND sibling.lane = job.lane)
    ORDER BY priority, available_at, created_at, request_id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
UPDATE grug_rerun_job AS job
SET state = 'leased',
    attempts = job.attempts + 1,
    lease_epoch = job.lease_epoch + 1,
    lease_owner = %(owner)s,
    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    updated_at = clock_timestamp()
FROM next_job
WHERE job.request_id = next_job.request_id
RETURNING job.request_id, job.lease_epoch, job.attempts, job.kind,
          job.persona, job.payload
"""

_HEARTBEAT_SQL = """
UPDATE grug_rerun_job
SET lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
RETURNING request_id
"""

_COMPLETE_SQL = """
UPDATE grug_rerun_job
SET state = 'done', result = %(result)s, last_error = '',
    lease_expires_at = NULL, updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
RETURNING request_id
"""

_LOCK_LEASE_SQL = """
SELECT request_id, install_id, repo, pr_number, lane, coalesce_key,
       snapshot_order, attempts
FROM grug_rerun_job
WHERE request_id = %(request_id)s AND state = 'leased'
  AND lease_epoch = %(lease_epoch)s AND lease_expires_at > clock_timestamp()
FOR UPDATE
"""

_REAP_CANDIDATES_SQL = """
SELECT request_id, install_id, repo, pr_number, lane, coalesce_key,
       snapshot_order, attempts
FROM grug_rerun_job
WHERE state = 'leased' AND lease_expires_at <= clock_timestamp()
ORDER BY request_id
LIMIT %(limit)s
FOR UPDATE SKIP LOCKED
"""

_PENDING_SIBLING_SQL = """
SELECT request_id, snapshot_order FROM grug_rerun_job
WHERE state = 'pending'
  AND coalesce_key <> ''
  AND coalesce_key = %(coalesce_key)s
  AND install_id = %(install_id)s
  AND repo = %(repo)s
  AND pr_number = %(pr_number)s
  AND lane = %(lane)s
  AND request_id <> %(request_id)s
FOR UPDATE
"""

_MARK_SUPERSEDED_SQL = """
UPDATE grug_rerun_job
SET state = 'superseded',
    last_error = 'superseded by a newer pending snapshot',
    lease_expires_at = NULL,
    updated_at = clock_timestamp()
WHERE request_id = %(request_id)s AND state = 'pending'
RETURNING request_id
"""

_RESOLVE_LEASE_SQL = """
UPDATE grug_rerun_job
SET state = %(state)s,
    available_at = clock_timestamp() + make_interval(secs => %(retry_in_seconds)s),
    last_error = %(error)s,
    lease_expires_at = NULL,
    updated_at = clock_timestamp()
WHERE request_id = %(request_id)s
RETURNING request_id, state, attempts
"""

_STATUS_SQL = """
SELECT request_id, state, attempts, result, last_error
FROM grug_rerun_job WHERE request_id = %(request_id)s
"""

_PURGE_SQL = """
WITH old AS (
    SELECT request_id FROM grug_rerun_job
    WHERE state <> 'leased'
      AND updated_at < clock_timestamp() - make_interval(days => %(days)s)
    LIMIT %(limit)s
    FOR UPDATE SKIP LOCKED
)
DELETE FROM grug_rerun_job AS job USING old
WHERE job.request_id = old.request_id
RETURNING job.request_id
"""


@dataclass(frozen=True)
class ClaimedJob:
    """A leased job. Hand `lease_epoch` back with every later call."""

    request_id: str
    lease_epoch: int
    attempts: int
    kind: str
    persona: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class JobStatus:
    """What a reader sees. `result` is None until `state` is "done"."""

    request_id: str
    state: str  # pending | leased | done | dead | superseded
    attempts: int
    result: dict[str, Any] | None
    last_error: str


def priority_for_kind(kind: str) -> int:
    """Lower runs first: ask (0), review/rerun/action (1), learn (2)."""
    if kind not in _PRIORITY_BY_KIND:
        raise ValueError(f"kind {kind!r} is unknown")
    return _PRIORITY_BY_KIND[kind]


def lane_for(kind: str, persona: str = "elder") -> str:
    """The serialization lane. Review and rerun of one persona share a lane;
    ask, learn and action each have their own."""
    if kind not in _PRIORITY_BY_KIND:
        raise ValueError(f"kind {kind!r} is unknown")
    if kind in (KIND_REVIEW, KIND_RERUN):
        if not persona:
            raise ValueError("persona must be non-empty for a review lane")
        return f"review:{persona}"
    return kind


def enqueue_rerun_job(
    *,
    dedup_key: str,
    install_id: int,
    repo: str,
    pr_number: int,
    kind: str,
    payload: dict[str, Any],
    snapshot_order: int,
    persona: str = "elder",
    not_before: float = 0.0,
    coalesce_key: str = "",
) -> bool:
    """Store one job. True = a new row; False = this dedup key already has one.

    `snapshot_order` is the caller's order for the snapshot (its time or
    number). With a non-empty `coalesce_key`, a newer pending job marks any
    older pending job of the same pull request and group `superseded`; an
    older incoming job is stored as `superseded` at once and does not replace
    a newer pending job. A leased row is never replaced; its row is left for
    its worker. The request id check runs first, so a repeat of the same dedup
    key keeps the first row, whatever state it is in.
    """
    if not dedup_key:
        raise ValueError("dedup_key must be non-empty")
    if not repo:
        raise ValueError("repo must be non-empty")
    if isinstance(snapshot_order, bool) or not isinstance(snapshot_order, int):
        raise ValueError("snapshot_order must be an integer")
    priority = priority_for_kind(kind)
    lane = lane_for(kind, persona)
    params = {
        "request_id": dedup_key,
        "install_id": install_id,
        "repo": repo,
        "pr_number": pr_number,
        "kind": kind,
        "persona": persona,
        "lane": lane,
        "coalesce_key": coalesce_key,
        "snapshot_order": snapshot_order,
        "priority": priority,
        "payload": Json(payload),
        "not_before": float(not_before),
    }
    for attempt in range(_ENQUEUE_TRIES):
        try:
            with get_pool().connection() as conn:
                if conn.execute(_EXISTS_SQL, params).fetchone() is not None:
                    return False
                if coalesce_key:
                    if conn.execute(_NEWER_PENDING_SQL, params).fetchone() is not None:
                        row = conn.execute(_ENQUEUE_SUPERSEDED_SQL, params).fetchone()
                        return row is not None
                    conn.execute(_SUPERSEDE_SQL, params)
                row = conn.execute(_ENQUEUE_SQL, params).fetchone()
            return row is not None
        except UniqueViolation:
            # Another enqueue committed a pending row in this coalescing group
            # between our check and insert. Look again so the order decides.
            if attempt + 1 >= _ENQUEUE_TRIES:
                raise
            log.info(
                "elder_rerun_enqueue_race",
                extra={"request_id": dedup_key, "repo": repo, "pr": pr_number},
            )
    return False


def claim_rerun_job(
    *, owner: str, lease_seconds: int = LEASE_SECONDS,
) -> ClaimedJob | None:
    """Lease the due job with the highest priority (lowest number), or None
    when nothing is free.

    Lost leases go back to the queue first, so workers recover each other's
    jobs with no separate reaper running."""
    reap_expired_rerun_leases()
    for _ in range(_CLAIM_TRIES):
        try:
            with get_pool().connection() as conn:
                row = conn.execute(
                    _CLAIM_SQL, {"owner": owner, "lease_seconds": lease_seconds},
                ).fetchone()
        except UniqueViolation:
            # Another worker leased a different job of this pull request after
            # our snapshot. Look again: it is visible now.
            log.info("elder_rerun_claim_lost_pr_race")
            continue
        return ClaimedJob(*row) if row is not None else None
    return None


def heartbeat_rerun_job(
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


def complete_rerun_job(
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


def _resolve_requeue(
    conn: Any,
    row: tuple[Any, ...],
    *,
    retry_in_seconds: int,
    error: str,
) -> str:
    """Resolve a locked leased row that failed or lost its lease.

    Returns the state it received: dead at the attempts cap, superseded
    beside a newer pending snapshot, or pending. Beside an older pending
    snapshot the older row is superseded and this row becomes pending."""
    (
        request_id, install_id, repo, pr_number, lane, coalesce_key,
        snapshot_order, attempts,
    ) = row
    error = error.replace("\x00", "")
    base = {
        "request_id": request_id,
        "retry_in_seconds": retry_in_seconds,
    }
    sibling = None
    if coalesce_key:
        sibling = conn.execute(_PENDING_SIBLING_SQL, {
            "request_id": request_id,
            "install_id": install_id,
            "repo": repo,
            "pr_number": pr_number,
            "lane": lane,
            "coalesce_key": coalesce_key,
        }).fetchone()
    if sibling is not None and sibling[1] >= snapshot_order:
        conn.execute(_RESOLVE_LEASE_SQL, {
            **base, "state": "superseded",
            "error": "superseded by a newer pending snapshot",
        })
        return "superseded"
    if attempts >= MAX_ATTEMPTS:
        conn.execute(_RESOLVE_LEASE_SQL, {
            **base, "state": "dead", "error": error,
        })
        return "dead"
    if sibling is not None:
        conn.execute(_MARK_SUPERSEDED_SQL, {"request_id": sibling[0]})
    resolved = conn.execute(_RESOLVE_LEASE_SQL, {
        **base, "state": "pending", "error": error,
    }).fetchone()
    if resolved is None:
        return "gone"
    return str(resolved[1])


def fail_rerun_job(
    request_id: str, *, lease_epoch: int, error: str, retry_in_seconds: int = 0,
) -> bool:
    """Give up this attempt: the job is due again after `retry_in_seconds`,
    dead when it was the last one, or superseded when a newer pending row for
    the same pull request and coalescing group already waits. Beside an older
    pending row it becomes pending and supersedes that older row. False = the
    lease was lost."""
    params = {"request_id": request_id, "lease_epoch": lease_epoch}
    for attempt in range(_CLAIM_TRIES):
        try:
            with get_pool().connection() as conn:
                row = conn.execute(_LOCK_LEASE_SQL, params).fetchone()
                if row is None:
                    return False
                state = _resolve_requeue(
                    conn, row, retry_in_seconds=retry_in_seconds, error=error)
            _log_if_dead(row[0], state, row[7])
            return True
        except UniqueViolation:
            # A newer pending snapshot raced the requeue. Look again: the
            # retry sees it and orders the two rows by snapshot_order.
            if attempt + 1 >= _CLAIM_TRIES:
                raise
            log.info(
                "elder_rerun_fail_requeue_race",
                extra={"request_id": request_id},
            )
    return False


def reap_expired_rerun_leases() -> int:
    """Take back jobs whose worker stopped renewing: due again now, dead when
    that was the last attempt, superseded beside a newer pending snapshot, or
    pending beside an older one (which it supersedes). Returns how many were
    handled."""
    for attempt in range(_CLAIM_TRIES):
        try:
            with get_pool().connection() as conn:
                rows = conn.execute(
                    _REAP_CANDIDATES_SQL, {"limit": _SWEEP_LIMIT},
                ).fetchall()
                outcomes = []
                for row in rows:
                    state = _resolve_requeue(
                        conn, row, retry_in_seconds=0, error="lease expired")
                    outcomes.append((row[0], state, row[7]))
            for outcome in outcomes:
                _log_if_dead(*outcome)
            return len(outcomes)
        except UniqueViolation:
            if attempt + 1 >= _CLAIM_TRIES:
                raise
            log.info("elder_rerun_reap_requeue_race")
    return 0


def get_rerun_job(request_id: str) -> JobStatus | None:
    """One job's state and result, by primary key."""
    with get_pool().connection() as conn:
        row = conn.execute(_STATUS_SQL, {"request_id": request_id}).fetchone()
    return JobStatus(*row) if row is not None else None


def purge_old_rerun_jobs(*, limit: int = _SWEEP_LIMIT) -> int:
    """Delete rows untouched for RETENTION_DAYS, up to `limit` a call:
    done, dead, superseded, and pending ones no worker took. A leased row is
    never deleted. Returns how many went."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            _PURGE_SQL, {"days": RETENTION_DAYS, "limit": limit},
        ).fetchall()
    return len(rows)


def _log_if_dead(request_id: str, state: str, attempts: int) -> None:
    """The event to alert on. The dead row itself stays until retention."""
    if state == "dead":
        log.error(
            "elder_rerun_job_dead",
            extra={"request_id": request_id, "attempts": attempts},
        )
