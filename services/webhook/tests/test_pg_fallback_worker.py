"""Tests for pg_fallback_worker (#2260): claim/complete, failure retry, and
Postgres switchover reconnect with no lost or duplicated completion."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg

from adapters.pg_fallback_job_store import ClaimedJob
from pg_fallback_worker import FallbackPgWorker


@dataclass
class _Row:
    request_id: str
    payload: dict[str, Any]
    state: str = "pending"
    attempts: int = 0
    lease_epoch: int = 0
    result: dict[str, Any] | None = None
    last_error: str = ""
    completions: int = 0


class _SwitchoverStore:
    """In-memory double of pg_fallback_job_store with epoch fencing and
    injectable psycopg.OperationalError to simulate a Postgres primary
    switchover mid-poll and mid-lease."""

    def __init__(self) -> None:
        self.rows: dict[str, _Row] = {}
        self.fail_next_claims = 0
        self.fail_next_completes = 0
        self.resets = 0

    def add(self, request_id: str, payload: dict[str, Any]) -> None:
        self.rows[request_id] = _Row(request_id=request_id, payload=payload)

    def expire_all_leases(self) -> None:
        for row in self.rows.values():
            if row.state == "leased":
                row.state = "pending"

    def reset_pool(self) -> None:
        self.resets += 1

    def claim_fallback_job(self, *, owner: str, lease_seconds: int = 120) -> ClaimedJob | None:
        if self.fail_next_claims > 0:
            self.fail_next_claims -= 1
            raise psycopg.OperationalError("terminating connection due to administrator command")
        for row in self.rows.values():
            if row.state == "pending":
                row.state = "leased"
                row.attempts += 1
                row.lease_epoch += 1
                return ClaimedJob(
                    request_id=row.request_id,
                    lease_epoch=row.lease_epoch,
                    attempts=row.attempts,
                    payload=row.payload,
                )
        return None

    def complete_fallback_job(
        self, request_id: str, *, lease_epoch: int, result: dict[str, Any],
    ) -> bool:
        if self.fail_next_completes > 0:
            self.fail_next_completes -= 1
            # Simulate primary switchover dropping the connection before commit
            # and the lease expiring so another claim can take over.
            self.expire_all_leases()
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        row = self.rows.get(request_id)
        if not row or row.state != "leased" or row.lease_epoch != lease_epoch:
            return False
        row.state = "done"
        row.result = result
        row.completions += 1
        return True

    def fail_fallback_job(
        self,
        request_id: str,
        *,
        lease_epoch: int,
        error: str,
        retry_in_seconds: int = 30,
        max_attempts: int = 5,
    ) -> str | None:
        row = self.rows.get(request_id)
        if not row or row.state != "leased" or row.lease_epoch != lease_epoch:
            return None
        row.last_error = error
        row.state = "dead" if row.attempts >= max_attempts else "pending"
        return row.state


def test_worker_claims_and_completes_job():
    store = _SwitchoverStore()
    store.add("req-1", {"repo": "a/b", "pr_number": 1})
    worker = FallbackPgWorker(
        owner="worker-1",
        handler=lambda job: {"ok": True, "id": job.request_id},
        store=store,
        reset_pool=store.reset_pool,
    )
    assert worker.step() is True
    assert store.rows["req-1"].state == "done"
    assert store.rows["req-1"].completions == 1
    assert store.rows["req-1"].result == {"ok": True, "id": "req-1"}
    assert worker.step() is False


def test_worker_reconnects_after_postgres_switchover_with_no_lost_or_duplicated_completion():
    store = _SwitchoverStore()
    store.add("req-switch", {"repo": "a/b", "pr_number": 9})
    # Drop the first claim (primary shutting down) and the first complete
    # (connection severed mid-lease during failover).
    store.fail_next_claims = 1
    store.fail_next_completes = 1
    worker = FallbackPgWorker(
        owner="worker-1",
        handler=lambda job: {"verdict": "approved", "attempt": job.attempts},
        store=store,
        reset_pool=store.reset_pool,
    )

    # Step 1: claim hits OperationalError -> pool reset, returns False, job stays pending.
    assert worker.step() is False
    assert store.resets == 1
    assert store.rows["req-switch"].state == "pending"

    # Step 2: claim succeeds (epoch 1), handler runs, complete hits OperationalError ->
    # pool reset, lease expires for reclaim, zero completions recorded yet.
    assert worker.step() is False
    assert store.resets == 2
    assert store.rows["req-switch"].completions == 0

    # Step 3: worker reconnects, reclaims (epoch 2), and completes cleanly once.
    assert worker.step() is True
    row = store.rows["req-switch"]
    assert row.state == "done"
    assert row.attempts == 2
    assert row.lease_epoch == 2
    assert row.completions == 1
    # Stale epoch 1 can no longer complete or duplicate the job.
    assert store.complete_fallback_job("req-switch", lease_epoch=1, result={"stale": True}) is False
    assert row.completions == 1


def test_worker_fails_job_on_handler_exception():
    store = _SwitchoverStore()
    store.add("req-err", {"repo": "a/b", "pr_number": 2})

    def _boom(_job: ClaimedJob) -> dict[str, Any]:
        raise ValueError("model timeout")

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_boom,
        store=store,
        reset_pool=store.reset_pool,
    )
    assert worker.step() is True
    row = store.rows["req-err"]
    assert row.state == "pending"
    assert "ValueError: model timeout" in row.last_error
