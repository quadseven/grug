"""Payload-free, non-runnable learn enqueue observations (#2261)."""

from __future__ import annotations

from dataclasses import dataclass

from adapters.pg_base import get_pool

RETENTION_DAYS = 14
LIVE_DEDUP_SECONDS = 5 * 60
_PURGE_LIMIT = 100


@dataclass(frozen=True)
class ShadowDecision:
    decision: str
    age_seconds: float

    @property
    def live_window_expired(self) -> bool:
        return self.age_seconds > LIVE_DEDUP_SECONDS


def record_learn(
    *, dedup_key: str, install_id: int, repo: str, pr_number: int, snapshot_order: int
) -> ShadowDecision:
    """Record metadata only and return the store-style decision for this job."""
    if not dedup_key or not repo:
        raise ValueError("dedup_key and repo must be non-empty")
    if isinstance(snapshot_order, bool) or not isinstance(snapshot_order, int):
        raise TypeError("snapshot_order must be an integer")

    params = {
        "dedup_key": dedup_key,
        "install_id": install_id,
        "repo": repo,
        "pr_number": pr_number,
        "snapshot_order": snapshot_order,
    }
    with get_pool().connection() as conn:
        # Serialize decisions within the same PR lane while leaving other PRs
        # independent. Hash collisions only serialize unrelated observations.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{install_id}:{repo}:{pr_number}:learn",),
        )
        prior = conn.execute(
            "SELECT EXTRACT(EPOCH FROM (clock_timestamp() - first_seen_at)) "
            "FROM grug_learn_shadow WHERE dedup_key = %(dedup_key)s",
            params,
        ).fetchone()
        if prior is not None:
            return ShadowDecision("duplicate", float(prior[0]))

        newer = conn.execute(
            "SELECT 1 FROM grug_learn_shadow "
            "WHERE install_id = %(install_id)s AND repo = %(repo)s "
            "AND pr_number = %(pr_number)s AND superseded_at IS NULL "
            "AND snapshot_order > %(snapshot_order)s LIMIT 1",
            params,
        ).fetchone()
        conn.execute(
            "INSERT INTO grug_learn_shadow "
            "(dedup_key, install_id, repo, pr_number, kind, snapshot_order, "
            "superseded_at) VALUES (%(dedup_key)s, %(install_id)s, %(repo)s, "
            "%(pr_number)s, 'learn', %(snapshot_order)s, "
            "CASE WHEN %(newer)s THEN clock_timestamp() END)",
            {**params, "newer": newer is not None},
        )
        if newer is not None:
            decision = "superseded_by_newer"
        else:
            replaced = conn.execute(
                "UPDATE grug_learn_shadow SET superseded_at = clock_timestamp() "
                "WHERE install_id = %(install_id)s AND repo = %(repo)s "
                "AND pr_number = %(pr_number)s AND superseded_at IS NULL "
                "AND snapshot_order <= %(snapshot_order)s "
                "AND dedup_key <> %(dedup_key)s",
                params,
            ).rowcount
            decision = "replaced_by_newer" if replaced else "new"

        conn.execute(
            "WITH expired AS (SELECT dedup_key FROM grug_learn_shadow "
            "WHERE first_seen_at < clock_timestamp() - make_interval(days => %s) "
            "ORDER BY first_seen_at LIMIT %s) "
            "DELETE FROM grug_learn_shadow AS shadow USING expired "
            "WHERE shadow.dedup_key = expired.dedup_key",
            (RETENTION_DAYS, _PURGE_LIMIT),
        )
        return ShadowDecision(decision, 0.0)
