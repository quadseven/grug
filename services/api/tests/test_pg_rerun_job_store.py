"""Real-Postgres tests for the rerun job store (#2261).

Every test drives `adapters.pg_rerun_job_store` itself against the database in
GRUG_TEST_DATABASE_URL (CI: the workflow's postgres service container). No
stand-in: row locks, SKIP LOCKED, the unique lease index and the unique pending
coalescing index are the behavior under test. Races use separate connections or
processes, and hold a lock open where the order matters instead of hoping for
a collision.

Expected values come from the acceptance boxes of #2261, quoted per section,
and from the queue limits of the lane this replaces (`infra/pulumi/__main__.py`).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
_SHARED_DIR = str(Path(__file__).parent.parent.parent / "_shared")

_TEST_DB = os.environ.get("GRUG_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _TEST_DB,
    reason=(
        "GRUG_TEST_DATABASE_URL unset - the rerun job store tests REQUIRE "
        "a real Postgres (CI provides a service container)"
    ),
)

INSTALL = 42
REPO = "cavetown/mammoth"


@pytest.fixture()
def store(monkeypatch):
    # The fixture TRUNCATEs: refuse a database not named as a test one (same
    # guard as conftest.pg_store).
    if "test" not in _TEST_DB.rsplit("/", 1)[-1]:
        pytest.fail("GRUG_TEST_DATABASE_URL database name must contain 'test'")
    monkeypatch.setenv("GRUG_DATABASE_URL", _TEST_DB)
    from adapters import pg_base, pg_rerun_job_store

    pg_base.reset_pool_for_tests()
    with pg_base.get_pool().connection() as conn:
        conn.execute("TRUNCATE grug_rerun_job")
    yield pg_rerun_job_store
    pg_base.reset_pool_for_tests()


@pytest.fixture()
def rival():
    """A second connection outside the store's pool, for holding locks. The
    server ends it if a test leaves it idle in a transaction, so a store that
    waits on the lock fails its assertion instead of hanging the suite."""
    with psycopg.connect(
        _TEST_DB, options="-c idle_in_transaction_session_timeout=10000"
    ) as conn:
        yield conn


def _enqueue(
    store,
    pr=1,
    *,
    dedup="doc-1",
    install=INSTALL,
    repo=REPO,
    kind="review",
    persona="elder",
    payload=None,
    not_before=0.0,
    coalesce_key="review:elder",
    snapshot_order=1,
):
    return store.enqueue_rerun_job(
        dedup_key=dedup,
        install_id=install,
        repo=repo,
        pr_number=pr,
        kind=kind,
        persona=persona,
        payload=payload if payload is not None else {"snapshot": dedup},
        not_before=not_before,
        coalesce_key=coalesce_key,
        snapshot_order=snapshot_order,
    )


def _sql(query, params=()):
    with psycopg.connect(_TEST_DB, autocommit=True) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else cur.rowcount


def _expire_lease(request_id):
    assert _sql(
        "UPDATE grug_rerun_job SET lease_expires_at = now() - interval '1 second' "
        "WHERE request_id = %s AND state = 'leased'", (request_id,),
    ) == 1


def _age(request_id, days):
    assert _sql(
        "UPDATE grug_rerun_job SET updated_at = now() - make_interval(days => %s) "
        "WHERE request_id = %s", (days, request_id),
    ) == 1


def _wait_for_lock_waiter():
    """Return once some backend is blocked on a lock."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if _sql(
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock'"
        ):
            return
        time.sleep(0.02)
    pytest.fail("no backend ever blocked on a lock")


def _in_threads(*calls):
    """Run the calls at the same moment, one thread (so one pooled
    connection) each. Returns their results; a raised error fails the test."""
    barrier = threading.Barrier(len(calls))
    results, errors = [None] * len(calls), []

    def run(index, call):
        barrier.wait(timeout=10)
        try:
            results[index] = call()
        except Exception as exc:  # noqa: BLE001 - re-raised below, in the test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=item) for item in enumerate(calls)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()
    if errors:
        raise errors[0]
    return results


