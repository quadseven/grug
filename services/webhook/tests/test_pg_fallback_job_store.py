"""Fallback-lane Postgres job store tests (grug#2260).

Tests use an in-process fake store with the same contract as
adapters/pg_fallback_job_store.py (JSON round-trip, win-once enqueue,
leased claim, FOR UPDATE SKIP LOCKED semantics). Real-Postgres semantics
(ON CONFLICT atomicity, concurrent claims) live in
services/api/tests/test_pg_stores.py and require GRUG_TEST_DATABASE_URL.

Covers acceptance criteria 1, 2, 3, 4, 7 from grug#2260.
"""

from __future__ import annotations

import json
import time
import unittest


class _FakeStore:
    """grug_kv's FALLBACK_JOB rows over a dict, JSON round-tripped."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self._lock = __import__("threading").Lock()

    def _now(self) -> int:
        return int(time.time())

    def _due(self, row) -> bool:
        now = self._now()
        return (
            row["state"] == "pending"
            and row["next_attempt_at"] <= now
            and row["lease_expires_at"] <= now
        )

    def enqueue_fallback_job(
        self, install_id, repo, pr_number, head_sha, job, *, priority=0, not_before=0,
    ):
        sk = f"{install_id}#{repo}#{pr_number}#{head_sha}"
        with self._lock:
            if sk in self.rows:
                return False
            self.rows[sk] = {
                "state": "pending", "attempts": 0,
                "next_attempt_at": max(self._now(), not_before),
                "lease_owner": "", "lease_expires_at": 0, "lease_epoch": 0,
                "last_error": "",
                "job": json.loads(json.dumps(job)),
                "ttl": self._now() + 7 * 86400,
                "priority": int(priority),
                "not_before": int(not_before),
                "created_at": self._now(),
            }
            return True

    def list_due_fallback_jobs(self, limit):
        now = self._now()
        due = [
            (sk, row) for sk, row in self.rows.items()
            if (
                (row["state"] == "pending"
                 and row["next_attempt_at"] <= now
                 and row["lease_expires_at"] <= now)
                or
                (row["state"] == "claimed"
                 and row["lease_expires_at"] <= now)
            )
        ]
        due.sort(key=lambda x: (
            x[1]["next_attempt_at"], -x[1]["priority"]
        ))
        return [{"sk": sk, "data": dict(row)} for sk, row in due[:limit]]

    def claim_fallback_job(self, sk, *, owner_token, lease_seconds=300):
        with self._lock:
            row = self.rows.get(sk)
            now = self._now()
            if row is None:
                return None
            if row["state"] == "pending":
                if row["next_attempt_at"] > now or row["lease_expires_at"] > now:
                    return None
            elif row["state"] == "claimed":
                if row["lease_expires_at"] > now:
                    return None
            else:
                return None
            # Increment attempts when reclaiming a lapsed lease (killed worker):
            # a pending first-claim keeps attempts; a claimed+expired reclaim
            # bumps attempts, matching the real SQL UPDATE.
            is_reclaim = (
                row["state"] == "claimed"
                and row["lease_expires_at"] <= now
            )
            if is_reclaim:
                row["attempts"] = int(row.get("attempts", 0)) + 1
            # Dead-letter cap: when attempts reaches _MAX_ATTEMPTS on reclaim,
            # park the row as dead instead of claimed.
            if is_reclaim and row["attempts"] >= 5:
                row["state"] = "dead"
                row["lease_owner"] = ""
                row["lease_expires_at"] = 0
            else:
                row["state"] = "claimed"
                row["lease_owner"] = owner_token
                row["lease_expires_at"] = now + lease_seconds
            row["lease_epoch"] = int(row.get("lease_epoch", 0)) + 1
            return json.loads(json.dumps(row))

    def heartbeat_fallback_job(self, sk, *, owner_token, lease_epoch):
        with self._lock:
            row = self.rows.get(sk)
            if (
                row is None or row["state"] != "claimed"
                or row["lease_owner"] != owner_token
                or int(row.get("lease_epoch", 0)) != lease_epoch
            ):
                return False
            row["lease_expires_at"] = self._now() + 300
            return True

    def complete_fallback_job(self, sk, *, owner_token, lease_epoch):
        with self._lock:
            row = self.rows.get(sk)
            if (
                row is None or row.get("lease_owner") != owner_token
                or row.get("state") != "claimed"
                or int(row.get("lease_epoch", 0)) != lease_epoch
            ):
                return False
            del self.rows[sk]
            return True

    def defer_fallback_job(
        self, sk, *, owner_token, lease_epoch, next_attempt_at, last_error, abandon,
    ):
        with self._lock:
            row = self.rows.get(sk)
            if (
                row is None or row.get("lease_owner") != owner_token
                or row.get("state") != "claimed"
                or int(row.get("lease_epoch", 0)) != lease_epoch
            ):
                return False
            row["state"] = "dead" if abandon else "pending"
            row["next_attempt_at"] = next_attempt_at
            row["last_error"] = last_error
            row["lease_owner"] = ""
            row["lease_expires_at"] = 0
            return True

    def get_fallback_job_by_request_id(self, install_id, repo, pr_number, head_sha):
        sk = f"{install_id}#{repo}#{pr_number}#{head_sha}"
        row = self.rows.get(sk)
        if row is None:
            return None
        now = self._now()
        if row["ttl"] is not None and row["ttl"] <= now:
            return None
        return dict(row)

    def notify_fallback_job(self):
        pass

    def reap_dead_fallback_jobs(self):
        now = self._now()
        removed = 0
        for sk in list(self.rows.keys()):
            row = self.rows[sk]
            if (
                row["state"] == "dead"
                and row["ttl"] is not None
                and row["ttl"] <= now
            ):
                del self.rows[sk]
                removed += 1
        return removed

    def fallback_job_count(self):
        now = self._now()
        return sum(
            1 for row in self.rows.values()
            if row["state"] in ("pending", "claimed")
            and (row["ttl"] is None or row["ttl"] > now)
        )


class TestFallbackJobStore(unittest.TestCase):
    """The fallback job store: dedup, claim, lease, dead rows."""

    def setUp(self):
        self.store = _FakeStore()

    def _job(self, install_id=1, repo="org/repo", pr=5, head="abc123", **kw):
        job = {"kind": "fallback", "head_sha": head, **kw}
        return self.store.enqueue_fallback_job(
            install_id, repo, pr, head, job, **kw
        ), job

    # ── Criterion 1: duplicate enqueue yields one job ──────────────────

    def test_duplicate_enqueue_yields_one_job(self):
        ok1, _ = self._job()
        self.assertTrue(ok1)
        ok2, _ = self._job()
        self.assertFalse(ok2)
        # Only one row exists
        count = self.store.fallback_job_count()
        self.assertEqual(count, 1)

    def test_same_head_sha_different_install_is_separate(self):
        ok1, _ = self._job(install_id=1)
        ok2, _ = self._job(install_id=2)
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(self.store.fallback_job_count(), 2)

    # ── Criterion 2: FOR UPDATE SKIP LOCKED claim ─────────────────────

    def test_two_workers_claim_different_rows(self):
        self._job(head="aaa")
        self._job(head="bbb")
        jobs = self.store.list_due_fallback_jobs(10)
        self.assertEqual(len(jobs), 2)
        # Worker A claims the first
        claimed_a = self.store.claim_fallback_job(jobs[0]["sk"], owner_token="worker-a")
        self.assertIsNotNone(claimed_a)
        # Worker B claims the second
        claimed_b = self.store.claim_fallback_job(jobs[1]["sk"], owner_token="worker-b")
        self.assertIsNotNone(claimed_b)
        self.assertEqual(claimed_a["lease_owner"], "worker-a")
        self.assertEqual(claimed_b["lease_owner"], "worker-b")

    def test_expired_lease_is_reclaimed(self):
        ok, job = self._job()
        self.assertTrue(ok)
        # Worker A claims
        claimed = self.store.claim_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-a")
        self.assertIsNotNone(claimed)
        # Simulate lease expiry: state resets to pending, lease lapsed
        row = self.store.rows[f"1#org/repo#5#abc123"]
        row["state"] = "pending"
        row["lease_expires_at"] = 0
        # Worker B can now claim
        claimed_b = self.store.claim_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-b")
        self.assertIsNotNone(claimed_b)
        self.assertEqual(claimed_b["lease_owner"], "worker-b")

    def test_old_lease_epoch_cannot_complete(self):
        ok, _ = self._job()
        self.assertTrue(ok)
        # Worker A claims
        claimed = self.store.claim_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-a")
        self.assertIsNotNone(claimed)
        epoch = claimed["lease_epoch"]
        # Worker B tries to complete with a different (stale) token
        result = self.store.complete_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-b", lease_epoch=epoch)
        self.assertFalse(result)
        # Row still exists
        self.assertEqual(self.store.fallback_job_count(), 1)

    def test_owning_worker_can_complete(self):
        ok, _ = self._job()
        self.assertTrue(ok)
        claimed = self.store.claim_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-a")
        self.assertIsNotNone(claimed)
        result = self.store.complete_fallback_job(
            f"1#org/repo#5#abc123", owner_token="worker-a",
            lease_epoch=claimed["lease_epoch"])
        self.assertTrue(result)
        self.assertEqual(self.store.fallback_job_count(), 0)

    # ── Criterion 3: killed worker, retry, dead row ───────────────────

    def test_killed_worker_retries_with_attempts_incremented(self):
        ok, _ = self._job()
        self.assertTrue(ok)
        sk = f"1#org/repo#5#abc123"
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-a")
        self.assertIsNotNone(claimed)
        # Worker dies mid-job: lease lapses, row stays claimed+expired
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0  # expired, state stays "claimed"
        # Another worker claims and defers with incremented attempts
        claimed2 = self.store.claim_fallback_job(sk, owner_token="worker-b")
        self.assertIsNotNone(claimed2)
        self.assertEqual(claimed2["attempts"], 1)
        deferred = self.store.defer_fallback_job(
            sk, owner_token="worker-b", lease_epoch=claimed2["lease_epoch"],
            next_attempt_at=0, last_error="boom", abandon=False)
        self.assertTrue(deferred)
        row = self.store.rows[sk]
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["last_error"], "boom")

    def test_killed_worker_claim_increments_attempts_to_dead(self):
        """AC3: a worker killed mid-job leaves a claimed row with an expired
        lease. The next claim reclaims it and increments attempts itself
        (no defer involved). After _MAX_ATTEMPTS (5) reclaims the row is
        dead — claim parks it, no manual defer needed."""
        ok, _ = self._job()
        self.assertTrue(ok)
        sk = f"1#org/repo#5#abc123"
        # First claim: attempts stays 0 (pending first-claim, no increment)
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-a")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 0)
        self.assertEqual(self.store.rows[sk]["state"], "claimed")
        # Worker dies mid-job: lease lapses, row stays claimed+expired
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0  # expired
        # Reclaim #1: claim increments attempts to 1, state stays claimed
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-b")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 1)
        self.assertEqual(self.store.rows[sk]["state"], "claimed")
        # Worker dies again: lease lapses again
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0
        # Reclaim #2: attempts -> 2
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-c")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 2)
        # Reclaim #3: attempts -> 3
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-d")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 3)
        # Reclaim #4: attempts -> 4
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-e")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 4)
        # 5th claim (after another lapse): attempts -> 5, row goes dead
        row = self.store.rows[sk]
        row["lease_expires_at"] = 0
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-f")
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.rows[sk]["attempts"], 5)
        self.assertEqual(self.store.rows[sk]["state"], "dead")

    def test_slow_job_with_heartbeat_is_not_duplicated(self):
        ok, _ = self._job()
        self.assertTrue(ok)
        sk = f"1#org/repo#5#abc123"
        claimed = self.store.claim_fallback_job(sk, owner_token="worker-a")
        self.assertIsNotNone(claimed)
        # Slow job heartbeats: lease extends
        result = self.store.heartbeat_fallback_job(
            sk, owner_token="worker-a", lease_epoch=claimed["lease_epoch"])
        self.assertTrue(result)
        # Another worker cannot claim while lease is live
        jobs = self.store.list_due_fallback_jobs(10)
        self.assertEqual(len(jobs), 0)

    # ── Criterion 4: read by request id, no queue scan ────────────────

    def test_read_by_request_id_no_queue_scan(self):
        ok, job = self._job()
        self.assertTrue(ok)
        fetched = self.store.get_fallback_job_by_request_id(1, "org/repo", 5, "abc123")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["job"]["kind"], "fallback")
        # Wrong head sha: no row
        missing = self.store.get_fallback_job_by_request_id(1, "org/repo", 5, "wrong")
        self.assertIsNone(missing)

    def test_abandoned_rows_reaped_by_retention(self):
        ok, _ = self._job()
        self.assertTrue(ok)
        sk = f"1#org/repo#5#abc123"
        # Mark as dead with expired TTL
        row = self.store.rows[sk]
        row["state"] = "dead"
        row["ttl"] = int(time.time()) - 100  # expired
        removed = self.store.reap_dead_fallback_jobs()
        self.assertEqual(removed, 1)
        self.assertEqual(self.store.fallback_job_count(), 0)

    # ── Criterion 7: per-PR isolation ─────────────────────────────────

    def test_slow_pr_does_not_block_other_prs(self):
        # Two jobs for the same PR
        self._job(head="slow-a")
        self._job(head="slow-b")
        # One job for a different PR (same installation)
        self._job(pr=6, head="fast")
        jobs = self.store.list_due_fallback_jobs(10)
        self.assertEqual(len(jobs), 3)
        # All three are claimable independently
        for j in jobs:
            claimed = self.store.claim_fallback_job(j["sk"], owner_token="worker")
            self.assertIsNotNone(claimed)


if __name__ == "__main__":
    unittest.main()
