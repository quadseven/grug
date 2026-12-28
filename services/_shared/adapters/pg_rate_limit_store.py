"""Postgres-backed atomic rate-limit counters (grug#870).

Shared quota enforcement across ALL grug replicas (grug-webhook and
grug-consumer, 2 pods each per the k8s manifests' `replicas: 2`) via the
SAME grug_kv single-table store every other idempotency claim in this
codebase uses (see pg_install_store.py's module docstring for the
layout). An in-process token bucket cannot work here: a provider-
published cap like OpenRouter's free-tier ceiling is ACCOUNT-WIDE, not
per-process, so N independently-bucketed replicas would each permit up
to the full limit on their own - Nx the real ceiling - and the overshoot
would surface only as silent 429s from the provider.

All operations reuse the shared `pg_base.get_pool()` connection pool
(`GRUG_PG_POOL_MAX`, default 5) instead of opening unpooled connections
per request. Each checked bucket runs a single atomic CTE:
`INSERT INTO grug_kv ... ON CONFLICT (pk, sk) DO UPDATE ... WHERE count
< limit RETURNING count`, paired with a `UNION ALL` fallback branch that
returns `(admitted=False, count)` on rejection without a separate peek
round-trip. Under PostgreSQL `READ COMMITTED`, `ON CONFLICT DO UPDATE`
waits for concurrent writers on the same `(pk, sk)` key and re-evaluates
the `WHERE` predicate against the latest committed tuple. Earlier
versions of this upsert shape over-admitted under concurrent load
(including when using `ConnectionPool`, when #875 moved off the pool
before #877 identified that real-clock `maybe_purge_expired` racing
against a stale `now`-derived TTL was deleting and resetting rows
mid-window). With real-wall-clock TTL anchoring in place, the 40-thread
and 16-process concurrency tests in `services/api/tests/test_pg_stores.py`
pin the corrected behavior over `pg_base.get_pool()`.

#877: row TTLs are anchored to the REAL wall clock rather than the
caller-supplied `now` timestamp. `pg_base.maybe_purge_expired` runs once
per process-hour and deletes any `grug_kv` row whose `ttl` is at or
before Postgres's `now()`. Pinning `now` to a historical constant in
tests (or replaying an old timestamp) still places the bucket key
(`MIN#...`/`DAY#...`) in the right logical window, while anchoring `ttl`
to the real clock prevents a concurrent purge from deleting an active
counter mid-window and resetting it to 0.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg

from adapters import pg_base
from adapters.pg_base import get_pool

log = logging.getLogger("grug.adapters.pg_rate_limit_store")

# Small buffer past a window's natural expiry so a slow reader can never
# race the opportunistic hourly purge (pg_base.maybe_purge_expired) mid-
# window. The purge is what actually reclaims the row afterward; this TTL
# only has to outlive the window it counts, not be exact.
_WINDOW_TTL_SLACK_SECONDS = 120

_MINUTES_PER_DAY = 1440

_ATOMIC_INCREMENT_SQL = """
WITH upserted AS (
    INSERT INTO grug_kv (pk, sk, data, ttl)
    VALUES (%(pk)s, %(sk)s, jsonb_build_object('count', 1), %(ttl)s)
    ON CONFLICT (pk, sk) DO UPDATE
    SET data = grug_kv.data || jsonb_build_object(
            'count', COALESCE((grug_kv.data->>'count')::int, 0) + 1
        ),
        ttl = %(ttl)s
    WHERE COALESCE((grug_kv.data->>'count')::int, 0) < %(limit)s
    RETURNING (data->>'count')::int AS count
)
SELECT true AS admitted, count FROM upserted
UNION ALL
SELECT false AS admitted, COALESCE((data->>'count')::int, 0) AS count
FROM grug_kv
WHERE pk = %(pk)s AND sk = %(sk)s
  AND NOT EXISTS (SELECT 1 FROM upserted)
LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class ReservationResult:
    """Outcome of one `try_reserve_slot` attempt.

    `minute_count`/`day_count` are the counters AS OF this attempt (best
    effort: the post-increment value when admitted, or the current count
    from the atomic statement on rejection; `day_count` is 0 when the day
    bucket is skipped or not reached after a minute rejection). Callers
    use them for utilization telemetry, never for a second admission
    decision (the reservation itself already made the only decision that
    matters).
    """

    admitted: bool
    minute_count: int
    day_count: int