# --- Box 1: "Duplicate enqueue with the same dedup key yields one job" -------


def test_duplicate_enqueue_keeps_the_first_job(store):
    assert _enqueue(store, dedup="head-1", payload={"snapshot": "first"}) is True
    assert _enqueue(store, dedup="head-1", payload={"snapshot": "second"}) is False
    assert _sql("SELECT count(*) FROM grug_rerun_job") == [(1,)]
    job = store.claim_rerun_job(owner="w1")
    assert (job.request_id, job.payload) == ("head-1", {"snapshot": "first"})


def test_concurrent_duplicate_enqueues_yield_one_job(store):
    created = _in_threads(*[lambda: _enqueue(store, dedup="head-1")] * 5)

    assert sorted(created) == [False, False, False, False, True]
    assert _sql("SELECT count(*) FROM grug_rerun_job") == [(1,)]


def test_a_different_dedup_key_or_pr_is_a_new_job(store):
    assert _enqueue(store, dedup="head-1", pr=1, coalesce_key="") is True
    assert _enqueue(store, dedup="head-2", pr=1, coalesce_key="") is True
    assert _enqueue(store, dedup="head-3", pr=2, coalesce_key="") is True


def test_enqueue_refuses_an_empty_dedup_key(store):
    with pytest.raises(ValueError, match="dedup_key"):
        _enqueue(store, dedup="")


def test_enqueue_refuses_an_unknown_kind(store):
    with pytest.raises(ValueError, match="kind"):
        _enqueue(store, kind="not-a-kind")


def test_payload_and_result_keep_a_nul_character(store):
    # A diff or a model answer can hold U+0000, which jsonb rejects.
    assert _enqueue(store, dedup="head-1", payload={"diff": "a\x00b"})
    job = store.claim_rerun_job(owner="w1")
    assert job.payload == {"diff": "a\x00b"}
    assert store.complete_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, result={"text": "c\x00d"})
    assert store.get_rerun_job("head-1").result == {"text": "c\x00d"}


# --- Box 2: "Two workers racing claim different rows via FOR UPDATE SKIP
# LOCKED; an expired lease is reclaimed and the old lease epoch cannot complete
# the job" -------------------------------------------------------------------


def test_claim_steps_over_a_row_another_worker_has_locked(store, rival):
    _enqueue(store, dedup="first", pr=1)
    _enqueue(store, dedup="second", pr=2)
    rival.execute(
        "SELECT 1 FROM grug_rerun_job WHERE request_id = %s FOR UPDATE", ("first",))

    # The lock is still held: a plain FOR UPDATE would wait here.
    assert store.claim_rerun_job(owner="w1").request_id == "second"
    assert store.claim_rerun_job(owner="w2") is None
    rival.rollback()
    assert store.claim_rerun_job(owner="w2").request_id == "first"


def test_racing_workers_never_share_a_job(store):
    expected = set()
    for n in range(1, 21):
        dedup = f"job-{n}"
        assert _enqueue(store, dedup=dedup, pr=n)
        expected.add(dedup)

    def drain(owner):
        taken = []
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            job = store.claim_rerun_job(owner=owner)
            if job is not None:
                taken.append(job.request_id)
            elif not _sql(
                "SELECT 1 FROM grug_rerun_job WHERE state = 'pending' LIMIT 1"
            ):
                break
        return taken

    hauls = _in_threads(*[lambda n=n: drain(f"w{n}") for n in range(4)])
    claimed = [request_id for haul in hauls for request_id in haul]
    assert len(claimed) == 20
    assert set(claimed) == expected


def test_a_live_lease_is_not_claimable(store):
    _enqueue(store, dedup="head-1")
    assert store.claim_rerun_job(owner="w1") is not None
    assert store.claim_rerun_job(owner="w2") is None


