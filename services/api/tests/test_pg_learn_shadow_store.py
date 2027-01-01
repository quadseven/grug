"""Real-Postgres tests for the isolated learn comparison table (#2261)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
_SHARED_DIR = str(Path(__file__).parent.parent.parent / "_shared")
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

_TEST_DB = os.environ.get("GRUG_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _TEST_DB,
    reason="GRUG_TEST_DATABASE_URL unset; shadow parity requires real Postgres",
)


@pytest.fixture
def stores(monkeypatch):
    if "test" not in _TEST_DB.rsplit("/", 1)[-1]:
        pytest.fail("GRUG_TEST_DATABASE_URL database name must contain 'test'")
    monkeypatch.setenv("GRUG_DATABASE_URL", _TEST_DB)
    from adapters import pg_base, pg_learn_shadow_store, pg_rerun_job_store

    pg_base.reset_pool_for_tests()
    with pg_base.get_pool().connection() as conn:
        conn.execute("TRUNCATE grug_learn_shadow, grug_rerun_job")
    yield pg_base, pg_learn_shadow_store, pg_rerun_job_store
    pg_base.reset_pool_for_tests()


def test_shadow_decisions_match_real_store_and_never_become_claimable(stores):
    _base, shadow, store = stores
    install_id, repo, pr_number = 914, "quadseven/test-public", 51
    coalesce_key = f"learn:{install_id}:{repo}:{pr_number}"
    jobs = [("key-1", 10), ("key-2", 20), ("key-2", 20), ("key-3", 15)]
    expected = []

    for key, order in jobs:
        decision = shadow.record_learn(
            dedup_key=key,
            install_id=install_id,
            repo=repo,
            pr_number=pr_number,
            snapshot_order=order,
        )
        inserted = store.enqueue_rerun_job(
            dedup_key=key,
            install_id=install_id,
            repo=repo,
            pr_number=pr_number,
            kind="learn",
            persona="",
            payload={},
            snapshot_order=order,
            coalesce_key=coalesce_key,
        )
        if not inserted:
            store_decision = "duplicate"
        else:
            with psycopg.connect(_TEST_DB) as conn:
                state = conn.execute(
                    "SELECT state FROM grug_rerun_job WHERE request_id = %s", (key,)
                ).fetchone()[0]
                superseded_count = conn.execute(
                    "SELECT count(*) FROM grug_rerun_job WHERE coalesce_key = %s "
                    "AND state = 'superseded'",
                    (coalesce_key,),
                ).fetchone()[0]
            if state == "superseded":
                store_decision = "superseded_by_newer"
            elif superseded_count:
                store_decision = "replaced_by_newer"
            else:
                store_decision = "new"
        assert decision.decision == store_decision
        expected.append(store_decision)

    assert expected == ["new", "replaced_by_newer", "duplicate", "superseded_by_newer"]


def test_shadow_rows_are_invisible_to_worker_claim(stores):
    _base, shadow, store = stores
    shadow.record_learn(
        dedup_key="only-shadow",
        install_id=914,
        repo="quadseven/test-public",
        pr_number=52,
        snapshot_order=5001,
    )
    assert store.claim_rerun_job(owner="shadow-test") is None


def test_shadow_duplicate_names_the_live_five_minute_gap(stores):
    base, shadow, _store = stores
    first = shadow.record_learn(
        dedup_key="aged-key",
        install_id=914,
        repo="quadseven/test-public",
        pr_number=53,
        snapshot_order=5001,
    )
    assert first.decision == "new"
    with base.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_learn_shadow SET first_seen_at = "
            "clock_timestamp() - interval '6 minutes' WHERE dedup_key = %s",
            ("aged-key",),
        )
    repeated = shadow.record_learn(
        dedup_key="aged-key",
        install_id=914,
        repo="quadseven/test-public",
        pr_number=53,
        snapshot_order=5001,
    )
    assert repeated.decision == "duplicate"
    assert repeated.live_window_expired
    assert repeated.age_seconds > 300
