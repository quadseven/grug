"""Real-Postgres tests: a job worker never closes the pool it shares (#2260).

The consumer has one pool for all its threads, the reviews included. A worker
that loses its database replaces the connections; a caller already waiting for
one must still get it, never `PoolClosed`.
"""

from __future__ import annotations

import importlib
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

_SERVICES = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_SERVICES / "_shared"))

_TEST_DB = os.environ.get("GRUG_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _TEST_DB,
    reason=(
        "GRUG_TEST_DATABASE_URL unset - the shared pool tests REQUIRE a real "
        "Postgres (CI provides a service container)"
    ),
)

WAITERS = 6
WORKERS = [
    ("pg_fallback_worker", "FallbackPgWorker", "claim_fallback_job"),
    ("pg_rerun_worker", "RerunPgWorker", "claim_rerun_job"),
]


@pytest.fixture()
def pool(monkeypatch):
    monkeypatch.setenv("GRUG_DATABASE_URL", _TEST_DB)
    monkeypatch.setenv("GRUG_PG_POOL_MAX", "2")
    # The workers live in the webhook service; last on the path, so that no
    # module of the api is shadowed.
    monkeypatch.setattr(sys, "path", [*sys.path, str(_SERVICES / "webhook")])
    from adapters import pg_base

    pg_base.reset_pool_for_tests()
    yield pg_base.get_pool()
    pg_base.reset_pool_for_tests()


def _worker(module: str, cls: str, store=None):
    kw = {} if store is None else {"store": store}
    return getattr(importlib.import_module(module), cls)(
        owner="w", handler=lambda _job: {}, **kw,
    )


def _step_while_reviews_wait(pool, worker) -> tuple[list[object], set[int]]:
    """Every connection is taken and six callers wait; the worker takes one
    step; the connections come back. Returns what each caller got (a backend
    pid, or its exception) and the pids that were taken before the step."""
    got: list[object] = []

    def _review() -> None:
        try:
            with pool.connection(timeout=10) as conn:
                got.append(conn.info.backend_pid)
        except Exception as exc:  # noqa: BLE001 - the outcome under test
            got.append(exc)

    held = [pool.getconn(timeout=10) for _ in range(pool.max_size)]
    before = {conn.info.backend_pid for conn in held}
    threads = [threading.Thread(target=_review) for _ in range(WAITERS)]
    try:
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        while pool.get_stats().get("requests_waiting", 0) < WAITERS:
            assert time.monotonic() < deadline, "the callers never queued"
            time.sleep(0.01)
        assert worker.step() is False
    finally:
        for conn in held:
            pool.putconn(conn)
        for thread in threads:
            thread.join(timeout=15)
    return got, before


@pytest.mark.parametrize(("module", "cls", "claim"), WORKERS)
def test_a_worker_that_finds_the_pool_full_leaves_it_alone(pool, module, cls, claim):
    pool.timeout = 0.2  # the worker's own wait; the callers bring theirs
    got, before = _step_while_reviews_wait(pool, _worker(module, cls))
    assert len(got) == WAITERS
    # A full pool says nothing about the server: same connections, still good.
    assert set(got) <= before, got


@pytest.mark.parametrize(("module", "cls", "claim"), WORKERS)
def test_a_worker_on_a_demoted_server_renews_the_connections_for_everybody(
    pool, module, cls, claim,
):
    def _read_only(**_kw):
        raise psycopg.errors.ReadOnlySqlTransaction("demoted")

    worker = _worker(module, cls, SimpleNamespace(**{claim: _read_only}))
    got, before = _step_while_reviews_wait(pool, worker)
    assert [type(g) for g in got] == [int] * WAITERS, got
    assert not before & set(got), "a caller was handed a connection from before"