def test_the_old_epoch_can_do_nothing_after_a_reclaim(store):
    _enqueue(store, dedup="head-1")
    old = store.claim_rerun_job(owner="w1")
    _expire_lease("head-1")
    new = store.claim_rerun_job(owner="w2")
    assert new.request_id == "head-1"
    assert new.lease_epoch > old.lease_epoch

    stale = {"lease_epoch": old.lease_epoch}
    assert not store.complete_rerun_job("head-1", result={"by": "old"}, **stale)
    assert not store.heartbeat_rerun_job("head-1", **stale)
    assert not store.fail_rerun_job("head-1", error="late", **stale)

    assert store.complete_rerun_job(
        "head-1", lease_epoch=new.lease_epoch, result={"by": "new"})
    assert store.get_rerun_job("head-1").result == {"by": "new"}


def test_an_expired_lease_is_lost_before_anyone_reclaims_it(store):
    _enqueue(store, dedup="head-1")
    job = store.claim_rerun_job(owner="w1")
    _expire_lease("head-1")

    epoch = {"lease_epoch": job.lease_epoch}
    assert not store.complete_rerun_job("head-1", result={}, **epoch)
    assert not store.heartbeat_rerun_job("head-1", **epoch)
    assert not store.fail_rerun_job("head-1", error="late", **epoch)


def test_a_completion_waiting_on_a_reclaim_is_refused(store, rival):
    """The tight race: the reclaim has written its epoch but not committed
    when the old worker completes. The completion must judge the row the
    reclaim leaves, not the one it saw first."""
    _enqueue(store, dedup="head-1")
    old = store.claim_rerun_job(owner="w1")
    rival.execute(
        "UPDATE grug_rerun_job SET lease_epoch = lease_epoch + 1, "
        "lease_owner = 'w2' WHERE request_id = %s", ("head-1",))

    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(
        store.complete_rerun_job(
            "head-1", lease_epoch=old.lease_epoch, result={"by": "old"})))
    worker.start()
    _wait_for_lock_waiter()
    rival.commit()
    worker.join(timeout=10)

    assert outcome == [False]
    status = store.get_rerun_job("head-1")
    assert (status.state, status.result) == ("leased", None)


def test_a_finished_job_cannot_be_completed_twice(store):
    _enqueue(store, dedup="head-1")
    job = store.claim_rerun_job(owner="w1")
    epoch = {"lease_epoch": job.lease_epoch}
    assert store.complete_rerun_job("head-1", result={"n": 1}, **epoch)
    assert not store.complete_rerun_job("head-1", result={"n": 2}, **epoch)
    assert store.get_rerun_job("head-1").result == {"n": 1}
    assert store.claim_rerun_job(owner="w2") is None


# --- Box 3: "A worker killed mid-job leaves the job to retry with attempts
# incremented, dead after the attempts cap with an alertable dead row; a slow
# job past its lease with heartbeat is never duplicated" ---------------------


_CLAIM_AND_HANG = """
import sys, time
from adapters import pg_rerun_job_store as store
job = store.claim_rerun_job(owner="doomed", lease_seconds=1)
print(job.request_id, job.attempts, flush=True)
time.sleep(60)
"""


def test_a_killed_worker_leaves_the_job_to_retry(store):
    _enqueue(store, dedup="head-1")
    worker = subprocess.Popen(
        [sys.executable, "-c", _CLAIM_AND_HANG], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "GRUG_DATABASE_URL": _TEST_DB, "PYTHONPATH": _SHARED_DIR},
    )
    try:
        assert worker.stdout.readline().split() == ["head-1", "1"]
    finally:
        worker.send_signal(signal.SIGKILL)
        worker.communicate(timeout=10)

    deadline = time.monotonic() + 10
    job = None
    while job is None and time.monotonic() < deadline:
        job = store.claim_rerun_job(owner="w2")
        time.sleep(0.05)
    assert (job.request_id, job.attempts) == ("head-1", 2)


