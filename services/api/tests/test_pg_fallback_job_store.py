"""Real-Postgres tests for the fallback job store (#2260).

Every test drives `adapters.pg_fallback_job_store` itself against the
database in GRUG_TEST_DATABASE_URL (CI: the workflow's postgres service
container). No stand-in: row locks, SKIP LOCKED and the unique lease index
are the behavior under test. Races use separate connections or processes,
and hold a lock open where the order matters instead of hoping for a
collision.

Expected values come from the acceptance boxes of #2260, quoted per section.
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
        "GRUG_TEST_DATABASE_URL unset - the fallback job store tests REQUIRE "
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
    from adapters import pg_base, pg_fallback_job_store

    pg_base.reset_pool_for_tests()
    with pg_base.get_pool().connection() as conn:
        conn.execute("TRUNCATE grug_fallback_job")
    yield pg_fallback_job_store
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


def _enqueue(store, pr=1, head="aaa", *, install=INSTALL, repo=REPO, payload=None):
    created = store.enqueue_fallback_job(
        install_id=install, repo=repo, pr_number=pr, head_sha=head,
        payload=payload if payload is not None else {"diff": "x"},
    )
    return store.fallback_request_id(install, repo, pr, head), created


def _sql(query, params=()):
    with psycopg.connect(_TEST_DB, autocommit=True) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else cur.rowcount


def _expire_lease(request_id):
    assert _sql(
        "UPDATE grug_fallback_job SET lease_expires_at = now() - interval '1 second' "
        "WHERE request_id = %s AND state = 'leased'", (request_id,),
    ) == 1


def _age(request_id, days):
    assert _sql(
        "UPDATE grug_fallback_job SET updated_at = now() - make_interval(days => %s) "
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
    request_id, created = _enqueue(store, payload={"diff": "first"})
    _, again = _enqueue(store, payload={"diff": "second"})

    assert (created, again) == (True, False)
    assert _sql("SELECT count(*) FROM grug_fallback_job") == [(1,)]
    job = store.claim_fallback_job(owner="w1")
    assert (job.request_id, job.payload) == (request_id, {"diff": "first"})


def test_concurrent_duplicate_enqueues_yield_one_job(store):
    created = _in_threads(*[lambda: _enqueue(store)[1]] * 5)

    assert sorted(created) == [False, False, False, False, True]
    assert _sql("SELECT count(*) FROM grug_fallback_job") == [(1,)]


def test_a_new_head_or_another_installation_is_a_new_job(store):
    assert _enqueue(store, head="aaa")[1]
    assert _enqueue(store, head="bbb")[1]
    assert _enqueue(store, head="aaa", install=43)[1]


def test_enqueue_refuses_an_empty_head(store):
    with pytest.raises(ValueError, match="head_sha"):
        _enqueue(store, head="")


def test_payload_and_result_keep_a_nul_character(store):
    # A diff or a model answer can hold U+0000, which jsonb rejects.
    request_id, _ = _enqueue(store, payload={"diff": "a\x00b"})
    job = store.claim_fallback_job(owner="w1")
    assert job.payload == {"diff": "a\x00b"}
    assert store.complete_fallback_job(
        request_id, lease_epoch=job.lease_epoch, result={"text": "c\x00d"})
    assert store.get_fallback_job(request_id).result == {"text": "c\x00d"}


# --- Box 2: "Two workers racing claim different rows via FOR UPDATE SKIP
# LOCKED; an expired lease is reclaimed and the old lease epoch cannot
# complete the job" ---------------------------------------------------------


def test_claim_steps_over_a_row_another_worker_has_locked(store, rival):
    first, _ = _enqueue(store, pr=1)
    second, _ = _enqueue(store, pr=2)
    rival.execute(
        "SELECT 1 FROM grug_fallback_job WHERE request_id = %s FOR UPDATE", (first,))

    # The lock is still held: a plain FOR UPDATE would wait here.
    assert store.claim_fallback_job(owner="w1").request_id == second
    assert store.claim_fallback_job(owner="w2") is None
    rival.rollback()
    assert store.claim_fallback_job(owner="w2").request_id == first


def test_racing_workers_never_share_a_job(store):
    expected = {_enqueue(store, pr=n)[0] for n in range(1, 21)}

    def drain(owner):
        taken = []
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            job = store.claim_fallback_job(owner=owner)
            if job is not None:
                taken.append(job.request_id)
            elif not _sql(
                "SELECT 1 FROM grug_fallback_job WHERE state = 'pending' LIMIT 1"
            ):
                break
        return taken

    hauls = _in_threads(*[lambda n=n: drain(f"w{n}") for n in range(4)])
    claimed = [request_id for haul in hauls for request_id in haul]
    assert len(claimed) == 20
    assert set(claimed) == expected


def test_a_live_lease_is_not_claimable(store):
    _enqueue(store)
    assert store.claim_fallback_job(owner="w1") is not None
    assert store.claim_fallback_job(owner="w2") is None


def test_the_old_epoch_can_do_nothing_after_a_reclaim(store):
    request_id, _ = _enqueue(store)
    old = store.claim_fallback_job(owner="w1")
    _expire_lease(request_id)
    new = store.claim_fallback_job(owner="w2")
    assert new.request_id == request_id
    assert new.lease_epoch > old.lease_epoch

    stale = {"lease_epoch": old.lease_epoch}
    assert not store.complete_fallback_job(request_id, result={"by": "old"}, **stale)
    assert not store.heartbeat_fallback_job(request_id, **stale)
    assert not store.fail_fallback_job(request_id, error="late", **stale)

    assert store.complete_fallback_job(
        request_id, lease_epoch=new.lease_epoch, result={"by": "new"})
    assert store.get_fallback_job(request_id).result == {"by": "new"}


def test_an_expired_lease_is_lost_before_anyone_reclaims_it(store):
    request_id, _ = _enqueue(store)
    job = store.claim_fallback_job(owner="w1")
    _expire_lease(request_id)

    epoch = {"lease_epoch": job.lease_epoch}
    assert not store.complete_fallback_job(request_id, result={}, **epoch)
    assert not store.heartbeat_fallback_job(request_id, **epoch)
    assert not store.fail_fallback_job(request_id, error="late", **epoch)


def test_a_completion_waiting_on_a_reclaim_is_refused(store, rival):
    """The tight race: the reclaim has written its epoch but not committed
    when the old worker completes. The completion must judge the row the
    reclaim leaves, not the one it saw first."""
    request_id, _ = _enqueue(store)
    old = store.claim_fallback_job(owner="w1")
    rival.execute(
        "UPDATE grug_fallback_job SET lease_epoch = lease_epoch + 1, "
        "lease_owner = 'w2' WHERE request_id = %s", (request_id,))

    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(
        store.complete_fallback_job(
            request_id, lease_epoch=old.lease_epoch, result={"by": "old"})))
    worker.start()
    _wait_for_lock_waiter()
    rival.commit()
    worker.join(timeout=10)

    assert outcome == [False]
    status = store.get_fallback_job(request_id)
    assert (status.state, status.result) == ("leased", None)


def test_a_finished_job_cannot_be_completed_twice(store):
    request_id, _ = _enqueue(store)
    job = store.claim_fallback_job(owner="w1")
    epoch = {"lease_epoch": job.lease_epoch}
    assert store.complete_fallback_job(request_id, result={"n": 1}, **epoch)
    assert not store.complete_fallback_job(request_id, result={"n": 2}, **epoch)
    assert store.get_fallback_job(request_id).result == {"n": 1}
    assert store.claim_fallback_job(owner="w2") is None


# --- Box 3: "A worker killed mid-job leaves the job to retry with attempts
# incremented, dead after the attempts cap with an alertable dead row; a slow
# job past its lease with heartbeat is never duplicated" ---------------------


_CLAIM_AND_HANG = """
import sys, time
from adapters import pg_fallback_job_store as store
job = store.claim_fallback_job(owner="doomed", lease_seconds=1)
print(job.request_id, job.attempts, flush=True)
time.sleep(60)
"""


def test_a_killed_worker_leaves_the_job_to_retry(store):
    request_id, _ = _enqueue(store)
    worker = subprocess.Popen(
        [sys.executable, "-c", _CLAIM_AND_HANG], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "GRUG_DATABASE_URL": _TEST_DB, "PYTHONPATH": _SHARED_DIR},
    )
    try:
        assert worker.stdout.readline().split() == [request_id, "1"]
    finally:
        worker.send_signal(signal.SIGKILL)
        worker.communicate(timeout=10)

    deadline = time.monotonic() + 10
    job = None
    while job is None and time.monotonic() < deadline:
        job = store.claim_fallback_job(owner="w2")
        time.sleep(0.05)
    assert (job.request_id, job.attempts) == (request_id, 2)


def test_lost_leases_reach_the_cap_and_leave_a_dead_row(store, caplog):
    request_id, _ = _enqueue(store)
    # 5 = maxReceiveCount of the jobs queue this lane uses today
    # (infra/pulumi/__main__.py, grug-cave-jobs).
    for attempt in range(1, 6):
        assert store.claim_fallback_job(owner="w").attempts == attempt
        _expire_lease(request_id)

    assert store.claim_fallback_job(owner="w") is None
    status = store.get_fallback_job(request_id)
    assert (status.state, status.attempts, status.last_error) == (
        "dead", 5, "lease expired")
    dead_logs = [r for r in caplog.records if r.message == "elder_fallback_job_dead"]
    assert [(r.levelname, r.request_id) for r in dead_logs] == [("ERROR", request_id)]


def test_the_reaper_frees_lost_leases_without_a_worker(store):
    retry, _ = _enqueue(store, pr=1)
    live, _ = _enqueue(store, pr=2)
    assert store.claim_fallback_job(owner="w1").request_id == retry
    assert store.claim_fallback_job(owner="w2").request_id == live
    _expire_lease(retry)

    assert store.reap_expired_fallback_leases() == 1
    assert store.get_fallback_job(retry).state == "pending"
    assert store.get_fallback_job(live).state == "leased"


def test_failures_wait_out_the_delay_then_reach_the_cap(store, caplog):
    request_id, _ = _enqueue(store)
    job = store.claim_fallback_job(owner="w")
    assert store.fail_fallback_job(
        request_id, lease_epoch=job.lease_epoch, error="gateway 503",
        retry_in_seconds=3600)
    status = store.get_fallback_job(request_id)
    assert (status.state, status.last_error) == ("pending", "gateway 503")
    assert store.claim_fallback_job(owner="w") is None  # not due yet

    _sql("UPDATE grug_fallback_job SET available_at = now()")
    for attempt in range(2, 6):
        job = store.claim_fallback_job(owner="w")
        assert job.attempts == attempt
        assert store.fail_fallback_job(
            request_id, lease_epoch=job.lease_epoch, error="gateway 503")
    assert store.get_fallback_job(request_id).state == "dead"
    assert store.claim_fallback_job(owner="w") is None
    assert [r.request_id for r in caplog.records
            if r.message == "elder_fallback_job_dead"] == [request_id]


def test_a_heartbeat_keeps_a_slow_job_past_its_first_lease(store):
    request_id, _ = _enqueue(store)
    job = store.claim_fallback_job(owner="slow", lease_seconds=2)
    assert store.heartbeat_fallback_job(
        request_id, lease_epoch=job.lease_epoch, lease_seconds=60)
    time.sleep(2.2)  # the lease taken at claim is over by now

    assert store.claim_fallback_job(owner="thief") is None
    assert store.reap_expired_fallback_leases() == 0
    assert store.complete_fallback_job(
        request_id, lease_epoch=job.lease_epoch, result={"ok": True})
    assert store.get_fallback_job(request_id).attempts == 1


# --- Box 4: "The result is readable by request id with no queue scan, and
# abandoned rows are reaped by retention while blocking nothing" -------------


def test_result_is_read_by_request_id(store):
    request_id, _ = _enqueue(store)
    pending = store.get_fallback_job(request_id)
    assert (pending.state, pending.attempts, pending.result) == ("pending", 0, None)

    job = store.claim_fallback_job(owner="w")
    store.complete_fallback_job(
        request_id, lease_epoch=job.lease_epoch, result={"findings": []})
    done = store.get_fallback_job(request_id)
    assert (done.state, done.result) == ("done", {"findings": []})
    assert store.get_fallback_job("no-such-request") is None


def test_the_result_read_uses_the_primary_key(store):
    _sql(
        "INSERT INTO grug_fallback_job (request_id, install_id, repo, pr_number, "
        "head_sha, payload) SELECT 'r' || n, 1, 'a/b', n, 'h', '{}' "
        "FROM generate_series(1, 5000) n")
    _sql("ANALYZE grug_fallback_job")
    plan = "\n".join(row[0] for row in _sql(
        "EXPLAIN " + store._STATUS_SQL, {"request_id": "r77"}))
    assert "Index Scan using grug_fallback_job_pkey" in plan
    assert "Seq Scan" not in plan


def test_retention_removes_old_rows_but_never_a_leased_one(store):
    ids = {n: _enqueue(store, pr=n)[0] for n in range(1, 6)}
    done = store.claim_fallback_job(owner="w")
    assert store.complete_fallback_job(
        done.request_id, lease_epoch=done.lease_epoch, result={})
    leased = store.claim_fallback_job(owner="w")
    _sql("UPDATE grug_fallback_job SET state = 'dead' WHERE request_id = %s", (ids[3],))
    assert (done.request_id, leased.request_id) == (ids[1], ids[2])
    # 14 days = message_retention_seconds of the jobs queue this lane uses
    # today (infra/pulumi/__main__.py, grug-cave-jobs).
    for n in (1, 2, 3, 4):  # done, leased, dead, never claimed
        _age(ids[n], days=15)
    _age(ids[5], days=13)

    assert store.purge_old_fallback_jobs() == 3
    left = _sql("SELECT request_id FROM grug_fallback_job ORDER BY pr_number")
    assert left == [(ids[2],), (ids[5],)]


def test_retention_neither_waits_for_nor_blocks_other_work(store, rival):
    busy, _ = _enqueue(store, pr=1)
    old, _ = _enqueue(store, pr=2)
    fresh, _ = _enqueue(store, pr=3)
    _age(busy, days=15)
    _age(old, days=15)
    rival.execute(
        "SELECT 1 FROM grug_fallback_job WHERE request_id = %s FOR UPDATE", (busy,))
    assert store.purge_old_fallback_jobs() == 1  # steps over the locked row
    rival.rollback()

    # The other way round: an unfinished purge holds its row, and claim and
    # enqueue carry on.
    rival.execute(store._PURGE_SQL, {"days": 14, "limit": 100})
    assert store.claim_fallback_job(owner="w").request_id == fresh
    assert _enqueue(store, pr=4)[1]
    rival.commit()
    assert store.get_fallback_job(busy) is None


# --- Box 7: "One slow PR no longer blocks other PRs in the same installation" -


def test_a_slow_pr_holds_back_only_itself(store):
    slow, _ = _enqueue(store, pr=1, head="aaa")
    newer_head, _ = _enqueue(store, pr=1, head="bbb")
    other_pr, _ = _enqueue(store, pr=2)
    other_repo, _ = _enqueue(store, pr=1, repo="cavetown/sabertooth")

    slow_job = store.claim_fallback_job(owner="w1")
    assert slow_job.request_id == slow
    # Same installation, slow job still leased: the others run, and the
    # second head of the slow pull request waits its turn.
    assert store.claim_fallback_job(owner="w2").request_id == other_pr
    assert store.claim_fallback_job(owner="w3").request_id == other_repo
    assert store.claim_fallback_job(owner="w4") is None

    assert store.complete_fallback_job(
        slow, lease_epoch=slow_job.lease_epoch, result={})
    assert store.claim_fallback_job(owner="w4").request_id == newer_head


def test_two_heads_of_one_pr_never_run_at_once(store, rival):
    """The race the lease index closes: a rival's claim of one head is not
    committed yet, so this claim cannot see it and picks the other head."""
    first, _ = _enqueue(store, pr=1, head="aaa")
    _enqueue(store, pr=1, head="bbb")
    other_pr, _ = _enqueue(store, pr=2)
    taken = rival.execute(
        store._CLAIM_SQL, {"owner": "rival", "lease_seconds": 60}).fetchone()
    assert taken[0] == first

    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(store.claim_fallback_job(owner="w2")))
    worker.start()
    _wait_for_lock_waiter()
    rival.commit()
    worker.join(timeout=10)

    assert [job.request_id for job in outcome] == [other_pr]
    assert _sql(
        "SELECT pr_number, count(*) FROM grug_fallback_job WHERE state = 'leased' "
        "GROUP BY pr_number ORDER BY pr_number") == [(1, 1), (2, 1)]


# --- Design decision: "a DB role scoped to lane functions only" ---------------


def test_a_role_with_only_this_table_can_run_the_lane(store, monkeypatch):
    """The isolation the ticket asks for needs a table of its own: these
    grants are enough for the whole lane and open nothing in grug_kv."""
    from psycopg_pool import ConnectionPool

    role = "grug_test_fallback_lane"
    _sql(f"DROP ROLE IF EXISTS {role}")
    _sql(f"CREATE ROLE {role}")
    try:
        _sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON grug_fallback_job TO {role}")
        with ConnectionPool(
            _TEST_DB, min_size=1, max_size=1, open=True,
            kwargs={"options": f"-c role={role}"},
        ) as lane_pool:
            monkeypatch.setattr(store, "get_pool", lambda: lane_pool)
            request_id, created = _enqueue(store)
            assert created
            job = store.claim_fallback_job(owner="lane")
            epoch = {"lease_epoch": job.lease_epoch}
            assert store.heartbeat_fallback_job(request_id, **epoch)
            assert store.complete_fallback_job(request_id, result={}, **epoch)
            assert store.get_fallback_job(request_id).state == "done"
            assert store.reap_expired_fallback_leases() == 0
            assert store.purge_old_fallback_jobs() == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with lane_pool.connection() as conn:
                    conn.execute("SELECT 1 FROM grug_kv")
    finally:
        _sql(f"DROP OWNED BY {role}")
        _sql(f"DROP ROLE {role}")


def test_worker_heartbeat_keeps_slow_job_alive_past_short_lease(store, monkeypatch):
    """#2260: FallbackPgWorker renews a 1s lease against real Postgres while a
    handler takes 1.6s, finishing in one run with one done row."""
    import time
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "webhook"))
    from pg_fallback_worker import FallbackPgWorker

    request_id, created = _enqueue(store, pr=99, head="hb99")
    assert created
    runs = 0

    def _slow_handler(job):
        nonlocal runs
        runs += 1
        time.sleep(1.6)
        return {"verdict": "approved", "id": job.request_id}

    worker = FallbackPgWorker(
        owner="hb-real-pg",
        handler=_slow_handler,
        store=store,
        lease_seconds=1,
        heartbeat_interval_seconds=0.3,
    )
    assert worker.step() is True
    assert runs == 1
    status = store.get_fallback_job(request_id)
    assert status is not None
    assert status.state == "done"
    assert status.attempts == 1
    assert status.result == {"verdict": "approved", "id": request_id}

