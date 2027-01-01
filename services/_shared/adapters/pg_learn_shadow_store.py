"""Payload-free, non-runnable learn enqueue observations (#2261)."""

from __future__ import annotations

from dataclasses import dataclass

from adapters.pg_base import get_pool

RETENTION_DAYS = 14
LIVE_DEDUP_SECONDS = 5 * 60
_PURGE_LIMIT = 100
_CONNECT_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class ShadowDecision:
    decision: str
    age_seconds: float

    @property
    def live_window_expired(self) -> bool:
        return self.age_seconds > LIVE_DEDUP_SECONDS


def record_learn(
    *, dedup_key: str, install_id: int, repo: str, pr_number: int
) -> ShadowDecision:
    """Record metadata only and return the store-style decision for this job."""
    if not dedup_key or not repo:
        raise ValueError("dedup_key and repo must be non-empty")

    params = {
        "dedup_key": dedup_key,
        "install_id": install_id,
        "repo": repo,
        "pr_number": pr_number,
    }
    with get_pool().connection(timeout=_CONNECT_TIMEOUT_SECONDS) as conn:
        conn.execute("SET LOCAL statement_timeout = '5s'")
        for _attempt in range(3):
            inserted = conn.execute(
                "INSERT INTO grug_learn_shadow "
                "(dedup_key, install_id, repo, pr_number, kind) "
                "VALUES (%(dedup_key)s, %(install_id)s, %(repo)s, %(pr_number)s, 'learn') "
                "ON CONFLICT (dedup_key) DO NOTHING RETURNING first_seen_at",
                params,
            ).fetchone()
            if inserted is not None:
                decision = ShadowDecision("new", 0.0)
                break
            prior = conn.execute(
                "SELECT EXTRACT(EPOCH FROM (clock_timestamp() - first_seen_at)) "
                "FROM grug_learn_shadow WHERE dedup_key = %(dedup_key)s",
                params,
            ).fetchone()
            if prior is not None:
                decision = ShadowDecision("duplicate", float(prior[0]))
                break
        else:
            raise RuntimeError("learn shadow key changed during bounded lookup")

        conn.execute(
            "WITH expired AS (SELECT dedup_key FROM grug_learn_shadow "
            "WHERE first_seen_at < clock_timestamp() - make_interval(days => %s) "
            "ORDER BY first_seen_at LIMIT %s) "
            "DELETE FROM grug_learn_shadow AS shadow USING expired "
            "WHERE shadow.dedup_key = expired.dedup_key",
            (RETENTION_DAYS, _PURGE_LIMIT),
        )
        return decision