def test_lost_leases_reach_the_cap_and_leave_a_dead_row(store, caplog):
    _enqueue(store, dedup="head-1")
    # 5 = maxReceiveCount of grug-rerun-jobs in infra/pulumi/__main__.py.
    for attempt in range(1, 6):
        assert store.claim_rerun_job(owner="w").attempts == attempt
        _expire_lease("head-1")

    assert store.claim_rerun_job(owner="w") is None
    status = store.get_rerun_job("head-1")
    assert (status.state, status.attempts, status.last_error) == (
        "dead", 5, "lease expired")
    dead_logs = [r for r in caplog.records if r.message == "elder_rerun_job_dead"]
    assert [(r.levelname, r.request_id) for r in dead_logs] == [("ERROR", "head-1")]


def test_the_reaper_frees_lost_leases_without_a_worker(store):
    _enqueue(store, dedup="retry", pr=1)
    _enqueue(store, dedup="live", pr=2)
    assert store.claim_rerun_job(owner="w1").request_id == "retry"
    assert store.claim_rerun_job(owner="w2").request_id == "live"
    _expire_lease("retry")

    assert store.reap_expired_rerun_leases() == 1
    assert store.get_rerun_job("retry").state == "pending"
    assert store.get_rerun_job("live").state == "leased"


def test_failures_wait_out_the_delay_then_reach_the_cap(store, caplog):
    _enqueue(store, dedup="head-1")
    job = store.claim_rerun_job(owner="w")
    assert store.fail_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, error="GitHub 503",
        retry_in_seconds=3600)
    status = store.get_rerun_job("head-1")
    assert (status.state, status.last_error) == ("pending", "GitHub 503")
    assert store.claim_rerun_job(owner="w") is None  # not due yet

    _sql("UPDATE grug_rerun_job SET available_at = now()")
    for attempt in range(2, 6):
        job = store.claim_rerun_job(owner="w")
        assert job.attempts == attempt
        assert store.fail_rerun_job(
            "head-1", lease_epoch=job.lease_epoch, error="GitHub 503")
    assert store.get_rerun_job("head-1").state == "dead"
    assert store.claim_rerun_job(owner="w") is None
    assert [r.request_id for r in caplog.records
            if r.message == "elder_rerun_job_dead"] == ["head-1"]


def test_a_heartbeat_keeps_a_slow_job_past_its_first_lease(store):
    _enqueue(store, dedup="head-1")
    job = store.claim_rerun_job(owner="slow", lease_seconds=2)
    assert store.heartbeat_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, lease_seconds=60)
    time.sleep(2.2)  # the lease taken at claim is over by now

    assert store.claim_rerun_job(owner="thief") is None
    assert store.reap_expired_rerun_leases() == 0
    assert store.complete_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, result={"ok": True})
    assert store.get_rerun_job("head-1").attempts == 1


# --- Box 4: "The result is readable by request id with no queue scan, and
# abandoned rows are reaped by retention while blocking nothing" -------------


def test_result_is_read_by_request_id(store):
    _enqueue(store, dedup="head-1")
    pending = store.get_rerun_job("head-1")
    assert (pending.state, pending.attempts, pending.result) == ("pending", 0, None)

    job = store.claim_rerun_job(owner="w")
    store.complete_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, result={"findings": []})
    done = store.get_rerun_job("head-1")
    assert (done.state, done.result) == ("done", {"findings": []})
    assert store.get_rerun_job("no-such-request") is None


def test_the_result_read_uses_the_primary_key(store):
    _sql(
        "INSERT INTO grug_rerun_job (request_id, install_id, repo, pr_number, "
        "kind, persona, lane, priority, payload) SELECT 'r' || n, 1, 'a/b', n, "
        "'review', 'elder', 'review:elder', 1, '{}' "
        "FROM generate_series(1, 5000) n")
    _sql("ANALYZE grug_rerun_job")
    plan = "\n".join(row[0] for row in _sql(
        "EXPLAIN " + store._STATUS_SQL, {"request_id": "r77"}))
    assert "Index Scan using grug_rerun_job_pkey" in plan
    assert "Seq Scan" not in plan


