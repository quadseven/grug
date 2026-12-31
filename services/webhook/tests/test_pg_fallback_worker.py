"""Tests for pg_fallback_worker (#2260): heartbeat lease renewal, claim/complete,
failure retry, non-disconnect error propagation, and Postgres switchover
reconnect with no lost or duplicated completion."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest

from adapters.pg_fallback_job_store import ClaimedJob
from pg_fallback_worker import FallbackPgWorker


@dataclass
class _Row:
    request_id: str
    payload: dict[str, Any]
    state: str = "pending"
    attempts: int = 0
    lease_epoch: int = 0
    lease_expires_monotonic: float = 0.0
    result: dict[str, Any] | None = None
    last_error: str = ""
    completions: int = 0


class _SwitchoverStore:
    """In-memory double of pg_fallback_job_store with real monotonic lease
    expiry, epoch fencing, and injectable psycopg.OperationalError to simulate
    a Postgres primary switchover mid-poll and mid-lease."""

    def __init__(self) -> None:
        self.rows: dict[str, _Row] = {}
        self.fail_next_claims = 0
        self.fail_next_completes = 0
        self.heartbeat_returns_false = False
        self.heartbeat_calls = 0
        self.complete_calls = 0
        self.resets = 0
        self.claim_error: Exception | None = None
        self.complete_error: Exception | None = None

    def add(self, request_id: str, payload: dict[str, Any]) -> None:
        self.rows[request_id] = _Row(request_id=request_id, payload=payload)

    def expire_all_leases(self) -> None:
        for row in self.rows.values():
            if row.state == "leased":
                row.state = "pending"
                row.lease_expires_monotonic = 0.0

    def reset_pool(self) -> None:
        self.resets += 1

    def claim_fallback_job(self, *, owner: str, lease_seconds: int = 120) -> ClaimedJob | None:
        if self.claim_error is not None:
            raise self.claim_error
        if self.fail_next_claims > 0:
            self.fail_next_claims -= 1
            raise psycopg.OperationalError("terminating connection due to administrator command")
        now = time.monotonic()
        for row in self.rows.values():
            if row.state == "leased" and row.lease_expires_monotonic <= now:
                row.state = "pending"
            if row.state == "pending":
                row.state = "leased"
                row.attempts += 1
                row.lease_epoch += 1
                row.lease_expires_monotonic = now + lease_seconds
                return ClaimedJob(
                    request_id=row.request_id,
                    lease_epoch=row.lease_epoch,
                    attempts=row.attempts,
                    payload=row.payload,
                )
        return None

    def heartbeat_fallback_job(
        self, request_id: str, *, lease_epoch: int, lease_seconds: int = 120,
    ) -> bool:
        self.heartbeat_calls += 1
        if self.heartbeat_returns_false:
            return False
        now = time.monotonic()
        row = self.rows.get(request_id)
        if (
            not row
            or row.state != "leased"
            or row.lease_epoch != lease_epoch
            or row.lease_expires_monotonic <= now
        ):
            return False
        row.lease_expires_monotonic = now + lease_seconds
        return True

    def complete_fallback_job(
        self, request_id: str, *, lease_epoch: int, result: dict[str, Any],
    ) -> bool:
        self.complete_calls += 1
        if self.complete_error is not None:
            raise self.complete_error
        if self.fail_next_completes > 0:
            self.fail_next_completes -= 1
            self.expire_all_leases()
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        now = time.monotonic()
        row = self.rows.get(request_id)
        if (
            not row
            or row.state != "leased"
            or row.lease_epoch != lease_epoch
            or row.lease_expires_monotonic <= now
        ):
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
    ) -> bool:
        now = time.monotonic()
        row = self.rows.get(request_id)
        if (
            not row
            or row.state != "leased"
            or row.lease_epoch != lease_epoch
            or row.lease_expires_monotonic <= now
        ):
            return False
        row.last_error = error
        row.state = "dead" if row.attempts >= max_attempts else "pending"
        return True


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


def test_heartbeat_keeps_slow_job_alive_past_short_lease():
    store = _SwitchoverStore()
    store.add("req-slow", {"repo": "a/b", "pr_number": 10})
    runs = 0

    def _slow_handler(job: ClaimedJob) -> dict[str, Any]:
        nonlocal runs
        runs += 1
        time.sleep(0.35)
        return {"ok": True, "id": job.request_id}

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_slow_handler,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=0.2,
        heartbeat_interval_seconds=0.06,
    )
    assert worker.step() is True
    assert runs == 1
    assert store.heartbeat_calls >= 2
    assert store.rows["req-slow"].state == "done"
    assert store.rows["req-slow"].completions == 1


def test_lost_lease_during_heartbeat_discards_result_and_returns_false():
    store = _SwitchoverStore()
    store.add("req-lost", {"repo": "a/b", "pr_number": 11})
    store.heartbeat_returns_false = True

    def _handler(_job: ClaimedJob) -> dict[str, Any]:
        time.sleep(0.12)
        return {"should": "be-discarded"}

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_handler,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=5,
        heartbeat_interval_seconds=0.03,
    )
    assert worker.step() is False
    assert store.heartbeat_calls >= 1
    assert store.complete_calls == 0
    assert store.rows["req-lost"].state != "done"
    assert store.rows["req-lost"].result is None


def test_claim_on_a_read_only_server_resets_pool_and_returns_false():
    store = _SwitchoverStore()
    store.claim_error = psycopg.errors.ReadOnlySqlTransaction(
        "cannot execute UPDATE in a read-only transaction")
    worker = FallbackPgWorker(
        owner="worker-1",
        handler=lambda _job: {"ok": True},
        store=store,
        reset_pool=store.reset_pool,
    )
    assert worker.step() is False
    assert store.resets == 1


def test_heartbeat_on_a_read_only_server_resets_pool_and_keeps_job():
    store = _SwitchoverStore()
    store.add("req-ro", {"repo": "a/b", "pr_number": 16})
    calls = 0
    real_heartbeat = store.heartbeat_fallback_job

    def _read_only_once(request_id: str, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise psycopg.errors.ReadOnlySqlTransaction(
                "cannot execute UPDATE in a read-only transaction")
        return real_heartbeat(request_id, **kwargs)

    store.heartbeat_fallback_job = _read_only_once  # type: ignore[method-assign]

    def _handler(_job: ClaimedJob) -> dict[str, Any]:
        time.sleep(0.15)
        return {"ok": True}

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_handler,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=5,
        heartbeat_interval_seconds=0.03,
    )
    assert worker.step() is True
    assert store.resets == 1
    assert store.rows["req-ro"].state == "done"
    assert store.rows["req-ro"].completions == 1


def test_refused_complete_returns_false():
    store = _SwitchoverStore()
    store.add("req-stale", {"repo": "a/b", "pr_number": 12})

    def _handler(_job: ClaimedJob) -> dict[str, Any]:
        # Lease expires right before complete runs.
        store.expire_all_leases()
        return {"stale": True}

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_handler,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=120,
        heartbeat_interval_seconds=60,
    )
    assert worker.step() is False
    assert store.rows["req-stale"].completions == 0


def test_worker_reconnects_after_postgres_switchover_with_no_lost_or_duplicated_completion():
    store = _SwitchoverStore()
    store.add("req-switch", {"repo": "a/b", "pr_number": 9})
    store.fail_next_claims = 1
    store.fail_next_completes = 1
    worker = FallbackPgWorker(
        owner="worker-1",
        handler=lambda job: {"verdict": "approved", "attempt": job.attempts},
        store=store,
        reset_pool=store.reset_pool,
    )

    assert worker.step() is False
    assert store.resets == 1
    assert store.rows["req-switch"].state == "pending"

    assert worker.step() is False
    assert store.resets == 2
    assert store.rows["req-switch"].completions == 0

    assert worker.step() is True
    row = store.rows["req-switch"]
    assert row.state == "done"
    assert row.attempts == 2
    assert row.lease_epoch == 2
    assert row.completions == 1
    assert store.complete_fallback_job("req-switch", lease_epoch=1, result={"stale": True}) is False
    assert row.completions == 1


def test_non_disconnect_errors_propagate_from_step_and_run_forever():
    store = _SwitchoverStore()
    store.claim_error = psycopg.DataError("invalid input syntax")
    worker = FallbackPgWorker(
        owner="worker-1",
        handler=lambda _job: {"ok": True},
        store=store,
        reset_pool=store.reset_pool,
    )
    with pytest.raises(psycopg.DataError):
        worker.run_forever(threading.Event())
    assert store.resets == 0

    store2 = _SwitchoverStore()
    store2.add("req-bad-complete", {"repo": "a/b", "pr_number": 13})
    store2.complete_error = psycopg.DataError("bad json")
    worker2 = FallbackPgWorker(
        owner="worker-1",
        handler=lambda _job: {"ok": True},
        store=store2,
        reset_pool=store2.reset_pool,
    )
    with pytest.raises(psycopg.DataError):
        worker2.step()
    assert store2.resets == 0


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


def test_refused_fail_returns_false():
    store = _SwitchoverStore()
    store.add("req-err-stale", {"repo": "a/b", "pr_number": 14})

    def _boom_after_expire(_job: ClaimedJob) -> dict[str, Any]:
        store.expire_all_leases()
        raise ValueError("model timeout")

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_boom_after_expire,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=120,
        heartbeat_interval_seconds=60,
    )
    assert worker.step() is False


def test_hung_heartbeat_join_timeout_resets_pool_and_discards_result():
    store = _SwitchoverStore()
    store.add("req-hung-hb", {"repo": "a/b", "pr_number": 15})
    hb_started = threading.Event()
    release_hb = threading.Event()

    def _hung_heartbeat(
        request_id: str, *, lease_epoch: int, lease_seconds: float = 120,
    ) -> bool:
        hb_started.set()
        release_hb.wait(timeout=5.0)
        return True

    store.heartbeat_fallback_job = _hung_heartbeat  # type: ignore[method-assign]

    def _handler(_job: ClaimedJob) -> dict[str, Any]:
        assert hb_started.wait(timeout=2.0)
        return {"must": "be-discarded"}

    worker = FallbackPgWorker(
        owner="worker-1",
        handler=_handler,
        store=store,
        reset_pool=store.reset_pool,
        lease_seconds=5,
        heartbeat_interval_seconds=0.02,
    )
    try:
        assert worker.step() is False
        assert store.resets == 1
        assert store.complete_calls == 0
        assert store.rows["req-hung-hb"].state != "done"
    finally:
        release_hb.set()


def test_a_failed_attempt_waits_longer_each_time():
    """An outage of the model must not spend all five attempts in seconds."""
    waits: list[int] = []

    class _Store(_SwitchoverStore):
        def fail_fallback_job(self, request_id, *, retry_in_seconds=0, **kw):
            waits.append(retry_in_seconds)
            return super().fail_fallback_job(request_id, **kw)

    def _down(_job: ClaimedJob) -> dict[str, Any]:
        raise RuntimeError("model down")

    store = _Store()
    store.add("req-down", {})
    worker = FallbackPgWorker(owner="w", handler=_down, store=store)
    while worker.step():
        pass
    assert store.rows["req-down"].state == "dead"
    assert waits[:4] == [300, 600, 1200, 2400]


def test_an_idle_worker_purges_old_rows_once_an_hour_and_survives_a_disconnect():
    stop = threading.Event()
    purges: list[int] = []

    class _Store(_SwitchoverStore):
        claims = 0

        def claim_fallback_job(self, **kw):
            self.claims += 1
            if self.claims == 5:
                stop.set()
            return super().claim_fallback_job(**kw)

        def purge_old_fallback_jobs(self) -> int:
            purges.append(1)
            raise psycopg.OperationalError("gone")

    store = _Store()
    FallbackPgWorker(
        owner="w", handler=lambda _job: {}, store=store,
        reset_pool=store.reset_pool, poll_interval_seconds=0.001,
    ).run_forever(stop)
    assert store.claims == 5
    assert (len(purges), store.resets) == (1, 1)
