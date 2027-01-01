"""Real-Postgres tests for the isolated learn comparison table (#2261)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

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


def test_shadow_decisions_match_real_learn_keys_and_never_become_claimable(stores):
    _base, shadow, store = stores
    install_id, repo, pr_number = 914, "quadseven/test-public", 51
    # Source: encode_learn keys a reply by comment_id; the live learn enqueue
    # does not pass a per-PR coalesce_key to the Postgres store.
    jobs = [("key-1", 10), ("key-2", 20), ("key-1", 10), ("key-3", 15)]
    expected = []

    for key, order in jobs:
        decision = shadow.record_learn(
            dedup_key=key,
            install_id=install_id,
            repo=repo,
            pr_number=pr_number,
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
        )
        store_decision = "new" if inserted else "duplicate"
        assert decision.decision == store_decision
        expected.append(store_decision)

    assert expected == ["new", "new", "duplicate", "new"]


def test_shadow_rows_are_invisible_to_worker_claim(stores):
    _base, shadow, store = stores
    shadow.record_learn(
        dedup_key="only-shadow",
        install_id=914,
        repo="quadseven/test-public",
        pr_number=52,
    )
    assert store.claim_rerun_job(owner="shadow-test") is None


def test_shadow_duplicate_names_the_live_five_minute_gap(stores):
    base, shadow, _store = stores
    first = shadow.record_learn(
        dedup_key="aged-key",
        install_id=914,
        repo="quadseven/test-public",
        pr_number=53,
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
    )
    assert repeated.decision == "duplicate"
    assert repeated.live_window_expired
    assert repeated.age_seconds > 300