def test_retention_removes_old_rows_but_never_a_leased_one(store):
    ids = {}
    for n in range(1, 6):
        ids[n] = f"job-{n}"
        _enqueue(store, dedup=ids[n], pr=n, coalesce_key=f"review:elder:{n}")
    done = store.claim_rerun_job(owner="w")
    assert store.complete_rerun_job(
        done.request_id, lease_epoch=done.lease_epoch, result={})
    leased = store.claim_rerun_job(owner="w")
    _sql("UPDATE grug_rerun_job SET state = 'dead' WHERE request_id = %s",
         (ids[3],))
    assert (done.request_id, leased.request_id) == (ids[1], ids[2])
    # 14 days = message_retention_seconds of grug-rerun-jobs-dlq in
    # infra/pulumi/__main__.py; dead rows are inspected for that long.
    for n in (1, 2, 3, 4):  # done, leased, dead, never claimed
        _age(ids[n], days=15)
    _age(ids[5], days=13)

    assert store.purge_old_rerun_jobs() == 3
    left = _sql("SELECT request_id FROM grug_rerun_job ORDER BY pr_number")
    assert left == [(ids[2],), (ids[5],)]


def test_retention_neither_waits_for_nor_blocks_other_work(store, rival):
    _enqueue(store, dedup="busy", pr=1)
    _enqueue(store, dedup="old", pr=2)
    _enqueue(store, dedup="fresh", pr=3)
    _age("busy", days=15)
    _age("old", days=15)
    rival.execute(
        "SELECT 1 FROM grug_rerun_job WHERE request_id = %s FOR UPDATE", ("busy",))
    assert store.purge_old_rerun_jobs() == 1  # steps over the locked row
    rival.rollback()

    # The other way round: an unfinished purge holds its row, and claim and
    # enqueue carry on.
    rival.execute(store._PURGE_SQL, {"days": 14, "limit": 100})
    assert store.claim_rerun_job(owner="w").request_id == "fresh"
    assert _enqueue(store, dedup="new", pr=4, coalesce_key="review:elder:4")
    rival.commit()
    assert store.get_rerun_job("busy") is None


# --- Box 7: "A newer pending snapshot supersedes an older pending row for the
# same PR and never a claimed one, and same-PR serialization holds under racing
# workers, proven by tests" ---------------------------------------------------


def test_newer_pending_snapshot_supersedes_the_older_pending_row(store):
    assert _enqueue(store, dedup="old", pr=1, payload={"snapshot": "old"},
                    snapshot_order=1)
    assert _enqueue(store, dedup="new", pr=1, payload={"snapshot": "new"},
                    snapshot_order=2)

    rows = dict(_sql("SELECT request_id, state FROM grug_rerun_job"))
    assert rows == {"old": "superseded", "new": "pending"}
    job = store.claim_rerun_job(owner="w")
    assert (job.request_id, job.payload) == ("new", {"snapshot": "new"})


def test_a_repeat_of_a_superseded_key_keeps_the_newer_pending_row(store):
    # Merge-4 on the first head: a repeat of the old key must not delete the
    # newer row or store the old snapshot again.
    assert _enqueue(store, dedup="a", pr=1, snapshot_order=1)
    assert _enqueue(store, dedup="b", pr=1, snapshot_order=2)
    assert _enqueue(store, dedup="a", pr=1, snapshot_order=1) is False

    rows = dict(_sql("SELECT request_id, state FROM grug_rerun_job"))
    assert rows == {"a": "superseded", "b": "pending"}
    job = store.claim_rerun_job(owner="w")
    assert job.request_id == "b"