def _minute_bucket(ts: datetime) -> int:
    return int(ts.timestamp() // 60)


def _day_bucket(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d")


def _try_increment(
    conn: psycopg.Connection,
    pk: str,
    sk: str,
    limit: int,
    ttl: int,
) -> tuple[bool, int]:
    """Atomically admit ONE more call into the (pk, sk) counter iff
    `count < limit`, returning `(True, post_increment_count)` when
    admitted or `(False, current_count)` when already at capacity.

    Guards `limit <= 0` before running the upsert so disabled limits
    never insert or mutate rows. Under `READ COMMITTED`, if a concurrent
    insert commits after this statement's snapshot starts and fills the
    bucket, `upserted` is empty and the fallback `SELECT` sees no row;
    falling back to `limit` preserves a sensible rejection count.
    """
    if limit <= 0:
        return False, 0
    row = conn.execute(
        _ATOMIC_INCREMENT_SQL,
        {"pk": pk, "sk": sk, "limit": limit, "ttl": ttl},
    ).fetchone()
    if row is None:
        return False, limit
    admitted = bool(row[0])
    count = int(row[1]) if row[1] is not None else limit
    if not admitted:
        return False, max(count, limit)
    return True, count


def try_reserve_slot(
    *,
    name: str,
    minute_limit: int,
    day_limit: int | None = None,
    now: datetime | None = None,
) -> ReservationResult:
    """Attempt to admit one call under the per-minute ceiling and
    (optionally) per-day ceiling for the named account-wide limiter.

    `name` scopes the counters (e.g. "openrouter_free") so a second
    limiter sharing this store never collides with this one's rows.
    When `day_limit` is `None` or `day_limit >= minute_limit * 1440`,
    the day bucket is skipped and `day_count` is returned as 0.

    When both windows are active, admission requires BOTH to have room;
    the two checks are committed as separate atomic statements (minute,
    then day) on the same checked-out pooled connection, not one joint
    transaction. If the minute check succeeds but the day check then
    rejects, the minute counter is left incremented - deliberately: the
    day cap being the binding constraint means that minute slot was never
    going to be usable by anyone else in THAT window either, so the
    "waste" is not observable as an incorrect admission anywhere. This
    does NOT weaken the per-window guarantee: each `_try_increment` call
    independently and correctly enforces its OWN limit, so the total ever
    admitted for a given window can never exceed that window's limit.
    """
    if minute_limit <= 0 or (day_limit is not None and day_limit <= 0):
        return ReservationResult(admitted=False, minute_count=0, day_count=0)

    ts = now or datetime.now(timezone.utc)
    pk = f"RATELIMIT#{name}"
    minute_sk = f"MIN#{_minute_bucket(ts)}"
    # TTL is a REAL-wall-clock purge deadline, deliberately NOT derived from
    # `ts` - see the module docstring's grug#877 paragraph for why anchoring
    # it to a caller-supplied `now` let `pg_base.maybe_purge_expired` treat
    # an actively-contended row as already reclaimable and delete it out
    # from under this function. The bucket keys just above still use `ts`,
    # so a replayed/simulated `now` still lands in the right logical window.
    real_now = datetime.now(timezone.utc).timestamp()
    minute_ttl = int(real_now) + 60 + _WINDOW_TTL_SLACK_SECONDS
    day_ttl = int(real_now) + 2 * 86400

    pg_base.maybe_purge_expired()

    with get_pool().connection() as conn:
        minute_admitted, minute_count = _try_increment(
            conn, pk, minute_sk, minute_limit, minute_ttl,
        )
        conn.commit()
        if not minute_admitted:
            return ReservationResult(
                admitted=False,
                minute_count=minute_count,
                day_count=0,
            )
        if day_limit is None or day_limit >= minute_limit * _MINUTES_PER_DAY:
            return ReservationResult(
                admitted=True,
                minute_count=minute_count,
                day_count=0,
            )
        day_sk = f"DAY#{_day_bucket(ts)}"
        day_admitted, day_count = _try_increment(
            conn, pk, day_sk, day_limit, day_ttl,
        )
        conn.commit()

    return ReservationResult(
        admitted=day_admitted,
        minute_count=minute_count,
        day_count=day_count,
    )


def try_reserve_day_slot(*, name: str, day_limit: int, now: datetime | None = None) -> bool:
    """Atomically admit one call into `name`'s UTC-day window iff it holds
    fewer than `day_limit`. Uses the same single-statement upsert over
    the shared pool as `try_reserve_slot`, with no minute window:
    concurrent callers can never admit more than `day_limit` between them."""
    if day_limit <= 0:
        return False
    ts = now or datetime.now(timezone.utc)
    day_ttl = int(datetime.now(timezone.utc).timestamp()) + 2 * 86400
    pg_base.maybe_purge_expired()
    with get_pool().connection() as conn:
        admitted, _ = _try_increment(
            conn, f"RATELIMIT#{name}", f"DAY#{_day_bucket(ts)}", day_limit, day_ttl,
        )
        conn.commit()
    return admitted


def release_day_slot(*, name: str, now: datetime) -> None:
    """Give back one slot `try_reserve_day_slot` admitted at `now`, for a
    call that was never billed. One atomic decrement that never goes below
    zero; `now` is the reservation's time, so the slot returns to its day."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            UPDATE grug_kv
            SET data = data || jsonb_build_object(
                'count', GREATEST(COALESCE((data->>'count')::int, 0) - 1, 0))
            WHERE pk = %(pk)s AND sk = %(sk)s
            """,
            {"pk": f"RATELIMIT#{name}", "sk": f"DAY#{_day_bucket(now)}"},
        )