def test_an_older_snapshot_does_not_replace_a_newer_pending_row(store):
    # Merge-4 on the first head: an older snapshot stored again with a defer
    # time is superseded at once and does not hold back the newer pending row.
    assert _enqueue(store, dedup="b", pr=1, snapshot_order=2)
    assert _enqueue(store, dedup="a", pr=1, snapshot_order=1,
                    not_before=time.time() + 3600)

    assert store.get_rerun_job("a").state == "superseded"
    assert store.get_rerun_job("b").state == "pending"
    job = store.claim_rerun_job(owner="w")
    assert job.request_id == "b"


def test_a_leased_row_is_never_superseded(store):
    assert _enqueue(store, dedup="old", pr=1, payload={"snapshot": "old"},
                    snapshot_order=1)
    held = store.claim_rerun_job(owner="w1")
    assert held.request_id == "old"
    assert _enqueue(store, dedup="new", pr=1, payload={"snapshot": "new"},
                    snapshot_order=2)

    assert store.get_rerun_job("old").state == "leased"
    assert store.get_rerun_job("new").state == "pending"
    assert store.claim_rerun_job(owner="w2") is None  # same PR is busy
    assert store.complete_rerun_job(
        "old", lease_epoch=held.lease_epoch, result={"snapshot": "old"})
    second = store.claim_rerun_job(owner="w2")
    assert (second.request_id, second.payload) == ("new", {"snapshot": "new"})


def test_an_expired_lease_superseded_by_a_newer_pending_row_is_not_retried(store):
    assert _enqueue(store, dedup="old", pr=1, payload={"snapshot": "old"},
                    snapshot_order=1)
    held = store.claim_rerun_job(owner="w1")
    assert _enqueue(store, dedup="new", pr=1, payload={"snapshot": "new"},
                    snapshot_order=2)
    _expire_lease("old")

    assert store.reap_expired_rerun_leases() == 1
    assert store.get_rerun_job("old").state == "superseded"
    job = store.claim_rerun_job(owner="w2")
    assert (job.request_id, job.payload) == ("new", {"snapshot": "new"})
    assert store.get_rerun_job("old").attempts == held.attempts


def test_a_reaped_lease_beside_an_older_pending_row_returns_to_pending(store):
    assert _enqueue(store, dedup="new", pr=1, snapshot_order=2)
    held = store.claim_rerun_job(owner="w1")
    assert held.request_id == "new"
    assert _enqueue(store, dedup="old", pr=1, snapshot_order=1)
    assert store.get_rerun_job("old").state == "pending"
    _expire_lease("new")

    assert store.reap_expired_rerun_leases() == 1
    assert store.get_rerun_job("new").state == "pending"
    assert store.get_rerun_job("old").state == "superseded"
    job = store.claim_rerun_job(owner="w2")
    assert job.request_id == "new"


def test_a_failed_lease_does_not_requeue_beside_a_newer_pending_row(store):
    assert _enqueue(store, dedup="old", pr=1, payload={"snapshot": "old"},
                    snapshot_order=1)
    held = store.claim_rerun_job(owner="w1")
    assert _enqueue(store, dedup="new", pr=1, payload={"snapshot": "new"},
                    snapshot_order=2)
    assert store.fail_rerun_job(
        "old", lease_epoch=held.lease_epoch, error="GitHub 503")

    assert store.get_rerun_job("old").state == "superseded"
    job = store.claim_rerun_job(owner="w2")
    assert (job.request_id, job.payload) == ("new", {"snapshot": "new"})


def test_a_failed_lease_beside_an_older_pending_row_returns_to_pending(store):
    assert _enqueue(store, dedup="new", pr=1, snapshot_order=2)
    held = store.claim_rerun_job(owner="w1")
    assert held.request_id == "new"
    assert _enqueue(store, dedup="old", pr=1, snapshot_order=1)
    assert store.get_rerun_job("old").state == "pending"
    assert store.fail_rerun_job(
        "new", lease_epoch=held.lease_epoch, error="GitHub 503")

    assert store.get_rerun_job("new").state == "pending"
    assert store.get_rerun_job("old").state == "superseded"
    job = store.claim_rerun_job(owner="w2")
    assert job.request_id == "new"


def test_coalescing_is_scoped_by_pr_and_group(store):
    _enqueue(store, dedup="a", pr=1, coalesce_key="review:elder")
    _enqueue(store, dedup="b", pr=2, coalesce_key="review:elder")
    _enqueue(store, dedup="c", pr=1, coalesce_key="ask")
    _enqueue(store, dedup="d", pr=1, coalesce_key="")

    assert sorted(_sql("SELECT request_id FROM grug_rerun_job")) == [
        ("a",), ("b",), ("c",), ("d",),
    ]


def test_concurrent_newer_snapshots_leave_one_pending_row(store):
    created = _in_threads(
        *[lambda n=n: _enqueue(
            store, dedup=f"snap-{n}", pr=1, payload={"snapshot": n},
            snapshot_order=n)
          for n in range(4)])

    assert created == [True, True, True, True]
    pending = _sql(
        "SELECT request_id, state, snapshot_order FROM grug_rerun_job "
        "WHERE pr_number = 1 AND state = 'pending'")
    assert pending == [("snap-3", "pending", 3)]
    assert _sql(
        "SELECT count(*) FROM grug_rerun_job "
        "WHERE pr_number = 1 AND state = 'superseded'") == [(3,)]


def test_a_slow_pr_holds_back_only_itself(store):
    _enqueue(store, dedup="a-slow", pr=1, coalesce_key="review:elder")
    _enqueue(store, dedup="b-other-pr", pr=2, coalesce_key="review:elder")
    _enqueue(store, dedup="c-other-repo", pr=1, repo="cavetown/sabertooth")
    _enqueue(store, dedup="d-same-pr", pr=1, coalesce_key="review:other")

    slow_job = store.claim_rerun_job(owner="w1")
    assert slow_job.request_id == "a-slow"
    # Same installation, slow job still leased: the other PR and the other repo
    # run, and another job of the same PR waits its turn.
    assert store.claim_rerun_job(owner="w2").request_id == "b-other-pr"
    assert store.claim_rerun_job(owner="w3").request_id == "c-other-repo"
    assert store.claim_rerun_job(owner="w4") is None

    assert store.complete_rerun_job(
        "a-slow", lease_epoch=slow_job.lease_epoch, result={})
    assert store.claim_rerun_job(owner="w4").request_id == "d-same-pr"


def test_two_reviews_of_one_pr_never_run_at_once(store, rival):
    """The race the lane's lease index closes: a rival's claim of one review
    is not committed yet, so this claim cannot see it and picks another
    review job of the same PR."""
    _enqueue(store, dedup="first", pr=1, coalesce_key="review:elder")
    _enqueue(store, dedup="second", pr=1, coalesce_key="review:other")
    _enqueue(store, dedup="other-pr", pr=2, coalesce_key="review:elder")
    taken = rival.execute(
        store._CLAIM_SQL, {"owner": "rival", "lease_seconds": 60}).fetchone()
    assert taken[0] == "first"

    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(store.claim_rerun_job(owner="w2")))
    worker.start()
    _wait_for_lock_waiter()
    rival.commit()
    worker.join(timeout=10)

    assert [job.request_id for job in outcome] == ["other-pr"]
    assert _sql(
        "SELECT pr_number, count(*) FROM grug_rerun_job WHERE state = 'leased' "
        "GROUP BY pr_number ORDER BY pr_number") == [(1, 1), (2, 1)]


# --- grug-first (4): one lane per kind of work; a question does not wait for
# a whole review, while reviews and reruns of one persona share a lane ---------


def test_an_ask_of_a_leased_pr_runs_at_once_and_another_review_waits(store):
    _enqueue(store, dedup="review-1", pr=1, coalesce_key="review:elder")
    first_review = store.claim_rerun_job(owner="w1")
    assert first_review.request_id == "review-1"

    _enqueue(store, dedup="ask-1", pr=1, kind="ask", coalesce_key="")
    ask = store.claim_rerun_job(owner="w2")
    assert ask.request_id == "ask-1"
    assert store.complete_rerun_job(
        "ask-1", lease_epoch=ask.lease_epoch, result={"answer": "yes"})

    _enqueue(store, dedup="review-2", pr=1, coalesce_key="review:elder",
             snapshot_order=2)
    assert store.claim_rerun_job(owner="w3") is None
    assert store.get_rerun_job("review-2").state == "pending"


def test_reap_returns_expired_leases_of_one_pr_in_two_lanes(store):
    _enqueue(store, dedup="review-1", pr=1, coalesce_key="review:elder")
    _enqueue(store, dedup="ask-1", pr=1, kind="ask", coalesce_key="")
    first = store.claim_rerun_job(owner="w1")
    second = store.claim_rerun_job(owner="w2")
    assert {first.request_id, second.request_id} == {"review-1", "ask-1"}
    _expire_lease("review-1")
    _expire_lease("ask-1")

    assert store.reap_expired_rerun_leases() == 2
    assert {store.get_rerun_job("review-1").state,
            store.get_rerun_job("ask-1").state} == {"pending"}


# --- grug-first (6): an error with U+0000, and a last failure beside a newer
# waiting row ----------------------------------------------------------------


def test_fail_strips_a_nul_from_the_error_text(store):
    _enqueue(store, dedup="head-1")
    job = store.claim_rerun_job(owner="w")
    assert store.fail_rerun_job(
        "head-1", lease_epoch=job.lease_epoch, error="bad\x00error")
    status = store.get_rerun_job("head-1")
    assert (status.state, status.last_error) == ("pending", "baderror")


def test_a_last_attempt_beside_a_newer_pending_row_is_superseded(store, caplog):
    _enqueue(store, dedup="old", pr=1, snapshot_order=1)
    for _ in range(4):
        job = store.claim_rerun_job(owner="w")
        assert job.attempts in (1, 2, 3, 4)
        assert store.fail_rerun_job(
            "old", lease_epoch=job.lease_epoch, error="GitHub 503")
    last = store.claim_rerun_job(owner="w")
    assert last.attempts == 5
    _enqueue(store, dedup="new", pr=1, snapshot_order=2)

    assert store.fail_rerun_job(
        "old", lease_epoch=last.lease_epoch, error="GitHub 503")
    assert store.get_rerun_job("old").state == "superseded"
    assert [r for r in caplog.records if r.message == "elder_rerun_job_dead"] == []
    assert store.claim_rerun_job(owner="w2").request_id == "new"


# --- What: "not-before, priority with ask ahead of review ahead of learn" ----


def test_claim_priority_runs_ask_then_review_then_learn(store):
    # Ticket #2261 What: "not-before, priority with ask ahead of review ahead
    # of learn". Enqueued in the opposite order to make the order meaningful.
    _enqueue(store, dedup="learn-1", pr=3, kind="learn", coalesce_key="")
    _enqueue(store, dedup="review-1", pr=2, kind="review",
             coalesce_key="review:elder")
    _enqueue(store, dedup="ask-1", pr=1, kind="ask", coalesce_key="")

    assert [store.claim_rerun_job(owner="w").request_id for _ in range(3)] == [
        "ask-1", "review-1", "learn-1",
    ]


def test_a_job_whose_not_before_is_in_the_future_is_not_claimed(store):
    _enqueue(store, dedup="later", pr=1, not_before=time.time() + 3600)
    assert store.claim_rerun_job(owner="w") is None
    _sql("UPDATE grug_rerun_job SET not_before = now() - interval '1 second' "
         "WHERE request_id = %s", ("later",))
    assert store.claim_rerun_job(owner="w").request_id == "later"
