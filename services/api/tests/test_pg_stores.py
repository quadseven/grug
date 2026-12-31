"""Real-Postgres tests for the pg_* store port (#354).

These run against a REAL Postgres (CI: the workflow's postgres service
container; locally: any reachable instance) via GRUG_TEST_DATABASE_URL.
SQLite stand-ins are banned for this suite - the semantics under test
(ON CONFLICT atomicity, jsonb merge, concurrent claims) are exactly the
ones a fake gets wrong.

Skips LOUDLY when GRUG_TEST_DATABASE_URL is unset so a local run without
a database cannot silently pass as coverage.
"""

from __future__ import annotations

import multiprocessing
import os
import sys
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
_SHARED_DIR = str(Path(__file__).parent.parent.parent / "_shared")

_TEST_DB = os.environ.get("GRUG_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _TEST_DB,
    reason=(
        "GRUG_TEST_DATABASE_URL unset - pg store tests REQUIRE a real "
        "Postgres (CI provides a service container; this is not optional "
        "coverage, do not fake it with sqlite)"
    ),
)


@pytest.fixture()
def pg(monkeypatch):
    """Fresh schema per test: point the pool at the test DB and truncate."""
    # This fixture TRUNCATEs grug_kv. Refuse anything that doesn't look
    # like a test database so a mis-exported URL can't wipe live data
    # (same guard as conftest.pg_store).
    if "test" not in _TEST_DB.rsplit("/", 1)[-1]:
        pytest.fail(
            "GRUG_TEST_DATABASE_URL database name must contain 'test' "
            f"(got {_TEST_DB.rsplit('/', 1)[-1]!r}) - this fixture TRUNCATEs it"
        )
    monkeypatch.setenv("GRUG_DATABASE_URL", _TEST_DB)
    from adapters import pg_base

    pg_base.reset_pool_for_tests()
    pool = pg_base.get_pool()
    with pool.connection() as conn:
        conn.execute("TRUNCATE grug_kv")
    yield pg_base
    pg_base.reset_pool_for_tests()


# ---------------------------------------------------------------------------
# install store
# ---------------------------------------------------------------------------


def test_record_then_lookup_roundtrip(pg):
    from adapters import pg_install_store as store

    store.record_installation(
        install_id=42,
        account_login="cavetown",
        account_type="Organization",
        installed_by_user_id=7,
    )
    item = store.get_installation(42)
    assert item is not None
    assert item["account_login"] == "cavetown"
    assert item["PK"] == "INST#42"
    assert item["installed_at"]


def test_duplicate_delivery_preserves_installed_at(pg):
    from adapters import pg_install_store as store

    store.record_installation(
        install_id=1, account_login="a", account_type="User", installed_by_user_id=9
    )
    first = store.get_installation(1)["installed_at"]
    time.sleep(0.01)
    store.record_installation(
        install_id=1, account_login="a2", account_type="User", installed_by_user_id=9
    )
    again = store.get_installation(1)
    assert again["installed_at"] == first  # if_not_exists parity
    assert again["account_login"] == "a2"  # other fields DO update


def test_delete_installation(pg):
    from adapters import pg_install_store as store

    store.record_installation(
        install_id=5, account_login="x", account_type="User", installed_by_user_id=2
    )
    store.delete_installation(5)
    assert store.get_installation(5) is None


def test_allowlist_two_hop(pg):
    from adapters import pg_install_store as store
    from adapters import pg_user_store as users

    store.record_installation(
        install_id=10, account_login="org", account_type="Org", installed_by_user_id=77
    )
    assert store.is_install_allowlisted(10) is False  # no USER row
    _seed_user(pg, "77", allowlisted=False)
    assert store.is_install_allowlisted(10) is False
    users.update_user_fields("77", {"allowlisted": True})
    assert store.is_install_allowlisted(10) is True
    assert store.list_allowlisted_installs() == [10]


def test_list_user_installations_via_gsi(pg):
    from adapters import pg_install_store as store

    for iid in (1, 2):
        store.record_installation(
            install_id=iid,
            account_login=f"a{iid}",
            account_type="User",
            installed_by_user_id=55,
        )
    store.record_installation(
        install_id=3, account_login="other", account_type="User", installed_by_user_id=66
    )
    rows = store.list_user_installations("55")
    assert sorted(r["PK"] for r in rows) == ["INST#1", "INST#2"]


def test_repo_config_defaults_sparse_update_and_enforcement_remove(pg):
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(1, 2)
    assert cfg["tpm_enabled"] is True and cfg["enforcement_ruleset_id"] is None

    store.set_repo_config(
        install_id=1,
        repo_id=2,
        repo_full_name="o/r",
        tpm_enabled=False,
        updated_by_user_id="9",
    )
    store.set_enforcement_id(1, 2, 123)
    cfg = store.get_repo_config(1, 2)
    # sparse update preserved the enforcement id set by the other writer
    assert cfg["tpm_enabled"] is False
    assert cfg["enforcement_ruleset_id"] == 123
    # code_reviewer_* untouched -> defaults
    assert cfg["code_reviewer_enabled"] is True

    store.set_enforcement_id(1, 2, None)  # REMOVE semantics
    assert store.get_enforcement_id(1, 2) is None
    # ...without nuking the rest of the row
    assert store.get_repo_config(1, 2)["tpm_enabled"] is False


def test_name_refresh_preserves_newer_configuration(pg):
    """#2250: the rename refresh is UPDATE-only and touches only the
    stored full name, so a configuration edit that landed after the old
    name was read survives, another installation's row for the same
    numeric ID is untouched, and deleted or expired rows stay gone."""
    from adapters import pg_install_store as store

    for install_id, repo_id in ((1, 9), (2, 9), (1, 11), (1, 12)):
        store.set_repo_config(
            install_id=install_id, repo_id=repo_id, repo_full_name="o/old",
            updated_by_user_id="9", check_run_reconcile_enabled=True,
        )
    # The newer operator edit and the enforcement writer both land after
    # the stale name was read and before the refresh.
    store.set_repo_config(
        install_id=1, repo_id=9, repo_full_name="o/old",
        updated_by_user_id="7", tpm_enabled=False,
    )
    store.set_enforcement_id(1, 9, 123)
    with pg.get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM grug_kv WHERE pk = %s AND sk = %s",
            (store._inst_pk(1), store._repo_sk(11)),
        )
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = %s AND sk = %s",
            (store._inst_pk(1), store._repo_sk(12)),
        )
        (before,) = conn.execute(
            "SELECT data FROM grug_kv WHERE pk = %s AND sk = %s",
            (store._inst_pk(1), store._repo_sk(9)),
        ).fetchone()

    assert store.refresh_repo_name(1, 9, "o/old", "o/new") is True
    # A second pass holding the stale name cannot overwrite the newer one.
    assert store.refresh_repo_name(1, 9, "o/old", "o/stale") is False
    assert store.refresh_repo_name(1, 11, "o/old", "o/new") is False
    assert store.refresh_repo_name(1, 12, "o/old", "o/new") is False

    assert store.list_check_run_reconcile_repos(1) == [
        {"id": 9, "full_name": "o/new"}
    ]
    assert store.list_check_run_reconcile_repos(2) == [
        {"id": 9, "full_name": "o/old"}
    ]
    cfg = store.get_repo_config(1, 9)
    assert cfg["tpm_enabled"] is False
    assert cfg["enforcement_ruleset_id"] == 123
    assert set(store.get_repo_configs(1)) == {9}
    with pg.get_pool().connection() as conn:
        (after,) = conn.execute(
            "SELECT data FROM grug_kv WHERE pk = %s AND sk = %s",
            (store._inst_pk(1), store._repo_sk(9)),
        ).fetchone()
    assert after == {**before, "repo_full_name": "o/new"}


def test_get_repo_configs_batches_install_rows(pg):
    from adapters import pg_install_store as store

    store.record_installation(
        install_id=1, account_login="org1", account_type="Organization", installed_by_user_id=9
    )
    store.set_repo_config(
        install_id=1,
        repo_id=10,
        repo_full_name="org1/a",
        tpm_enabled=False,
        updated_by_user_id="9",
    )
    store.set_enforcement_id(1, 10, 555)
    store.set_repo_config(
        install_id=1,
        repo_id=20,
        repo_full_name="org1/b",
        dep_watch_enabled=True,
        updated_by_user_id="9",
    )
    # Row under another installation must not leak into install 1.
    store.set_repo_config(
        install_id=2,
        repo_id=30,
        repo_full_name="org2/c",
        tpm_enabled=False,
        updated_by_user_id="9",
    )

    cfgs = store.get_repo_configs(1)
    assert set(cfgs.keys()) == {10, 20}
    assert cfgs[10] == store.get_repo_config(1, 10)
    assert cfgs[20] == store.get_repo_config(1, 20)
    assert store.get_repo_configs(999) == {}


def test_check_verdicts_upsert_order_limit_and_derived_verdict(pg):
    from adapters import pg_install_store as store

    for i, sha in enumerate(["aaa", "bbb", "ccc"]):
        store.put_check_verdict(
            install_id=1,
            persona="elder",
            repo="o/r",
            pr_number=1,
            head_sha=sha,
            conclusion="neutral",
            summary="s",
            findings_count=0,
            blocking=False,
            created_at=f"2026-06-12T0{i}:00:00+00:00",
        )
    # re-review of bbb upserts (heals), not appends
    store.put_check_verdict(
        install_id=1,
        persona="elder",
        repo="o/r",
        pr_number=1,
        head_sha="bbb",
        conclusion="neutral",
        summary="healed",
        findings_count=2,
        blocking=False,
        created_at="2026-06-12T05:00:00+00:00",
    )
    rows = store.list_check_verdicts(1)
    assert len(rows) == 3
    assert rows[0]["head_sha"] == "bbb" and rows[0]["summary"] == "healed"
    assert [r["head_sha"] for r in rows] == ["bbb", "ccc", "aaa"]  # newest-first
    assert store.list_check_verdicts(1, limit=2)[1]["head_sha"] == "ccc"
    # verdict is DERIVED, never trusted from a caller
    assert all(r["verdict"] for r in rows)

    degraded = store.list_check_verdicts(1, limit=None)
    assert "degraded_reason" not in degraded[0]  # sparse when falsy


def test_claim_delivery_win_once_and_expired_takeover(pg):
    from adapters import pg_install_store as store

    did = str(uuid.uuid4())
    assert store.claim_delivery(did) is True
    assert store.claim_delivery(did) is False  # redelivery loses
    assert store.claim_delivery("") is True  # fails OPEN by contract

    # Expire the claim manually -> next claim must WIN (DDB's TTL would
    # have deleted the row; PG must treat expired as free).
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = %s",
            (f"DELIVERY#{did}",),
        )
    assert store.claim_delivery(did) is True


def _bad_answer(now: float) -> tuple[int, bool]:
    """One unusable answer under the shipped rule (three over three hours)."""
    from adapters import install_store as store

    row = store.note_backend_failure_streak(
        "openrouter", now=now, min_answers=3, min_seconds=3 * 3600,
    )
    return row["count"], row["alerted"]


def test_backend_failure_streak_alerts_on_count_and_time(pg):
    """grug#2301: three unusable answers over three hours, with no good answer
    between them, make an alert."""
    from adapters import install_store as store

    start, hour = time.time(), 3600
    assert [_bad_answer(start + h * hour) for h in (0, 1, 2)] == [
        (1, False), (2, False), (3, False),
    ]
    assert store.backend_streak_is_over("openrouter") is False
    # A good answer before the three hours: the next streak starts at one,
    # and its three hours run from its own first answer.
    assert store.end_backend_failure_streak("openrouter") is False
    assert store.backend_streak_is_over("openrouter") is True
    assert [_bad_answer(start + h * hour) for h in (4, 5, 6.9, 7)] == [
        (1, False), (2, False), (3, False), (4, True),
    ]


def test_a_backend_alert_stays_recorded_until_its_issue_is_closed(pg):
    """grug#2301: a close that has not finished must not lose the alert, and
    must not drop a streak that began meanwhile."""
    from adapters import install_store as store

    start, hour = time.time(), 3600
    assert store.end_backend_failure_streak("openrouter") is False  # no row yet
    for h in (0, 1, 3):
        _bad_answer(start + h * hour)
    assert store.end_backend_failure_streak("openrouter") is True
    assert _bad_answer(start + 4 * hour) == (1, True)
    store.clear_backend_alert("openrouter")
    assert _bad_answer(start + 5 * hour) == (2, True)

    assert store.end_backend_failure_streak("openrouter") is True
    store.clear_backend_alert("openrouter")
    assert store.end_backend_failure_streak("openrouter") is False
    assert _bad_answer(start + 6 * hour) == (1, False)


def test_a_backend_alert_outlives_the_purge(pg):
    """A backend that is seldom called can recover months after its alert.
    Its row must still be there, or its issue would stay open for good."""
    from adapters import install_store as store

    long_ago = time.time() - 200 * 86400
    for h in (0, 1, 3):
        _bad_answer(long_ago + h * 3600)
    with pg.get_pool().connection() as conn:
        conn.execute("DELETE FROM grug_kv WHERE ttl <= EXTRACT(EPOCH FROM now())")
    assert store.end_backend_failure_streak("openrouter") is True


def test_claim_review_per_head_sha_win_once_and_distinct_sha(pg):
    """The historical head_sha argument is an opaque review-input identity.

    The same identity loses on a re-trigger, a different identity wins, a
    missing identity fails open, and an expired claim is free.
    """
    from adapters import pg_install_store as store

    base = dict(
        install_id=7, repo="quadseven/grug", pr_number=12, persona="code_reviewer",
    )
    assert store.claim_review(**base, head_sha="sha-aaa") is True
    assert store.claim_review(**base, head_sha="sha-aaa") is False  # same SHA loses
    assert store.claim_review(**base, head_sha="sha-bbb") is True  # new SHA wins
    assert store.claim_review(**base, head_sha="") is True  # fails OPEN
    # Keyed on PR too: a different PR at the same SHA is a distinct claim.
    assert store.claim_review(
        install_id=7, repo="quadseven/grug", pr_number=99,
        persona="code_reviewer", head_sha="sha-aaa",
    ) is True

    # Expire the sha-aaa claim -> next claim of that SHA must WIN (expired
    # reads as free, matching claim_delivery / DDB-TTL semantics).
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = %s",
            ("REVIEW#7:quadseven/grug:12:code_reviewer:sha-aaa",),
        )
    assert store.claim_review(**base, head_sha="sha-aaa") is True


def test_release_review_claim_makes_failed_head_retryable(pg):
    """A durable attempt that did not publish must not burn the head claim."""
    from adapters import pg_install_store as store

    claim = dict(
        install_id=7,
        repo="quadseven/grug",
        pr_number=12,
        persona="code_reviewer",
        head_sha="sha-retry",
    )
    assert store.claim_review(**claim) is True
    store.release_review_claim(**claim)
    assert store.claim_review(**claim) is True


def test_durable_review_claim_lease_lifecycle(pg):
    """In-flight attempts are busy; completed and legacy claims deduplicate."""
    from adapters import pg_install_store as store

    claim = dict(
        install_id=7,
        repo="quadseven/grug",
        pr_number=12,
        persona="code_reviewer",
        head_sha="snapshot-lease",
    )
    assert store.acquire_review_claim(
        **claim, owner_token="worker-a", lease_seconds=900,
    ) == "acquired"
    with store.get_pool().connection() as conn:
        ttl, lease_expires_at = conn.execute(
            "SELECT ttl, (data->>'lease_expires_at')::bigint FROM grug_kv "
            "WHERE pk = %s",
            ("REVIEW#7:quadseven/grug:12:code_reviewer:snapshot-lease",),
        ).fetchone()
    assert ttl - lease_expires_at > 29 * 86400
    assert store.acquire_review_claim(
        **claim, owner_token="worker-b", lease_seconds=900,
    ) == "busy"
    assert store.renew_review_claim(
        **claim, owner_token="worker-b", lease_seconds=900,
    ) is False
    assert store.renew_review_claim(
        **claim, owner_token="worker-a", lease_seconds=900,
    ) is True
    assert store.release_review_claim(**claim, owner_token="worker-b") is False
    assert store.complete_review_claim(**claim, owner_token="worker-b") is False
    assert store.complete_review_claim(**claim, owner_token="worker-a") is True
    assert store.renew_review_claim(
        **claim, owner_token="worker-a", lease_seconds=900,
    ) is False
    assert store.acquire_review_claim(
        **claim, owner_token="worker-c", lease_seconds=900,
    ) == "completed"

    legacy = {**claim, "head_sha": "legacy-claim"}
    assert store.claim_review(**legacy) is True
    assert store.acquire_review_claim(
        **legacy, owner_token="worker-c", lease_seconds=900,
    ) == "completed"


def test_durable_review_claim_expiry_allows_safe_takeover(pg):
    """An abandoned lease is reclaimable and its old owner cannot delete it."""
    from adapters import pg_install_store as store

    claim = dict(
        install_id=7,
        repo="quadseven/grug",
        pr_number=12,
        persona="code_reviewer",
        head_sha="snapshot-takeover",
    )
    assert store.acquire_review_claim(
        **claim, owner_token="worker-old", lease_seconds=900,
    ) == "acquired"
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = %s",
            ("REVIEW#7:quadseven/grug:12:code_reviewer:snapshot-takeover",),
        )

    assert store.acquire_review_claim(
        **claim, owner_token="worker-new", lease_seconds=900,
    ) == "acquired"
    assert store.release_review_claim(**claim, owner_token="worker-old") is False
    assert store.complete_review_claim(**claim, owner_token="worker-new") is True


def _age_review_claim(store, pk: str, seconds: int) -> None:
    """Let `seconds` pass for one claim: move its expiry that much earlier."""
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET data = jsonb_set(data, '{lease_expires_at}', "
            "to_jsonb((data->>'lease_expires_at')::bigint - %s)) WHERE pk = %s",
            (seconds, pk),
        )


@pytest.mark.parametrize("pod_clock_behind_s", [0, 60])
def test_a_claim_nobody_renews_outlives_the_longest_review(
    pg, monkeypatch, pod_clock_behind_s,
):
    """#2232: a review lives at most 1115s (840 deadline cap, 180 grace, 95 to
    exit). When every renewal fails, a second worker still finds the claim busy
    then, even from a pod whose clock runs 60s behind the database's, and takes
    it over once the 1200s have passed."""
    from adapters import pg_install_store as store
    from personas.code_reviewer.elder_review import _REVIEW_CLAIM_LEASE_SECONDS

    class PodClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(
                datetime.now(timezone.utc).timestamp() - pod_clock_behind_s, tz,
            )

    monkeypatch.setattr(store, "datetime", PodClock)
    claim = dict(
        install_id=7, repo="quadseven/grug", pr_number=12,
        persona="code_reviewer", head_sha=f"snapshot-life-{pod_clock_behind_s}",
    )
    pk = store._review_pk(*claim.values())

    def acquire(owner: str) -> str:
        return store.acquire_review_claim(
            **claim, owner_token=owner, lease_seconds=_REVIEW_CLAIM_LEASE_SECONDS,
        )

    assert acquire("worker-a") == "acquired"
    _age_review_claim(store, pk, 1115)
    assert acquire("worker-b") == "busy"
    _age_review_claim(store, pk, 86)  # 1201s in all
    assert acquire("worker-b") == "acquired"


def test_review_claim_remaining_seconds_reads_the_database_clock(pg):
    """#2232: the wait a busy delivery hides for, from the row's own expiry.
    No row, a completed claim and an expired one all read 0."""
    from adapters import pg_install_store as store

    claim = dict(
        install_id=7, repo="quadseven/grug", pr_number=12,
        persona="code_reviewer", head_sha="snapshot-remaining",
    )
    pk = store._review_pk(*claim.values())
    assert store.review_claim_remaining_seconds(**claim) == 0
    store.acquire_review_claim(**claim, owner_token="worker-a", lease_seconds=1200)
    _age_review_claim(store, pk, 700)
    # 1200 - 700; a few seconds of slack for a slow test machine.
    assert 490 <= store.review_claim_remaining_seconds(**claim) <= 500
    _age_review_claim(store, pk, 600)
    assert store.review_claim_remaining_seconds(**claim) == 0
    assert store.complete_review_claim(**claim, owner_token="worker-a") is True
    assert store.review_claim_remaining_seconds(**claim) == 0


def _settle_elder_terminal(name: str, claim: dict) -> None:
    """Drive one ticket-named terminal transition over the real store."""
    from personas.code_reviewer.elder_review import (
        _MAX_INTENT_DRIFT_REDRIVES,
        RedriveDecision,
        ReviewClaimLease,
        Transition,
        decide_redrive,
    )

    status, lease = ReviewClaimLease.acquire(claim)
    assert status == "acquired" and lease is not None
    assert ReviewClaimLease.acquire(claim) == ("busy", None)
    if name == "complete":
        lease.settle(Transition.COMPLETE, "during review")
        lease.close()
        return
    if name == "re-enqueue-stale":
        # Stale snapshot: hand the claim back, and the pure policy says
        # re-enqueue under the same-sha cap, then give up at it.
        lease.settle(Transition.RELEASE, "for stale snapshot")
        lease.close()
        assert decide_redrive(same_sha=True, job_redrive_count=0) == (
            RedriveDecision("redrive", 1)
        )
        assert decide_redrive(
            same_sha=True, job_redrive_count=_MAX_INTENT_DRIFT_REDRIVES,
        ).action == "give_up"
    else:
        # release+redrive: dispatch failed, so the claim is released for the
        # SQS redelivery to take.
        lease.settle(Transition.RELEASE, "during dispatch")
        lease.close()
    status, retaken = ReviewClaimLease.acquire(claim)
    assert status == "acquired" and retaken is not None
    retaken.settle(Transition.COMPLETE_OR_RELEASE, "after redrive")
    retaken.close()


@pytest.mark.parametrize(
    "name", ["complete", "re-enqueue-stale", "release+redrive"],
)
def test_elder_terminal_transitions_against_real_store(pg, name):
    """Each terminal transition the ticket enumerates (complete /
    re-enqueue-stale / release+redrive) over real Postgres: a rival is
    blocked while the lease is held, and every path ends with the snapshot
    completed so a duplicate delivery dedupes."""
    from personas.code_reviewer.elder_review import (
        ReviewClaimLease,
        release_active_review_claims,
    )

    claim = dict(
        install_id=7,
        repo="quadseven/grug",
        pr_number=12,
        persona="code_reviewer",
        head_sha=f"snapshot-elder-{name}",
    )
    _settle_elder_terminal(name, claim)
    assert ReviewClaimLease.acquire(claim) == ("completed", None)
    assert release_active_review_claims() == 0


def test_elder_shutdown_sweep_releases_real_claim(pg):
    """A claim whose handler never ran its exit is freed by the sweep."""
    from personas.code_reviewer.elder_review import (
        ReviewClaimLease,
        release_active_review_claims,
    )

    claim = dict(
        install_id=7,
        repo="quadseven/grug",
        pr_number=13,
        persona="code_reviewer",
        head_sha="snapshot-elder-sweep",
    )
    status, lease = ReviewClaimLease.acquire(claim)
    assert status == "acquired" and lease is not None
    assert release_active_review_claims() == 1
    lease.abort()
    status, retaken = ReviewClaimLease.acquire(claim)
    assert status == "acquired" and retaken is not None
    retaken.abort()
    retaken.close()
    lease.close()


def test_a_released_delivery_can_be_claimed_again(pg):
    from adapters import pg_install_store as store

    assert store.claim_delivery("answer-1", ttl_seconds=600) is True
    assert store.claim_delivery("answer-2") is True
    assert store.claim_delivery("answer-1", ttl_seconds=600) is False
    store.release_delivery("answer-1")
    assert store.claim_delivery("answer-1", ttl_seconds=600) is True
    assert store.claim_delivery("answer-2") is False


def test_claim_delivery_concurrent_exactly_one_winner(pg):
    """The reason this suite needs REAL Postgres: N racing claimants,
    exactly one True."""
    from adapters import pg_install_store as store

    did = str(uuid.uuid4())
    results: list[bool] = []
    # n=40, not 8. grug#870 found that a structurally identical
    # `INSERT ... ON CONFLICT DO UPDATE ... WHERE ... RETURNING` through the
    # SHARED ConnectionPool over-admitted under contention (7 of 20 threads,
    # 4 of 6 processes) while the same SQL over an unpooled
    # `psycopg.connect()` was clean across 20+ trials. claim_delivery uses
    # that idiom, through that pool, and was only ever raced at n=8 - below
    # the level where the defect surfaced. If this guard is susceptible the
    # failure is not an overshoot, it is the same delivery processed twice.
    n = 40
    barrier = threading.Barrier(n)
    lock = threading.Lock()

    def claim():
        barrier.wait()
        won = store.claim_delivery(did)
        with lock:
            results.append(won)

    threads = [threading.Thread(target=claim) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1, (
        f"expected exactly ONE winner of {n} racing claimants, got "
        f"{results.count(True)} - a second True means one webhook delivery "
        "is processed twice"
    )
    assert results.count(False) == n - 1


def test_claim_delivery_concurrent_expired_takeover_exactly_one_winner(pg):
    """The takeover WHERE clause's race: N claimants see the SAME expired
    row; ON CONFLICT re-evaluation against the winner's committed tuple
    must yield exactly one True (audit M7 - the arm the fresh-pk race
    never exercises)."""
    from adapters import pg_install_store as store

    did = str(uuid.uuid4())
    assert store.claim_delivery(did) is True
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = %s",
            (f"DELIVERY#{did}",),
        )

    results: list[bool] = []
    barrier = threading.Barrier(8)

    def claim():
        barrier.wait()
        results.append(store.claim_delivery(did))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    assert results.count(False) == 7


def test_comment_records_roundtrip_and_ttl_filtering(pg):
    from adapters import pg_install_store as store

    store.put_comment_record(
        install_id=1,
        comment_id=100,
        repo="o/r",
        pr_number=5,
        review_span_context={"trace": "t"},
        finding_tags={"k": "v"},
    )
    recs = store.list_comment_records(1)
    assert recs[0]["comment_id"] == 100 and recs[0]["last_verdict"] is None

    store.update_comment_record_reaction(install_id=1, comment_id=100, verdict="up")
    assert store.list_comment_records(1)[0]["last_verdict"] == "up"

    # Expired records vanish from reads even before any purge runs.
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE sk = 'CRCOMMENT#100'"
        )
    assert store.list_comment_records(1) == []


def test_list_comment_records_for_pr_filters_by_repo_and_pr(pg):
    """grug#743 (Sentinel's abandoned-finding check): scoped to ONE PR,
    not the whole install's 30-day comment history."""
    from adapters import pg_install_store as store

    store.put_comment_record(
        install_id=1, comment_id=200, repo="o/r", pr_number=5,
        review_span_context=None, finding_tags={"severity": "high"},
    )
    store.put_comment_record(
        install_id=1, comment_id=201, repo="o/r", pr_number=6,  # different PR
        review_span_context=None, finding_tags={"severity": "high"},
    )
    store.put_comment_record(
        install_id=1, comment_id=202, repo="o/other", pr_number=5,  # different repo
        review_span_context=None, finding_tags={"severity": "high"},
    )
    recs = store.list_comment_records_for_pr(1, "o/r", 5)
    assert [r["comment_id"] for r in recs] == [200]


def test_comment_record_resolution_merges_and_clears(pg):
    """#1187: living review stores the finding's state beside its reaction
    verdict; the sparse merge leaves `last_verdict` intact, and the PR
    lister must decode the field (it whitelists fields)."""
    from adapters import pg_install_store as store

    store.put_comment_record(
        install_id=1, comment_id=300, repo="o/r", pr_number=5,
        review_span_context=None, finding_tags={"severity": "high"},
    )
    store.update_comment_record_reaction(install_id=1, comment_id=300, verdict="confirmed")
    store.update_comment_record_resolution(
        install_id=1, comment_id=300, state="addressed", sha="abc1234",
    )
    [rec] = store.list_comment_records_for_pr(1, "o/r", 5)
    assert rec["resolution"] == {"state": "addressed", "sha": "abc1234"}
    assert rec["last_verdict"] == "confirmed"

    store.update_comment_record_resolution(install_id=1, comment_id=300, state=None)
    [rec] = store.list_comment_records_for_pr(1, "o/r", 5)
    assert "resolution" not in rec


def test_learnings_roundtrip_dedup_and_ttl(pg):
    from adapters import pg_install_store as store

    store.put_learning(
        repo="o/r", text="  prefer early returns with error codes  ",
        scope_path="**/middleware/*.py", source_pr=7,
        source_comment_id=100, author="dev",
    )
    got = store.list_learnings("o/r")
    assert len(got) == 1
    row = got[0]
    assert row["text"] == "prefer early returns with error codes"  # stripped
    assert row["scope_path"] == "**/middleware/*.py"
    assert row["source_pr"] == 7 and row["author"] == "dev"
    assert row["usage_count"] == 0 and row["last_used_at"] == ""
    first_created = row["created_at"]
    assert row["reinforced_at"] == first_created  # first teach: same as created

    # Re-teaching the SAME rule (whitespace-different) heals in place: same
    # digest, no duplicate row. The LATEST teaching's mutable fields win (so a
    # scope change is honored and the ack stays truthful), but created_at and
    # usage counters are preserved from the first teach.
    store.put_learning(
        repo="o/r", text="prefer early returns with error codes",
        scope_path="**/api/*.py", source_pr=9, author="other",
        created_at="2099-01-01T00:00:00+00:00",  # a distinct re-teach stamp
    )
    again = store.list_learnings("o/r")
    assert len(again) == 1
    assert again[0]["created_at"] == first_created  # first-taught time preserved
    assert again[0]["usage_count"] == 0  # counters preserved
    assert again[0]["scope_path"] == "**/api/*.py"  # newest scope wins
    assert again[0]["source_pr"] == 9  # newest provenance wins
    # reinforced_at moved to the re-teach stamp (drives prompt-window ordering),
    # while created_at stayed at the first teach.
    assert again[0]["reinforced_at"] == "2099-01-01T00:00:00+00:00"

    # A DIFFERENT rule is a distinct row; repo-scoped isolation holds.
    store.put_learning(repo="o/r", text="name the caller when it is not updated")
    assert len(store.list_learnings("o/r")) == 2
    assert store.list_learnings("other/repo") == []

    # Expired learnings vanish from reads even before any purge runs.
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = 'LEARN#o/r'"
        )
    assert store.list_learnings("o/r") == []


def test_get_comment_record_single_lookup(pg):
    from adapters import pg_install_store as store

    store.put_comment_record(
        install_id=1, comment_id=555, repo="o/r", pr_number=5,
        review_span_context=None, finding_tags={"rule_name": "early-return"},
        finding_text="consider early return",
    )
    rec = store.get_comment_record(1, 555)
    assert rec is not None
    assert rec["comment_id"] == 555 and rec["repo"] == "o/r"
    assert rec["finding_tags"]["rule_name"] == "early-return"
    # Unknown comment id -> None (a reply to a non-grug comment).
    assert store.get_comment_record(1, 999) is None


# ---------------------------------------------------------------------------
# user store (KMS faked - the envelope is out of scope, storage is not)
# ---------------------------------------------------------------------------


def _seed_user(pg, user_id: str, *, allowlisted: bool) -> None:
    from adapters.pg_base import encode_attrs, get_pool

    with get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO grug_kv (pk, sk, data) VALUES (%s, 'META', %s) "
            "ON CONFLICT (pk, sk) DO UPDATE SET data = excluded.data",
            (
                f"USER#{user_id}",
                encode_attrs(
                    {
                        "login": f"u{user_id}",
                        "role": "user",
                        "tier": "free",
                        "allowlisted": allowlisted,
                        "created_at": "2026-01-01T00:00:00+00:00",
                    }
                ),
            ),
        )


@pytest.fixture()
def fake_kms(monkeypatch):
    """Reversible fake envelope: ciphertext = b'enc:' + plaintext bytes.
    Exercises the bytes-through-jsonb codec end-to-end."""
    import crypto.kms_envelope as kms

    monkeypatch.setattr(
        kms,
        "encrypt_for_user",
        lambda *, plaintext, user_id, item_type: b"enc:" + plaintext.encode(),
    )
    monkeypatch.setattr(
        kms,
        "decrypt_for_user",
        lambda *, blob, user_id, item_type: blob[4:].decode(),
    )
    return kms


def test_oauth_upsert_defaults_then_preserves_admin_changes(pg, fake_kms):
    from adapters import pg_user_store as users

    ident = users.upsert_oauth_user(
        github_user_id="9", login="grug", oauth_access_token="tok-1"
    )
    assert (ident.role, ident.tier, ident.allowlisted) == ("user", "free", False)
    created = ident.created_at

    # Admin flips fields between logins...
    users.update_user_fields("9", {"allowlisted": True, "role": "admin"})
    # ...and a re-auth must NOT revert them (lost-update parity).
    ident2 = users.upsert_oauth_user(
        github_user_id="9", login="grug", oauth_access_token="tok-2"
    )
    assert ident2.allowlisted is True and ident2.role == "admin"
    assert ident2.created_at == created

    got = users.get_user_with_tokens("9")
    assert got.oauth_access_token == "tok-2"
    assert got.oauth_refresh_token is None


def test_refresh_blob_preserved_when_not_rotated(pg, fake_kms):
    from adapters import pg_user_store as users

    users.upsert_oauth_user(
        github_user_id="3",
        login="x",
        oauth_access_token="a1",
        oauth_refresh_token="r1",
    )
    # Re-auth WITHOUT a refresh token must keep the old one (Seer HIGH #39).
    users.upsert_oauth_user(github_user_id="3", login="x", oauth_access_token="a2")
    got = users.get_user_with_tokens("3")
    assert got.oauth_access_token == "a2"
    assert got.oauth_refresh_token == "r1"


def test_delete_user_state_preserves_identity(pg, fake_kms):
    from adapters import pg_user_store as users

    users.upsert_oauth_user(github_user_id="4", login="y", oauth_access_token="a")
    users.update_user_fields("4", {"role": "admin", "tier": "lifetime"})
    users.delete_user_state("4")
    ident = users.get_user("4")
    assert ident.role == "admin" and ident.tier == "lifetime"  # CRITICAL 4x parity
    got = users.get_user_with_tokens("4")
    assert got.oauth_access_token == ""  # blobs gone


def test_corrupt_blob_purges_and_returns_none(pg, fake_kms, monkeypatch):
    import crypto.kms_envelope as kms
    from adapters import pg_user_store as users

    users.upsert_oauth_user(github_user_id="6", login="z", oauth_access_token="a")

    def boom(*, blob, user_id, item_type):
        raise kms.CredentialBlobCorrupt("bad blob")

    monkeypatch.setattr(kms, "decrypt_for_user", boom)
    assert users.get_user_with_tokens("6") is None
    # Identity survives the purge; blobs are gone.
    assert users.get_user("6").login == "z"
    with users.get_pool().connection() as conn:
        (data,) = conn.execute(
            "SELECT data FROM grug_kv WHERE pk = 'USER#6'"
        ).fetchone()
    assert "oauth_access_token_blob" not in data


def test_admin_scan_and_update(pg, fake_kms):
    from adapters import pg_user_store as users
    from adapters import pg_install_store as store

    users.upsert_oauth_user(github_user_id="1", login="a", oauth_access_token="t")
    store.record_installation(
        install_id=9, account_login="o", account_type="Org", installed_by_user_id=1
    )
    assert [i["PK"] for i in users.scan_meta_items(pk_prefix="USER#")] == ["USER#1"]
    assert [i["PK"] for i in users.scan_meta_items(pk_prefix="INST#")] == ["INST#9"]
    new = users.update_user_fields("1", {"tier": "paid"})
    assert new["tier"] == "paid"
    assert users.get_user_item("1")["tier"] == "paid"


# ---------------------------------------------------------------------------
# stage-7 coverage round (PR #366): assertions the deleted DDB-fake suites
# carried that nothing else asserted against the REAL store
# ---------------------------------------------------------------------------


def test_is_persona_enabled_matrix(pg):
    """The webhook gate every event passes through - every dispatcher test
    mocks it, so this is its ONLY non-mocked execution."""
    from adapters import pg_install_store as store

    # Row-less repo: every persona defaults enabled.
    assert store.is_persona_enabled(1, 2, "tpm") is True
    assert store.is_persona_enabled(1, 2, "code_reviewer") is True

    store.set_repo_config(
        install_id=1, repo_id=2, repo_full_name="o/r",
        tpm_enabled=False, updated_by_user_id="9",
    )
    assert store.is_persona_enabled(1, 2, "tpm") is False
    assert store.is_persona_enabled(1, 2, "code_reviewer") is True  # untouched
    # Unknown persona (no <name>_enabled key) fails open to enabled.
    assert store.is_persona_enabled(1, 2, "release-manager") is True


def test_set_repo_config_code_reviewer_fields_round_trip(pg):
    """The dashboard's Elder enable/blocking toggles - the route tests mock
    set_repo_config entirely, so the kwarg branches run only here."""
    from adapters import pg_install_store as store

    store.set_repo_config(
        install_id=1, repo_id=2, repo_full_name="o/r",
        tpm_enabled=True, updated_by_user_id="9",
        code_reviewer_enabled=False, code_reviewer_blocking=True,
    )
    cfg = store.get_repo_config(1, 2)
    assert cfg["code_reviewer_enabled"] is False
    assert cfg["code_reviewer_blocking"] is True
    assert cfg["tpm_enabled"] is True
    assert store.is_persona_enabled(1, 2, "code_reviewer") is False

    # Re-enable without the blocking kwarg flips ONLY the enabled bit;
    # blocking persists (sparse merge).
    store.set_repo_config(
        install_id=1, repo_id=2, repo_full_name="o/r",
        tpm_enabled=True, updated_by_user_id="9", code_reviewer_enabled=True,
    )
    cfg = store.get_repo_config(1, 2)
    assert cfg["code_reviewer_enabled"] is True
    assert cfg["code_reviewer_blocking"] is True


def test_repo_config_new_default_key_flows_end_to_end(pg, monkeypatch):
    """#465 acceptance: config flags are DERIVED from
    _DEFAULT_PERSONA_CONFIG - adding a key must make the flag work
    end-to-end (defaults on missing row, set_repo_config write path,
    get_repo_config read path, is_persona_enabled gate) with no other
    store edit."""
    from adapters import pg_install_store as store

    monkeypatch.setattr(
        store, "_DEFAULT_PERSONA_CONFIG",
        {**store._DEFAULT_PERSONA_CONFIG, "toy_enabled": True},
    )

    # Missing row: the new key appears with its default.
    cfg = store.get_repo_config(1, 33)
    assert cfg["toy_enabled"] is True
    assert store.is_persona_enabled(1, 33, "toy") is True

    # Update path accepts the new key with zero set_repo_config edits.
    store.set_repo_config(
        install_id=1, repo_id=33, repo_full_name="o/r",
        updated_by_user_id="9", toy_enabled=False,
    )
    cfg = store.get_repo_config(1, 33)
    assert cfg["toy_enabled"] is False
    assert store.is_persona_enabled(1, 33, "toy") is False
    # Untouched personas keep their defaults on the same row.
    assert cfg["tpm_enabled"] is True


def test_set_repo_config_rejects_unknown_flag(pg):
    """Typo protection parity: an unknown persona flag must raise
    TypeError (the old explicit-kwargs signature raised TypeError for
    unexpected keywords; the generic form keeps that contract)."""
    from adapters import pg_install_store as store

    with pytest.raises(TypeError):
        store.set_repo_config(
            install_id=1, repo_id=34, repo_full_name="o/r",
            updated_by_user_id="9", tmp_enabled=True,  # typo'd flag
        )


def test_set_repo_config_rejects_non_bool_flag_value(pg):
    """Audit #477 M3: values get the same rigor as keys - bool("false")
    is True, so a stringly-typed caller would silently ENABLE what it
    meant to disable."""
    from adapters import pg_install_store as store

    with pytest.raises(TypeError, match="bool or None"):
        store.set_repo_config(
            install_id=1, repo_id=35, repo_full_name="o/r",
            updated_by_user_id="9", tpm_enabled="false",
        )


def test_re_auth_with_new_refresh_replaces(pg, fake_kms):
    """The overshoot direction of refresh-preserve: rotation must REPLACE,
    not keep the stale blob (the failure mode a 'preserve' fix invites)."""
    from adapters import pg_user_store as users

    users.upsert_oauth_user(
        github_user_id="3", login="x",
        oauth_access_token="a1", oauth_refresh_token="r1",
    )
    users.upsert_oauth_user(
        github_user_id="3", login="x",
        oauth_access_token="a2", oauth_refresh_token="r2",
    )
    got = users.get_user_with_tokens("3")
    assert got.oauth_access_token == "a2"
    assert got.oauth_refresh_token == "r2"


def test_check_verdict_families_round_trip_and_stay_sparse(pg):
    from adapters import pg_install_store as store

    common = dict(
        install_id=778, persona="elder", repo="o/r", pr_number=1,
        conclusion="success", summary="s", findings_count=0, blocking=False,
        created_at="2026-05-16T00:00:00+00:00",
    )
    store.put_check_verdict(
        head_sha="a" * 40, author_family="claude", reviewer_family="laguna", **common,
    )
    store.put_check_verdict(head_sha="b" * 40, **common)
    rows = {row["head_sha"][0]: row for row in store.list_check_verdicts(778)}
    assert rows["a"]["author_family"] == "claude"
    assert rows["a"]["reviewer_family"] == "laguna"
    assert "author_family" not in rows["b"]
    assert "reviewer_family" not in rows["b"]


def test_check_verdict_degraded_reason_round_trips_as_errored(pg):
    """/activity's errored filter depends on the degraded write arm; the
    sparse-when-absent arm alone leaves it unexecuted."""
    from adapters import pg_install_store as store

    store.put_check_verdict(
        install_id=1, persona="elder", repo="o/r", pr_number=1,
        head_sha="abc", conclusion="neutral", summary="s",
        findings_count=0, blocking=False,
        created_at="2026-06-12T00:00:00+00:00",
        degraded_reason="all_backends_failed",
    )
    row = store.list_check_verdicts(1)[0]
    assert row["degraded_reason"] == "all_backends_failed"
    assert row["verdict"] == "errored"  # never 'pass' on a degraded run


def test_put_paths_write_future_ttl(pg):
    """The TTL_LIVE filter tests manually expire rows - which never proves
    the put paths WRITE a ttl. A NULL-ttl regression would accumulate rows
    forever while every filter test stays green."""
    import time as _time

    from adapters import pg_install_store as store

    store.put_comment_record(
        install_id=1, comment_id=100, repo="o/r", pr_number=5,
        review_span_context={}, finding_tags={},
    )
    store.put_check_verdict(
        install_id=1, persona="elder", repo="o/r", pr_number=1,
        head_sha="abc", conclusion="neutral", summary="s",
        findings_count=0, blocking=False,
        created_at="2026-06-12T00:00:00+00:00",
    )
    assert store.claim_delivery("ttl-probe") is True

    now = _time.time()
    day = 86400
    with store.get_pool().connection() as conn:
        rows = dict(
            conn.execute("SELECT sk, ttl FROM grug_kv WHERE ttl IS NOT NULL").fetchall()
        )
    assert now + 29 * day < rows["CRCOMMENT#100"] <= now + 31 * day
    assert now + 89 * day < rows["ACT#abc#elder"] <= now + 91 * day
    assert now + 23 * 3600 < rows["META"] <= now + 25 * 3600  # DELIVERY# claim


def test_comment_record_span_and_tags_round_trip(pg):
    """Reaction attribution survives the Postgres JSON round trip for
    both legacy scalar spans and the full ensemble producer list."""
    from adapters import pg_install_store as store

    origins = [
        {
            "backend": "poolside",
            "model": "poolside/laguna-m.1",
            "review_span_context": {"trace_id": "t1", "span_id": "s1"},
        },
        {
            "backend": "openrouter",
            "model": "anthropic/claude-opus-4.7",
            "review_span_context": {"trace_id": "t2", "span_id": "s2"},
        },
    ]
    store.put_comment_record(
        install_id=1, comment_id=100, repo="o/r", pr_number=5,
        review_span_context={"trace_id": "t1", "span_id": "s1"},
        finding_tags={"rule": "no-bare-except", "file": "x.py"},
        finding_origins=origins,
        finding_text="Exception is silently discarded.",
        head_sha="abc123",
        author_login="alice",
    )
    rec = store.list_comment_records(1)[0]
    assert rec["review_span_context"] == {"trace_id": "t1", "span_id": "s1"}
    assert rec["finding_tags"] == {"rule": "no-bare-except", "file": "x.py"}
    assert rec["finding_origins"] == origins
    assert rec["finding_text"] == "Exception is silently discarded."
    assert rec["head_sha"] == "abc123"
    assert rec["author_login"] == "alice"
    assert rec["trust_reactors"] is True


def test_allowlist_edges_missing_row_and_mixed_set(pg):
    from adapters import pg_install_store as store
    from adapters import pg_user_store as users

    assert store.is_install_allowlisted(404) is False  # no INST row at all
    assert store.list_allowlisted_installs() == []

    for iid, uid, allowed in ((1, "11", True), (2, "22", False), (3, "33", True)):
        store.record_installation(
            install_id=iid, account_login=f"a{iid}", account_type="User",
            installed_by_user_id=int(uid),
        )
        _seed_user(pg, uid, allowlisted=False)
        if allowed:
            users.update_user_fields(uid, {"allowlisted": True})
    assert store.list_allowlisted_installs() == [1, 3]


def test_list_all_install_ids_is_unfiltered_by_allowlist(pg):
    """grug#842: reconciliation needs every INST# row's id, including one
    whose installer never got allowlisted - list_allowlisted_installs
    filters exactly this away, so it cannot be the source of truth for
    the missing-from-store/stale-in-store comparison."""
    from adapters import pg_install_store as store

    assert store.list_all_install_ids() == []
    store.record_installation(
        install_id=1, account_login="a1", account_type="User", installed_by_user_id=11,
    )
    store.record_installation(
        install_id=2, account_login="a2", account_type="User", installed_by_user_id=22,
    )
    assert sorted(store.list_all_install_ids()) == [1, 2]
    assert store.list_allowlisted_installs() == []  # neither installer is allowlisted


def test_scan_meta_items_excludes_ttl_expired(pg):
    from adapters import pg_user_store as users

    _seed_user(pg, "1", allowlisted=False)
    _seed_user(pg, "2", allowlisted=False)
    with users.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE pk = 'USER#2'"
        )
    assert [i["PK"] for i in users.scan_meta_items(pk_prefix="USER#")] == ["USER#1"]


def test_guard_flags_round_trip(pg):
    """#466: guard_enabled/guard_blocking flow through the generic
    plumbing (defaults, write, read, gate) with no store edits beyond
    the _DEFAULT_PERSONA_CONFIG keys."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(1, 44)
    assert cfg["guard_enabled"] is True and cfg["guard_blocking"] is False
    assert store.is_persona_enabled(1, 44, "guard") is True

    store.set_repo_config(
        install_id=1, repo_id=44, repo_full_name="o/r",
        updated_by_user_id="9", guard_enabled=False, guard_blocking=True,
    )
    cfg = store.get_repo_config(1, 44)
    assert cfg["guard_enabled"] is False and cfg["guard_blocking"] is True
    assert store.is_persona_enabled(1, 44, "guard") is False


def test_claim_pulse_nudge_win_once(pg):
    """#472: the Pulse nudge claim is win-once per (install, repo, pr)
    inside the TTL window - the idempotency that makes 'exactly one
    nudge' true across poller runs."""
    from adapters import pg_install_store as store

    assert store.claim_pulse_nudge(1, "o/r", 5) is True
    assert store.claim_pulse_nudge(1, "o/r", 5) is False   # window held
    assert store.claim_pulse_nudge(1, "o/r", 6) is True    # different PR
    assert store.claim_pulse_nudge(2, "o/r", 5) is True    # different install


def test_release_pulse_nudge_allows_retry(pg):
    """Codex PR #489: releasing a claim after a failed comment POST lets
    the next poller tick retry."""
    from adapters import pg_install_store as store

    assert store.claim_pulse_nudge(1, "o/r", 7) is True
    assert store.claim_pulse_nudge(1, "o/r", 7) is False
    store.release_pulse_nudge(1, "o/r", 7)
    assert store.claim_pulse_nudge(1, "o/r", 7) is True  # slot free again


def test_claim_stale_neutral_requeue_is_win_once_per_head(pg):
    """grug#1872: the stale-NEUTRAL Elder re-queue is held per (install,
    repo, head), so a re-review that itself concludes NEUTRAL is never
    re-queued again on the same head."""
    from adapters import pg_install_store as store

    assert store.claim_stale_neutral_requeue(1, "o/r", "abc") is True
    assert store.claim_stale_neutral_requeue(1, "o/r", "abc") is False
    assert store.claim_stale_neutral_requeue(1, "o/r", "def") is True    # new push
    assert store.claim_stale_neutral_requeue(1, "o/r2", "abc") is True   # other repo
    assert store.claim_stale_neutral_requeue(2, "o/r", "abc") is True    # other install


def test_release_stale_neutral_requeue_allows_retry(pg):
    """A failed rerun-queue send releases the claim so the next tick retries."""
    from adapters import pg_install_store as store

    assert store.claim_stale_neutral_requeue(1, "o/r", "abc") is True
    store.release_stale_neutral_requeue(1, "o/r", "abc")
    assert store.claim_stale_neutral_requeue(1, "o/r", "abc") is True


def test_warder_pulse_flags_flow_through_config(pg):
    """Codex PR #489: warder_enabled/pulse_enabled reachable end-to-end
    through the generic store plumbing."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(1, 55)
    assert cfg["warder_enabled"] is False and cfg["pulse_enabled"] is False
    assert cfg["pulse_delivery"] == "label"
    store.set_repo_config(
        install_id=1, repo_id=55, repo_full_name="o/r",
        updated_by_user_id="9", warder_enabled=True, pulse_enabled=True,
        pulse_delivery="comment",
    )
    cfg = store.get_repo_config(1, 55)
    assert cfg["warder_enabled"] is True and cfg["pulse_enabled"] is True
    assert cfg["pulse_delivery"] == "comment"
    assert store.is_persona_enabled(1, 55, "warder") is True
    assert store.is_persona_enabled(1, 55, "pulse") is True


def test_smasher_flag_flows_through_config(pg):
    """codex peer-review PR #494: smasher_enabled reachable end-to-end via the
    config API path, so the documented per-repo opt-in actually enables the
    registry dispatch gate (was unreachable - RepoConfigPayload didn't declare
    it)."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(1, 57)
    assert cfg["smasher_enabled"] is False  # opt-in default
    assert store.is_persona_enabled(1, 57, "smasher") is False
    store.set_repo_config(
        install_id=1, repo_id=57, repo_full_name="o/r",
        updated_by_user_id="9", smasher_enabled=True,
    )
    cfg = store.get_repo_config(1, 57)
    assert cfg["smasher_enabled"] is True
    assert store.is_persona_enabled(1, 57, "smasher") is True


def test_list_pulse_enabled_repos_targets_only_enabled(pg):
    """Codex PR #489 r2: Pulse targets CONFIGURED repos from the store -
    no discovery paging, no starvation."""
    from adapters import pg_install_store as store

    store.set_repo_config(install_id=3, repo_id=101, repo_full_name="o/on",
                          updated_by_user_id="9", pulse_enabled=True)
    store.set_repo_config(install_id=3, repo_id=102, repo_full_name="o/off",
                          updated_by_user_id="9", pulse_enabled=False)
    store.set_repo_config(install_id=3, repo_id=103, repo_full_name="o/unset",
                          updated_by_user_id="9")
    rows = store.list_pulse_enabled_repos(3)
    assert rows == [{"id": 101, "full_name": "o/on"}]


def test_dep_watch_flag_and_targeting(pg):
    """#491: dep_watch_enabled flows through config (an EXTRA repo flag,
    not a persona pair) and the store-driven targeting lists only
    enabled repos; the weekly report claim is win-once."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(4, 201)
    assert cfg["dep_watch_enabled"] is False
    store.set_repo_config(install_id=4, repo_id=201, repo_full_name="o/dep",
                          updated_by_user_id="9", dep_watch_enabled=True)
    store.set_repo_config(install_id=4, repo_id=202, repo_full_name="o/no",
                          updated_by_user_id="9")
    assert store.get_repo_config(4, 201)["dep_watch_enabled"] is True
    assert store.list_dep_watch_repos(4) == [{"id": 201, "full_name": "o/dep"}]
    assert store.claim_dep_watch_report(4, "o/dep") is True
    assert store.claim_dep_watch_report(4, "o/dep") is False


def test_check_run_reconcile_flag_and_targeting(pg):
    """grug#947: check_run_reconcile_enabled is an EXTRA repo flag (default
    off, store-driven targeting), same shape as dep_watch."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(5, 301)
    assert cfg["check_run_reconcile_enabled"] is False
    store.set_repo_config(install_id=5, repo_id=301, repo_full_name="o/on",
                          updated_by_user_id="9", check_run_reconcile_enabled=True)
    store.set_repo_config(install_id=5, repo_id=302, repo_full_name="o/off",
                          updated_by_user_id="9")
    assert store.get_repo_config(5, 301)["check_run_reconcile_enabled"] is True
    assert store.list_check_run_reconcile_repos(5) == [{"id": 301, "full_name": "o/on"}]


def test_in_scope_blocking_round_trip(pg):
    """Chief reads `tpm_in_scope_blocking`; a store that does not keep it
    leaves the `in-scope` row advisory whatever the operator saved."""
    from adapters import pg_install_store as store

    assert store.get_repo_config(5, 401)["tpm_in_scope_blocking"] is False
    store.set_repo_config(install_id=5, repo_id=401, repo_full_name="o/r",
                          updated_by_user_id="9", tpm_in_scope_blocking=True)
    assert store.get_repo_config(5, 401)["tpm_in_scope_blocking"] is True
    store.set_repo_config(install_id=5, repo_id=401, repo_full_name="o/r",
                          updated_by_user_id="9", dep_watch_enabled=True)
    assert store.get_repo_config(5, 401)["tpm_in_scope_blocking"] is True


def test_open_box_blocking_round_trip(pg):
    """Chief reads `tpm_open_box_blocking`; a store that does not keep it
    leaves the `open-box` row advisory whatever the operator saved."""
    from adapters import pg_install_store as store

    assert store.get_repo_config(5, 401)["tpm_open_box_blocking"] is False
    store.set_repo_config(install_id=5, repo_id=401, repo_full_name="o/r",
                          updated_by_user_id="9", tpm_open_box_blocking=True)
    assert store.get_repo_config(5, 401)["tpm_open_box_blocking"] is True
    store.set_repo_config(install_id=5, repo_id=401, repo_full_name="o/r",
                          updated_by_user_id="9", dep_watch_enabled=True)
    assert store.get_repo_config(5, 401)["tpm_open_box_blocking"] is True


def test_complexity_caps_round_trip(pg):
    """grug#1041: per-repo complexity caps are ints. An absent row and an
    absent field both read back as None (the scanner then applies its env
    default, so the default lives in one place); a set value round-trips; a
    non-positive or non-int value is rejected at write time."""
    from adapters import pg_install_store as store

    # Absent row.
    assert store.get_repo_config(5, 401)["complexity_cyclomatic_cap"] is None
    # Absent field on an existing row.
    store.set_repo_config(install_id=5, repo_id=402, repo_full_name="o/r",
                          updated_by_user_id="9", tpm_enabled=True)
    cfg = store.get_repo_config(5, 402)
    assert cfg["complexity_cyclomatic_cap"] is None
    assert cfg["complexity_cognitive_cap"] is None
    # Set value.
    store.set_repo_config(install_id=5, repo_id=402, repo_full_name="o/r",
                          updated_by_user_id="9", complexity_cyclomatic_cap=30,
                          complexity_cognitive_cap=40)
    cfg = store.get_repo_config(5, 402)
    assert cfg["complexity_cyclomatic_cap"] == 30
    assert cfg["complexity_cognitive_cap"] == 40
    # Rejected values.
    for bad in (0, -3, "15", True, 2.5):
        with pytest.raises(ValueError, match="positive integer"):
            store.set_repo_config(install_id=5, repo_id=403, repo_full_name="o/r3",
                                  updated_by_user_id="9",
                                  complexity_cyclomatic_cap=bad)


def test_complexity_caps_unreadable_stored_value_reads_back_unset(pg):
    """grug#1041 review: `get_repo_config` is called by the dashboard listing and
    the enforcement pass with no fallback around it, so a stored cap that is not
    a clean in-range int (hand-edited row, legacy bool) must read back as unset
    instead of raising and failing the whole call."""
    from adapters import pg_install_store as store

    for repo_id, bad in ((410, "abc"), (411, True), (412, 0), (413, 99999), (414, [1])):
        store._merge_attrs(
            store._inst_pk(5), store._repo_sk(repo_id),
            {"repo_full_name": "o/r", "complexity_cyclomatic_cap": bad,
             "complexity_cognitive_cap": 40},
        )
        cfg = store.get_repo_config(5, repo_id)
        assert cfg["complexity_cyclomatic_cap"] is None, bad
        # A readable sibling value on the same row is unaffected.
        assert cfg["complexity_cognitive_cap"] == 40


def test_guard_hygiene_dead_ref_patterns_round_trip(pg):
    """#778: dead-ref patterns are per-install DATA, not a bool flag - the
    store must round-trip a list of strings, default to an empty tuple on
    a missing/unset row, and reject a non-list/empty-string value the same
    way set_repo_config guards every other flag's type."""
    from adapters import pg_install_store as store

    cfg = store.get_repo_config(5, 301)
    assert cfg["guard_hygiene_dead_ref_patterns"] == ()

    store.set_repo_config(
        install_id=5, repo_id=301, repo_full_name="o/r",
        updated_by_user_id="9",
        guard_hygiene_dead_ref_patterns=["/old/cluster", "old-host.internal"],
    )
    cfg = store.get_repo_config(5, 301)
    assert cfg["guard_hygiene_dead_ref_patterns"] == ("/old/cluster", "old-host.internal")
    # Untouched flags on the same row keep their defaults.
    assert cfg["guard_hygiene_watch_enabled"] is False

    with pytest.raises(ValueError, match="non-empty"):
        store.set_repo_config(
            install_id=5, repo_id=302, repo_full_name="o/r2",
            updated_by_user_id="9",
            guard_hygiene_dead_ref_patterns=["ok", ""],
        )
    with pytest.raises(ValueError, match="non-empty"):
        store.set_repo_config(
            install_id=5, repo_id=303, repo_full_name="o/r3",
            updated_by_user_id="9",
            guard_hygiene_dead_ref_patterns="not-a-list",
        )


def test_ledger_exemplars_cache_and_corpus_scan_exclusion(pg):
    """#538: exemplars cache round-trips under sk=EXEMPLARS, and BOTH
    derived rows (PRACTICES + EXEMPLARS) are excluded from the corpus
    scan - a cached derivation leaking into list_ledger_rows would feed
    Elder its own output as ground truth. SQL-level guarantee, so it
    needs the real store (the injectable-mock tests cannot catch a
    NOT IN typo)."""
    from adapters import pg_install_store as store

    repo = "o/ledger"
    store.put_ledger_row({
        "repo": repo, "pr": 1, "reviewer": "codex", "severity": "HIGH",
        "class": "correctness", "finding": "real row", "verdict": "fixed",
    })
    store.put_repo_practices(repo, [{"finding_class": "correctness",
                                     "rule": "r", "hits": 1,
                                     "example_prs": [1], "last_pr": 1}])
    store.put_repo_exemplars(repo, [{"class": "correctness",
                                     "severity": "HIGH",
                                     "finding": "real row", "pr": 1}])
    corpus = store.list_ledger_rows(repo)
    assert len(corpus) == 1
    assert corpus[0]["finding"] == "real row"
    exemplars = store.get_repo_exemplars(repo)
    assert exemplars == [{"class": "correctness", "severity": "HIGH",
                          "finding": "real row", "pr": 1}]
    assert store.get_repo_exemplars("o/none") == []


def test_second_lineage_finding_keeps_first_observation_across_pushes(pg):
    from adapters import pg_install_store as store

    finding = {
        "repo": "o/ledger", "pr": 1, "reviewer": "elder-second-lineage",
        "severity": "high", "class": "security", "finding": "finding",
        "verdict": "second-only", "evidence": "second-lineage:a.py:1:security",
        "ts": "2026-05-04T12:00:00+00:00", "head_sha": "first",
    }
    store.put_ledger_row(finding)
    store.put_ledger_row({**finding, "ts": "2026-05-11T12:00:00+00:00", "head_sha": "later"})

    rows = store.list_ledger_rows("o/ledger")
    assert [(r["ts"], r["head_sha"]) for r in rows] == [(finding["ts"], "first")]

    store.put_ledger_row({**finding, "pr": 2, "ts": ""})
    store.put_ledger_row({**finding, "pr": 2})
    store.put_ledger_row({**finding, "pr": 3, "ts": "2026-05-11T00:00:00+00:00"})
    store.put_ledger_row({**finding, "pr": 4, "reviewer": "elder"})
    start, end = date(2026, 5, 4), date(2026, 5, 11)
    assert [r["pr"] for r in store.list_second_lineage_rows(start, end)] == [1]

    assert store.get_second_lineage_report(start) is None
    assert store.put_second_lineage_report(start, {"findings": 1})
    assert not store.put_second_lineage_report(start, {"findings": 2})
    assert store.get_second_lineage_report(start)["findings"] == 1


def test_ledger_verdict_filter_applies_before_limit(pg):
    """The verdict predicate sits in the query, so LIMIT counts matches: the
    match sorted past `limit` non-matching rows is still returned, and rows
    written through put_ledger_row are bounded by `limit` once filtered."""
    from adapters import pg_install_store as store

    repo = "o/sparse"
    for pr, verdict in ((1, "declined"), (2, "declined"), (3, "fixed"), (4, "fixed")):
        store.put_ledger_row({
            "repo": repo, "pr": pr, "reviewer": "codex", "severity": "HIGH",
            "class": "correctness", "finding": f"row {pr}", "verdict": verdict,
        })
    rows = store.list_ledger_rows(repo, limit=1, verdict="fixed")
    assert [r["pr"] for r in rows] == [3]
    assert len(store.list_ledger_rows(repo, limit=None, verdict="fixed")) == 2
    assert len(store.list_ledger_rows(repo, limit=None)) == 4


def test_learning_timestamps_normalized_to_utc(pg):
    """Caller-supplied stamps in other offsets normalize to UTC ISO, so the
    text ORDER BY stays chronological across mixed inputs."""
    from adapters import pg_install_store as store

    # +05:00 offset: 2026-01-01T10:00+05:00 == 2026-01-01T05:00Z, which is
    # EARLIER than 2026-01-01T06:00Z despite sorting later as raw text.
    store.put_learning(repo="o/tz", text="rule A",
                       created_at="2026-01-01T10:00:00+05:00")
    store.put_learning(repo="o/tz", text="rule B",
                       created_at="2026-01-01T06:00:00+00:00")
    rows = store.list_learnings("o/tz", include_inactive=True)
    assert [r["text"] for r in rows] == ["rule A", "rule B"]  # true time order
    assert rows[0]["created_at"].endswith("+00:00")  # normalized to UTC


def test_get_learning_by_source_comment(pg):
    from adapters import pg_install_store as store

    store.put_learning(repo="o/r2", text="taught rule", source_comment_id=777)
    hit = store.get_learning_by_source_comment("o/r2", 777)
    assert hit is not None and hit["text"] == "taught rule"
    assert store.get_learning_by_source_comment("o/r2", 999) is None
    assert store.get_learning_by_source_comment("o/r2", 0) is None


# ---------------------------------------------------------------------------
# OpenRouter free-tier rate limiter (grug#870, epic #869)
# ---------------------------------------------------------------------------

_RL_FIXED_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_reserve_slot_admits_up_to_minute_limit_then_rejects(pg):
    from adapters import pg_rate_limit_store as store

    name = f"rl-{uuid.uuid4()}"
    admitted = [
        store.try_reserve_slot(
            name=name, minute_limit=3, day_limit=1000, now=_RL_FIXED_NOW,
        )
        for _ in range(5)
    ]
    assert [r.admitted for r in admitted] == [True, True, True, False, False]
    assert [r.minute_count for r in admitted] == [1, 2, 3, 3, 3]


def test_reserve_slot_day_limit_independent_of_minute_limit(pg):
    """A day cap tighter than the minute cap rejects even though the
    minute window still has room - the two windows are separate gates,
    not one derived from the other."""
    from adapters import pg_rate_limit_store as store

    name = f"rl-{uuid.uuid4()}"
    first = store.try_reserve_slot(
        name=name, minute_limit=20, day_limit=1, now=_RL_FIXED_NOW,
    )
    second = store.try_reserve_slot(
        name=name, minute_limit=20, day_limit=1, now=_RL_FIXED_NOW,
    )
    assert first.admitted is True
    assert second.admitted is False
    # The minute window still had room (2 < 20) - only the day cap rejected.
    assert second.minute_count == 2
    assert second.day_count == 1


def test_reserve_slot_new_minute_window_resets_independently(pg):
    """A later minute bucket starts its OWN counter - the per-minute
    ceiling governs one 60s window, not a running total."""
    from adapters import pg_rate_limit_store as store

    name = f"rl-{uuid.uuid4()}"
    for _ in range(3):
        result = store.try_reserve_slot(
            name=name, minute_limit=3, day_limit=1000, now=_RL_FIXED_NOW,
        )
        assert result.admitted is True
    rejected = store.try_reserve_slot(
        name=name, minute_limit=3, day_limit=1000, now=_RL_FIXED_NOW,
    )
    assert rejected.admitted is False

    later = _RL_FIXED_NOW.replace(minute=_RL_FIXED_NOW.minute + 1)
    next_window = store.try_reserve_slot(
        name=name, minute_limit=3, day_limit=1000, now=later,
    )
    assert next_window.admitted is True
    assert next_window.minute_count == 1
    # The day counter is UNAFFECTED by the minute rollover - same day.
    assert next_window.day_count == 4


def test_reserve_slot_concurrent_threads_admit_exactly_the_limit(pg):
    """The reason this suite needs REAL Postgres: N racing claimants,
    exactly `limit` winners - same proof shape as
    test_claim_delivery_concurrent_exactly_one_winner, generalized from a
    win-once flag to a bounded counter."""
    from adapters import pg_rate_limit_store as store

    name = f"rl-{uuid.uuid4()}"
    limit = 5
    n = 40
    results: list[bool] = []
    barrier = threading.Barrier(n)

    def attempt():
        barrier.wait()
        result = store.try_reserve_slot(
            name=name, minute_limit=limit, day_limit=1000, now=_RL_FIXED_NOW,
        )
        results.append(result.admitted)

    threads = [threading.Thread(target=attempt) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == limit
    assert results.count(False) == n - limit


def test_reserve_slot_concurrent_day_limit_binds_even_with_minute_headroom(pg):
    """The minute and day checks are two SEPARATE atomic statements, not
    one joint transaction (see try_reserve_slot's docstring for why that
    is still safe): each `_try_increment` call independently enforces its
    OWN limit, so the total ever admitted for a window can never exceed
    that window's limit no matter how the two checks interleave. Proves
    that invariant under real concurrency for the case where the DAY cap
    (not the minute cap) is what actually binds - the minute window has
    ample room, so an interleaving bug that let a day-rejected call slip
    through as an incorrectly-admitted "minute succeeded" would show up
    here as more than `day_limit` admits."""
    from adapters import pg_rate_limit_store as store

    name = f"rl-daybind-{uuid.uuid4()}"
    day_limit = 5
    n = 40
    results: list[bool] = []
    barrier = threading.Barrier(n)

    def attempt():
        barrier.wait()
        result = store.try_reserve_slot(
            name=name, minute_limit=1000, day_limit=day_limit, now=_RL_FIXED_NOW,
        )
        results.append(result.admitted)

    threads = [threading.Thread(target=attempt) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == day_limit
    assert results.count(False) == n - day_limit


def test_reserve_day_slot_concurrent_threads_admit_exactly_the_floor(pg):
    """The OpenCode Go floor reserves before the call: N racing admits
    against a floor of K admit exactly K, and a released slot admits one
    more and no more."""
    from adapters import pg_rate_limit_store as store

    name = f"rl-floor-{uuid.uuid4()}"
    floor = 5
    n = 40
    results: list[bool] = []
    barrier = threading.Barrier(n)

    def attempt():
        barrier.wait()
        results.append(store.try_reserve_day_slot(name=name, day_limit=floor, now=_RL_FIXED_NOW))

    threads = [threading.Thread(target=attempt) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == floor
    store.release_day_slot(name=name, now=_RL_FIXED_NOW)
    assert store.try_reserve_day_slot(name=name, day_limit=floor, now=_RL_FIXED_NOW)
    assert not store.try_reserve_day_slot(name=name, day_limit=floor, now=_RL_FIXED_NOW)


def test_release_day_slot_never_goes_below_zero(pg):
    from adapters import pg_rate_limit_store as store

    name = f"rl-floor-zero-{uuid.uuid4()}"
    store.release_day_slot(name=name, now=_RL_FIXED_NOW)
    assert store.try_reserve_day_slot(name=name, day_limit=1, now=_RL_FIXED_NOW)
    store.release_day_slot(name=name, now=_RL_FIXED_NOW)
    store.release_day_slot(name=name, now=_RL_FIXED_NOW)
    assert store.try_reserve_day_slot(name=name, day_limit=1, now=_RL_FIXED_NOW)
    assert not store.try_reserve_day_slot(name=name, day_limit=1, now=_RL_FIXED_NOW)


def _mp_free_tier_worker(
    db_url: str, name: str, limit: int, barrier, result_queue, worker_index: int,
) -> None:
    """Module-level (spawn-picklable) multiprocessing worker.

    Grug's real replicas (grug-webhook x2, grug-consumer x2) are SEPARATE
    OS processes with NO shared Python memory - each imports
    `adapters.pg_rate_limit_store` fresh and builds its OWN
    `psycopg_pool.ConnectionPool`. `multiprocessing.get_context("spawn")`
    reproduces exactly that: every worker below starts a brand new
    interpreter (spawn never forks/shares the parent's already-imported
    modules or pool) and constructs its own pool. If the limiter were (or
    regressed to) an in-process token bucket - state living in a Python
    module global - each of these N independent processes would keep its
    OWN bucket and admit up to `limit` on its OWN: N x limit total wins
    instead of `limit`. That is the exact "4 replicas x 20/min against a
    20/min account cap" bug grug#870 exists to prevent, and a thread-only
    test (sharing one process's memory) cannot expose it.

    The warm-up query before `barrier.wait()` matches a live pod, whose
    pool has already been serving traffic for its whole lifetime before it
    ever reaches contention - it is not a workaround for anything: this
    test caught a real over-admission bug in the admission SQL (see
    pg_rate_limit_store.py's module docstring) with the warm-up in place,
    so the warm-up does not mask correctness issues.
    """
    sys.path.insert(0, _SHARED_DIR)
    os.environ["GRUG_DATABASE_URL"] = db_url
    from adapters import pg_base
    from adapters import pg_rate_limit_store as store

    pool = pg_base.get_pool()
    pool.wait(timeout=30.0)
    with pool.connection() as conn:
        conn.execute("SELECT 1")

    barrier.wait()
    result = store.try_reserve_slot(
        name=name, minute_limit=limit, day_limit=1_000_000, now=_RL_FIXED_NOW,
    )
    pg_base.close_pool()
    result_queue.put((worker_index, result.admitted))


def test_reserve_slot_concurrent_processes_admit_exactly_the_limit(pg):
    """MULTI-PROCESS proof (grug#870): N SEPARATE OS processes (not
    threads - see `_mp_free_tier_worker`'s docstring for why that
    distinction is load-bearing) race the same account-wide limiter.
    Exactly `limit` are admitted regardless of how many independent
    processes contend for it - the coordination lives in Postgres, not
    in any one process's memory, so it holds across grug's real
    grug-webhook/grug-consumer replica topology."""
    from adapters import pg_base

    name = f"rl-mp-{uuid.uuid4()}"
    limit = 5
    # 16, well above grug's real 4 (grug-webhook x2 + grug-consumer x2):
    # an earlier, weaker version of this test used n=6 because that was
    # the largest value that happened not to expose a real over-admission
    # bug in CI (the `ON CONFLICT DO UPDATE ... WHERE` admission query -
    # see pg_rate_limit_store.py's module docstring for the fix and the
    # reasoning). Tuning the test until a bug stopped reproducing was
    # backwards; the fix must hold at MORE contention than production
    # ever sees, not the least that stays green.
    n = 16
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(n)
    result_queue: multiprocessing.Queue = ctx.Queue()
    procs = [
        ctx.Process(
            target=_mp_free_tier_worker,
            args=(_TEST_DB, name, limit, barrier, result_queue, i),
        )
        for i in range(n)
    ]
    for p in procs:
        p.start()
    results = [result_queue.get(timeout=30) for _ in range(n)]
    for p in procs:
        p.join(timeout=30)
    for p in procs:
        assert p.exitcode == 0, f"worker process {p.pid} exited {p.exitcode}"

    admitted = [ok for _, ok in results]
    assert admitted.count(True) == limit, (
        f"expected exactly {limit} of {n} SEPARATE PROCESSES to be admitted, "
        f"got {admitted.count(True)} - {results!r}"
    )
    assert admitted.count(False) == n - limit

    # Ground truth: the persisted row agrees with what the processes saw -
    # not just "each worker got a plausible-looking answer" but "the
    # counter Postgres actually holds is exactly `limit`".
    with pg_base.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT data->>'count' FROM grug_kv WHERE pk = %s AND sk LIKE 'MIN#%%'",
            (f"RATELIMIT#{name}",),
        ).fetchone()
    assert row is not None and int(row[0]) == limit


def test_reserve_slot_skips_day_bucket_when_day_limit_none_or_non_binding(pg):
    """#1915: day_limit=None or day_limit >= minute_limit * 1440 skips the
    day bucket completely, returning day_count=0 and writing no DAY# row."""
    from adapters import pg_base
    from adapters import pg_rate_limit_store as store

    for day_limit in (None, 2 * 1440, 2 * 1440 + 5):
        name = f"rl-noday-{uuid.uuid4()}"
        r1 = store.try_reserve_slot(
            name=name, minute_limit=2, day_limit=day_limit, now=_RL_FIXED_NOW,
        )
        r2 = store.try_reserve_slot(
            name=name, minute_limit=2, day_limit=day_limit, now=_RL_FIXED_NOW,
        )
        r3 = store.try_reserve_slot(
            name=name, minute_limit=2, day_limit=day_limit, now=_RL_FIXED_NOW,
        )
        assert (r1.admitted, r1.minute_count, r1.day_count) == (True, 1, 0)
        assert (r2.admitted, r2.minute_count, r2.day_count) == (True, 2, 0)
        assert (r3.admitted, r3.minute_count, r3.day_count) == (False, 2, 0)

        with pg_base.get_pool().connection() as conn:
            sks = [
                row[0]
                for row in conn.execute(
                    "SELECT sk FROM grug_kv WHERE pk = %s",
                    (f"RATELIMIT#{name}",),
                ).fetchall()
            ]
        assert len(sks) == 1 and sks[0].startswith("MIN#")


def test_reserve_slot_non_positive_limit_rejects_without_writing(pg):
    """#1915: disabled limits (<= 0) must reject before running the upsert
    so no counter row is ever inserted into grug_kv."""
    from adapters import pg_base
    from adapters import pg_rate_limit_store as store

    for minute_limit, day_limit in ((0, None), (-3, 100), (5, 0), (5, -1)):
        name = f"rl-zero-{uuid.uuid4()}"
        res = store.try_reserve_slot(
            name=name, minute_limit=minute_limit, day_limit=day_limit, now=_RL_FIXED_NOW,
        )
        assert (res.admitted, res.minute_count, res.day_count) == (False, 0, 0)
        with pg_base.get_pool().connection() as conn:
            rows = conn.execute(
                "SELECT sk FROM grug_kv WHERE pk = %s",
                (f"RATELIMIT#{name}",),
            ).fetchall()
        assert rows == []

    for day_limit in (0, -2):
        name = f"rl-dayzero-{uuid.uuid4()}"
        assert store.try_reserve_day_slot(
            name=name, day_limit=day_limit, now=_RL_FIXED_NOW,
        ) is False
        with pg_base.get_pool().connection() as conn:
            rows = conn.execute(
                "SELECT sk FROM grug_kv WHERE pk = %s",
                (f"RATELIMIT#{name}",),
            ).fetchall()
        assert rows == []


def test_rate_limit_uses_pool_and_one_statement_per_bucket(pg, monkeypatch):
    """#1915: all rate-limit operations reuse pg_base.get_pool() with zero
    direct psycopg.connect calls and execute at most 1 SQL statement per
    checked bucket on both admitted and rejected calls."""
    from contextlib import contextmanager

    import psycopg
    from adapters import pg_base
    from adapters import pg_rate_limit_store as store

    # Warm the pool and run the hourly purge check once so subsequent calls
    # measure only rate-limit statements.
    real_pool = pg_base.get_pool()
    pg_base.maybe_purge_expired()

    def _forbid_connect(*_args, **_kwargs):
        raise AssertionError("rate-limit store must reuse pg_base.get_pool(), not psycopg.connect")

    monkeypatch.setattr(psycopg, "connect", _forbid_connect)

    executed: list[str] = []

    class _CountingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, query, params=None):
            executed.append(str(query))
            return self._inner.execute(query, params)

        def commit(self):
            return self._inner.commit()

        def __getattr__(self, attr):
            return getattr(self._inner, attr)

    class _CountingPool:
        @contextmanager
        def connection(self):
            with real_pool.connection() as inner:
                yield _CountingConn(inner)

    monkeypatch.setattr(store, "get_pool", lambda: _CountingPool())

    # 1. Minute-only (day_limit=None): 1 SQL statement admitted, 1 rejected.
    min_only = f"rl-sql-min-{uuid.uuid4()}"
    executed.clear()
    r = store.try_reserve_slot(
        name=min_only, minute_limit=1, day_limit=None, now=_RL_FIXED_NOW,
    )
    assert (r.admitted, r.minute_count, r.day_count) == (True, 1, 0)
    assert len(executed) == 1

    executed.clear()
    r = store.try_reserve_slot(
        name=min_only, minute_limit=1, day_limit=None, now=_RL_FIXED_NOW,
    )
    assert (r.admitted, r.minute_count, r.day_count) == (False, 1, 0)
    assert len(executed) == 1

    # 2. Dual-window: 2 statements when both buckets run, 1 on minute rejection.
    dual = f"rl-sql-dual-{uuid.uuid4()}"
    executed.clear()
    r = store.try_reserve_slot(
        name=dual, minute_limit=2, day_limit=1, now=_RL_FIXED_NOW,
    )
    assert (r.admitted, r.minute_count, r.day_count) == (True, 1, 1)
    assert len(executed) == 2

    executed.clear()
    r = store.try_reserve_slot(
        name=dual, minute_limit=2, day_limit=1, now=_RL_FIXED_NOW,
    )
    assert (r.admitted, r.minute_count, r.day_count) == (False, 2, 1)
    assert len(executed) == 2

    executed.clear()
    r = store.try_reserve_slot(
        name=dual, minute_limit=2, day_limit=1, now=_RL_FIXED_NOW,
    )
    assert (r.admitted, r.minute_count, r.day_count) == (False, 2, 0)
    assert len(executed) == 1

    # 3. Day-only reserve & release: 1 SQL statement each.
    day_only = f"rl-sql-day-{uuid.uuid4()}"
    executed.clear()
    assert store.try_reserve_day_slot(
        name=day_only, day_limit=1, now=_RL_FIXED_NOW,
    ) is True
    assert len(executed) == 1

    executed.clear()
    assert store.try_reserve_day_slot(
        name=day_only, day_limit=1, now=_RL_FIXED_NOW,
    ) is False
    assert len(executed) == 1

    executed.clear()
    store.release_day_slot(name=day_only, now=_RL_FIXED_NOW)
    assert len(executed) == 1


# --- grug#1188: Elder auto-pause push log + pause row ------------------------


def test_record_elder_push_counts_pushes_inside_the_window(pg):
    """Each push appends; the returned count covers only the window, so
    pushes older than it fall out on the next write."""
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3, window_seconds=600)
    now = int(time.time())
    assert store.record_elder_push(**pr, pushed_at=now - 900) == 1
    # the first push is 15 min old: outside a 10 min window
    assert store.record_elder_push(**pr, pushed_at=now - 60) == 1
    assert store.record_elder_push(**pr, pushed_at=now) == 2
    # a different PR keeps its own log
    assert store.record_elder_push(
        install_id=7, repo="o/r", pr_number=4, window_seconds=600, pushed_at=now,
    ) == 1


def test_record_elder_push_is_atomic_under_concurrent_pushes(pg):
    """Rapid pushes arrive as concurrent webhook deliveries; a read-modify-
    write would lose some and the pause would never engage."""
    from adapters import pg_install_store as store

    n = 8
    barrier = threading.Barrier(n)
    now = int(time.time())

    def push():
        barrier.wait()
        store.record_elder_push(
            install_id=7, repo="o/r", pr_number=3, window_seconds=600,
            pushed_at=now,
        )

    threads = [threading.Thread(target=push) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert store.record_elder_push(
        install_id=7, repo="o/r", pr_number=3, window_seconds=600, pushed_at=now,
    ) == n + 1


def test_pause_elder_wins_once_and_resume_clears_pause_and_push_log(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.is_elder_paused(**pr) is False
    assert store.resume_elder(**pr) is False  # nothing to lift
    assert store.pause_elder(**pr, head_sha="sha-a") is True
    assert store.pause_elder(**pr, head_sha="sha-b") is False  # already paused
    assert store.is_elder_paused(**pr) is True
    # another PR is unaffected
    assert store.is_elder_paused(install_id=7, repo="o/r", pr_number=4) is False

    now = int(time.time())
    for _ in range(3):
        store.record_elder_push(**pr, window_seconds=600, pushed_at=now)
    assert store.resume_elder(**pr) is True
    assert store.is_elder_paused(**pr) is False
    # the push log went with the pause: the next push starts a fresh count,
    # it does not re-pause on pushes made before the resume
    assert store.record_elder_push(**pr, window_seconds=600, pushed_at=now) == 1


def test_expired_pause_reads_as_not_paused(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.pause_elder(**pr, head_sha="sha-a") is True
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE sk = %s",
            ("ELDER#PAUSED#o/r#3",),
        )
    assert store.is_elder_paused(**pr) is False
    assert store.pause_elder(**pr, head_sha="sha-b") is True


# ---------------------------------------------------------------------------
# Accepted guard removals: one row per PR head (grug#1405)
# ---------------------------------------------------------------------------


def test_removal_acceptances_are_bound_to_the_head(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.get_removal_acceptances(**pr, head_sha="sha-a") == {}
    store.record_removal_acceptance(
        **pr, head_sha="sha-a", path=".github/workflows/x.yml",
        accepted_by="maintainer", comment_id=11,
    )
    store.record_removal_acceptance(
        **pr, head_sha="sha-a", path="CODEOWNERS",
        accepted_by="other", comment_id=12,
    )
    got = store.get_removal_acceptances(**pr, head_sha="sha-a")
    assert set(got) == {".github/workflows/x.yml", "CODEOWNERS"}
    assert got[".github/workflows/x.yml"]["accepted_by"] == "maintainer"
    assert got["CODEOWNERS"]["comment_id"] == 12
    # a new head, another PR and another install see nothing
    assert store.get_removal_acceptances(**pr, head_sha="sha-b") == {}
    assert store.get_removal_acceptances(
        install_id=7, repo="o/r", pr_number=4, head_sha="sha-a") == {}
    assert store.get_removal_acceptances(
        install_id=8, repo="o/r", pr_number=3, head_sha="sha-a") == {}


def test_an_expired_removal_acceptance_is_replaced_not_merged(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3, head_sha="sha-a")
    store.record_removal_acceptance(
        **pr, path="old.yml", accepted_by="maintainer", comment_id=1,
    )
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE sk = %s",
            ("REMOVAL#ACCEPT#o/r#3#sha-a",),
        )
    assert store.get_removal_acceptances(**pr) == {}
    store.record_removal_acceptance(
        **pr, path="new.yml", accepted_by="maintainer", comment_id=2,
    )
    assert set(store.get_removal_acceptances(**pr)) == {"new.yml"}


# ---------------------------------------------------------------------------
# Last command-triggered Elder run per PR (grug#1430)
# ---------------------------------------------------------------------------


def test_elder_command_run_keeps_the_latest_start_per_pr(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.get_elder_command_run(**pr) is None
    store.record_elder_command_run(**pr, head_sha="sha-a", started_at=100.5)
    store.record_elder_command_run(**pr, head_sha="sha-b", started_at=200.0)
    assert store.get_elder_command_run(**pr) == {
        "head_sha": "sha-b", "started_at": 200.0, "forced": False}
    store.record_elder_command_run(**pr, head_sha="sha-b", started_at=300.0, forced=True)
    assert store.get_elder_command_run(**pr) == {
        "head_sha": "sha-b", "started_at": 300.0, "forced": True}
    # another PR and another install see nothing
    assert store.get_elder_command_run(install_id=7, repo="o/r", pr_number=4) is None
    assert store.get_elder_command_run(install_id=8, repo="o/r", pr_number=3) is None
    # a headless run is not recorded
    store.record_elder_command_run(
        install_id=7, repo="o/r", pr_number=5, head_sha="", started_at=1.0)
    assert store.get_elder_command_run(install_id=7, repo="o/r", pr_number=5) is None


# ---------------------------------------------------------------------------
# Hunt Board review session: compare-and-swap row per PR (grug#1207)
# ---------------------------------------------------------------------------


def _session_store(store, pr_number=3):
    pr = dict(install_id=7, repo="o/r", pr_number=pr_number)

    def load():
        return store.get_review_session(**pr)

    def save(data, expected):
        return store.put_review_session(**pr, data=data, expected_version=expected)

    return load, save


def test_review_session_put_is_compare_and_swap(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.get_review_session(**pr) is None
    assert store.put_review_session(**pr, data={"version": 1, "x": "a"}, expected_version=0)
    # a second creator loses
    assert not store.put_review_session(**pr, data={"version": 1, "x": "b"}, expected_version=0)
    # a stale updater loses, the current one wins
    assert not store.put_review_session(**pr, data={"version": 3, "x": "c"}, expected_version=2)
    assert store.put_review_session(**pr, data={"version": 2, "x": "d"}, expected_version=1)
    assert store.get_review_session(**pr) == {"version": 2, "x": "d"}
    # another PR is a separate row
    assert store.get_review_session(install_id=7, repo="o/r", pr_number=4) is None


def test_expired_review_session_reads_absent_and_can_be_recreated(pg):
    from adapters import pg_install_store as store

    pr = dict(install_id=7, repo="o/r", pr_number=3)
    assert store.put_review_session(**pr, data={"version": 5}, expected_version=0)
    with store.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 "
            "WHERE sk = %s",
            ("HUNT#o/r#3",),
        )
    assert store.get_review_session(**pr) is None
    assert not store.put_review_session(**pr, data={"version": 6}, expected_version=5)
    assert store.put_review_session(**pr, data={"version": 1}, expected_version=0)


def test_review_session_concurrent_personas_all_land(pg):
    """Personas finishing at the same moment each run update_session against
    the real row; the CAS loop must land every run and every finding."""
    from adapters import pg_install_store as store
    import review_session as rs

    load, save = _session_store(store)
    personas = ["elder", "guard", "teller", "smasher", "chief", "warder"]
    barrier = threading.Barrier(len(personas))
    errors: list[BaseException] = []

    def finish(persona):
        run = rs.ReviewRun(
            run_id=f"{persona}-1", persona=persona, head_sha="aaa111",
            trigger="opened", started_at="2026-10-19T10:00:00Z",
            backend="b", model="m",
        )
        found = rs.ObservedFinding(
            persona=persona, path="a.py", line=1, rule=f"{persona}-rule",
            category="c", severity="low", confidence=None, message="m",
            evidence=f"{persona} code",
        )

        def mutate(s):
            s = rs.start_run(s, run)
            return rs.complete_run(s, run.run_id, findings=[found], anchors={},
                                   at="2026-10-19T10:05:00Z", check_run_id=1)

        barrier.wait()
        try:
            rs.update_session(load, save, "o/r", 3, mutate,
                              at="2026-10-19T10:00:00Z", max_attempts=50)
        except BaseException as exc:  # surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=finish, args=(p,)) for p in personas]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    final = rs.from_dict(load())
    assert final.version == len(personas)
    assert sorted(r.persona for r in final.runs) == sorted(personas)
    assert sorted(f.rule for f in final.findings) == sorted(f"{p}-rule" for p in personas)
    assert final.status == "complete"

    # a retried delivery of one completion is a no-op: no version bump
    again = rs.update_session(
        load, save, "o/r", 3,
        lambda s: rs.complete_run(s, "elder-1", findings=[], anchors={}, at="x"),
        at="x",
    )
    assert again.version == len(personas)


# --- grug#1286: Elder's benches and breakers, shared across pods ------------


def _shared_benches(monkeypatch):
    if _SHARED_DIR not in sys.path:
        sys.path.insert(0, _SHARED_DIR)
    import shared_benches

    monkeypatch.setenv("GRUG_SHARED_BENCHES", "true")
    monkeypatch.setattr(shared_benches, "_ensure_thread", lambda: None)
    monkeypatch.setattr(shared_benches, "_snapshot", {})
    shared_benches._queue.clear()
    return shared_benches


def test_a_shared_bench_reaches_a_fresh_process_and_keeps_the_later_end(pg, monkeypatch):
    sb = _shared_benches(monkeypatch)
    now = time.time()
    sb.publish("bench", "poolside", "laguna-s-2.1", now + 3600)
    sb.publish("bench", "poolside", "laguna-s-2.1", now + 600)  # an earlier end never shortens it
    sb.publish("provider", "openrouter", "free", now + 900)
    sb.sync()

    monkeypatch.setattr(sb, "_snapshot", {})  # a restarted pod
    assert sb.refresh() == 2
    assert sb.blocked_until("bench", "poolside", "laguna-s-2.1") == pytest.approx(now + 3600)
    assert sb.blocked_until("provider", "openrouter", "free") == pytest.approx(now + 900)


def test_a_cleared_or_expired_shared_bench_is_gone(pg, monkeypatch):
    sb = _shared_benches(monkeypatch)
    now = time.time()
    sb.publish("slow", "openrouter", "m:free", now + 600)
    sb.publish("go", "opencode-go", "", now + 600)
    sb.sync()
    sb.clear("slow", "openrouter", "m:free")
    sb.sync()
    with pg.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = EXTRACT(EPOCH FROM now())::bigint - 10 WHERE pk = %s",
            (sb.PK,),
        )

    monkeypatch.setattr(sb, "_snapshot", {})
    assert sb.refresh() == 0
    assert sb.blocked_until("go", "opencode-go") == 0.0


# ---------------------------------------------------------------------------
# deep publish retry queue (#738)
# ---------------------------------------------------------------------------


def test_publish_retry_enqueue_is_win_once(pg):
    from adapters import pg_publish_retry_store as store

    assert store.enqueue_publish_retry("k1", {"pr": 1}) is True
    assert store.enqueue_publish_retry("k1", {"pr": 2}) is False
    row = store.claim_publish_retry("k1", owner_token="a", lease_seconds=60)
    assert row is not None
    assert row["publication"] == {"pr": 1}
    assert row["attempts"] == 0


def test_publish_retry_claim_is_exclusive_while_leased(pg):
    from adapters import pg_publish_retry_store as store

    store.enqueue_publish_retry("k1", {})
    assert store.list_due_publish_retries(10) == ["k1"]
    assert store.claim_publish_retry("k1", owner_token="a", lease_seconds=60) is not None
    assert store.claim_publish_retry("k1", owner_token="b", lease_seconds=60) is None
    assert store.list_due_publish_retries(10) == []
    # Only the lease owner may complete the row.
    assert store.complete_publish_retry("k1", owner_token="b") is False
    assert store.complete_publish_retry("k1", owner_token="a") is True
    assert store.claim_publish_retry("k1", owner_token="a", lease_seconds=60) is None


def test_publish_retry_concurrent_claims_have_one_winner(pg):
    from adapters import pg_publish_retry_store as store

    store.enqueue_publish_retry("k1", {})
    wins: list[str] = []
    barrier = threading.Barrier(8)

    def claim(token: str) -> None:
        barrier.wait()
        if store.claim_publish_retry("k1", owner_token=token, lease_seconds=60):
            wins.append(token)

    threads = [threading.Thread(target=claim, args=(f"t{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1


def test_publish_retry_defer_keeps_the_row_queued_until_due(pg):
    from adapters import pg_publish_retry_store as store

    store.enqueue_publish_retry("k1", {"pr": 1})
    store.claim_publish_retry("k1", owner_token="a", lease_seconds=60)
    later = int(time.time()) + 600
    assert store.defer_publish_retry(
        "k1", owner_token="a", attempts=1, next_attempt_at=later,
        last_error="ConnectError", abandon=False,
    ) is True
    assert store.list_due_publish_retries(10) == []
    assert store.claim_publish_retry("k1", owner_token="b", lease_seconds=60) is None

    store.defer_publish_retry(
        "k1", owner_token="b", attempts=9, next_attempt_at=0,
        last_error="x", abandon=False,
    )  # not the owner: ignored
    with pg.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET data = data || '{\"next_attempt_at\": 0}'::jsonb "
            "WHERE pk = 'PUBLISH_RETRY'"
        )
    row = store.claim_publish_retry("k1", owner_token="b", lease_seconds=60)
    assert row is not None
    assert row["attempts"] == 1
    assert row["last_error"] == "ConnectError"
    assert row["publication"] == {"pr": 1}


def test_publish_retry_abandoned_row_is_never_due(pg):
    from adapters import pg_publish_retry_store as store

    store.enqueue_publish_retry("k1", {})
    store.claim_publish_retry("k1", owner_token="a", lease_seconds=60)
    store.defer_publish_retry(
        "k1", owner_token="a", attempts=8, next_attempt_at=0,
        last_error="ConnectError", abandon=True,
    )
    assert store.list_due_publish_retries(10) == []
    assert store.claim_publish_retry("k1", owner_token="b", lease_seconds=60) is None


def test_install_repo_index_roundtrip_merge_ttl_and_delete(pg):
    """Real-Postgres coverage for the short-lived installation repo index:
    replace, live-row merge, TTL expiry takeover, and delete invalidation."""
    from adapters import pg_install_store as store

    assert store.get_install_repo_index(42) is None

    store.put_install_repo_index(
        42, {1: ("org/r1", "main"), 2: ("org/r2", "develop")}, merge=False,
    )
    assert store.get_install_repo_index(42) == {
        1: ("org/r1", "main"),
        2: ("org/r2", "develop"),
    }

    # Merge into a live row preserves existing entries and adds new ones.
    store.put_install_repo_index(42, {3: ("org/r3", "main")}, merge=True)
    assert store.get_install_repo_index(42) == {
        1: ("org/r1", "main"),
        2: ("org/r2", "develop"),
        3: ("org/r3", "main"),
    }

    # Expired row is hidden by TTL_LIVE and replaced (not merged) on next write.
    with pg.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = 1 WHERE pk = %s AND sk = %s",
            (store._inst_pk(42), store._REPO_INDEX_SK),
        )
    assert store.get_install_repo_index(42) is None

    store.put_install_repo_index(42, {4: ("org/r4", "main")}, merge=True)
    assert store.get_install_repo_index(42) == {4: ("org/r4", "main")}

    # Delete invalidates the cached index.
    store.delete_install_repo_index(42)
    assert store.get_install_repo_index(42) is None


def test_install_enforcement_cache_roundtrip_merge_ttl_and_delete(pg):
    """Real-Postgres coverage for the shared ENFORCEMENT_CACHE row:
    write, live-row merge, per-entry TTL expiry, row TTL expiry, single-repo
    atomic JSONB key deletion, and full installation deletion."""
    from adapters import pg_install_store as store

    assert store.get_install_enforcement_cache(42) is None

    store.put_install_enforcement_cache(
        42, {1: "grug_managed", 2: "external"}, merge=False,
    )
    assert store.get_install_enforcement_cache(42) == {
        1: "grug_managed",
        2: "external",
    }

    # Merge into a live row preserves existing entries and adds new ones.
    store.put_install_enforcement_cache(
        42, {3: "none", 4: "permission_denied", 5: "unknown"}, merge=True,
    )
    assert store.get_install_enforcement_cache(42) == {
        1: "grug_managed",
        2: "external",
        3: "none",
        4: "permission_denied",
        5: "unknown",
    }

    # Single-repo invalidation removes only that repo_id via atomic JSONB key delete.
    store.delete_install_enforcement_cache(42, repo_id=3)
    assert store.get_install_enforcement_cache(42) == {
        1: "grug_managed",
        2: "external",
        4: "permission_denied",
        5: "unknown",
    }

    # Per-entry expires_at hides an individually expired entry even while the row is live.
    with pg.get_pool().connection() as conn:
        conn.execute(
            """
            UPDATE grug_kv
            SET data = jsonb_set(data, '{states,1,expires_at}', to_jsonb(1::double precision))
            WHERE pk = %s AND sk = %s
            """,
            (store._inst_pk(42), store._ENFORCEMENT_CACHE_SK),
        )
    assert store.get_install_enforcement_cache(42) == {
        2: "external",
        4: "permission_denied",
        5: "unknown",
    }

    # Expired row is hidden by TTL_LIVE and replaced (not merged) on next write.
    with pg.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = 1 WHERE pk = %s AND sk = %s",
            (store._inst_pk(42), store._ENFORCEMENT_CACHE_SK),
        )
    assert store.get_install_enforcement_cache(42) is None

    store.put_install_enforcement_cache(42, {9: "grug_managed"}, merge=True)
    assert store.get_install_enforcement_cache(42) == {9: "grug_managed"}

    # Full-installation delete removes the row.
    store.delete_install_enforcement_cache(42)
    assert store.get_install_enforcement_cache(42) is None


def test_list_check_verdicts_sql_verdict_filter_matches_review_types_and_limits(pg):
    """SQL verdict filter in list_check_verdicts must match review_types.verdict
    from raw JSONB fields (ADR-0003) and apply LIMIT after filtering."""
    from datetime import timedelta

    from adapters import pg_install_store as store
    from review_types import verdict as derive_verdict

    now = datetime.now(timezone.utc)
    future_ttl = int((now + timedelta(days=30)).timestamp())
    raw_cases = [
        ("sha1", "success", 0, "llm_outage", "pass", 1),       # degraded -> errored
        ("sha2", "failure", 0, None, "pass", 2),               # failure -> block
        ("sha3", "timed_out", 0, None, "pass", 3),             # non-success -> errored
        ("sha4", "neutral", 2, None, "pass", 4),               # findings > 0 -> warn
        ("sha5", "success", -1, None, "pass", 5),              # negative findings -> warn
        ("sha6", "success", 0, None, "block", 6),              # clean -> pass (stale stored)
        ("sha7", "success", None, None, "block", 7),           # missing findings -> pass
    ]
    with pg.get_pool().connection() as conn:
        for sha, conclusion, fc, degraded, stored_v, mins in raw_cases:
            data = {
                "persona": "elder",
                "repo": "org/app",
                "pr_number": mins,
                "head_sha": sha,
                "conclusion": conclusion,
                "summary": f"s-{sha}",
                "blocking": conclusion == "failure",
                "verdict": stored_v,
                "created_at": (now - timedelta(minutes=mins)).isoformat(),
                "ttl": future_ttl,
            }
            if fc is not None:
                data["findings_count"] = fc
            if degraded is not None:
                data["degraded_reason"] = degraded
            conn.execute(
                "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
                ("INST#42", f"ACT#{sha}#elder", pg.encode_attrs(data), future_ttl),
            )
        # Expired row must never surface under any verdict filter.
        conn.execute(
            "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
            (
                "INST#42",
                "ACT#sha_exp#elder",
                pg.encode_attrs({
                    "persona": "elder", "repo": "org/app", "pr_number": 99,
                    "head_sha": "sha_exp", "conclusion": "failure", "summary": "old",
                    "findings_count": 1, "blocking": True, "verdict": "block",
                    "created_at": now.isoformat(), "ttl": 1,
                }),
                1,
            ),
        )

    all_live = store.list_check_verdicts(42, limit=None)
    assert len(all_live) == len(raw_cases)
    for badge in ("errored", "block", "warn", "pass", "unknown"):
        expected = [
            r["head_sha"] for r in all_live
            if derive_verdict(
                conclusion=r["conclusion"],
                findings_count=r["findings_count"],
                degraded_reason=r.get("degraded_reason"),
            ) == badge
        ]
        got = [r["head_sha"] for r in store.list_check_verdicts(42, limit=None, verdict=badge)]
        assert got == expected

    # LIMIT applies AFTER verdict filtering, returning newest match first.
    limited = store.list_check_verdicts(42, limit=1, verdict="errored")
    assert [r["head_sha"] for r in limited] == ["sha1"]
    assert store.list_check_verdicts(42, limit=1, verdict="block")[0]["head_sha"] == "sha2"


def _seed_learning_parity_rows(pg, now: datetime) -> None:
    from datetime import timedelta

    future_ttl = int((now + timedelta(days=180)).timestamp())
    fresh = (now - timedelta(hours=1)).isoformat()
    old = (now - timedelta(days=120)).isoformat()
    rows_to_seed = [
        ("o/a", "a001", {"text": "fresh active rule", "repo": "o/a", "scope_path": "src/*.py", "author": "alice", "status": "active", "created_at": fresh, "reinforced_at": fresh}),
        ("o/a", "a002", {"text": "expired active rule", "repo": "o/a", "scope_path": "", "author": "bob", "status": "active", "created_at": old, "reinforced_at": old}),
        ("o/a", "a003", {"text": "reaffirmed old rule", "repo": "o/a", "scope_path": "", "author": "carol", "status": "active", "created_at": old, "approved_at": fresh}),
        ("o/a", "a004", {"text": "explicit pending", "repo": "o/a", "scope_path": "", "author": "dan", "status": "pending", "created_at": fresh}),
        ("o/a", "a005", {"text": "disabled 100% literal_match", "repo": "o/a", "scope_path": "pkg/*", "author": "eve", "status": "disabled", "created_at": fresh}),
        ("o/a", "a006", {"text": "superseded rule", "repo": "o/a", "scope_path": "", "author": "frank", "status": "superseded", "created_at": fresh}),
        ("o/a", "a007", {"text": "legacy no status or active", "repo": "o/a", "scope_path": "", "author": "grace", "created_at": fresh}),
        ("o/a", "a008", {"text": "delay elapsed active", "repo": "o/a", "scope_path": "", "author": "heidi", "active": False, "approval_delay_seconds": 60, "created_at": (now - timedelta(minutes=5)).isoformat()}),
        ("o/a", "a009", {"text": "delay pending", "repo": "o/a", "scope_path": "", "author": "ivan", "active": False, "approval_delay_seconds": 3600, "created_at": (now - timedelta(minutes=5)).isoformat()}),
        ("o/a", "a010", {"text": "missing dates expired", "repo": "o/a", "scope_path": "", "author": "judy", "created_at": ""}),
        ("o/b", "b001", {"text": "other repo active", "repo": "o/b", "scope_path": "web/*", "author": "alice", "status": "active", "created_at": fresh}),
    ]
    with pg.get_pool().connection() as conn:
        for repo, lid, data in rows_to_seed:
            conn.execute(
                "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
                (f"LEARN#{repo}", f"LEARNING#{lid}", pg.encode_attrs(data), future_ttl),
            )
        conn.execute(
            "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
            ("LEARN#o/a", "LEARNING#exp1", pg.encode_attrs({"text": "ttl expired", "repo": "o/a", "status": "active", "created_at": fresh}), 1),
        )


def _learning_ids(rows, predicate=None) -> list[str]:
    if predicate is None:
        return [r["id"] for r in rows]
    return [r["id"] for r in rows if predicate(dict(r))]


def test_list_learnings_sql_status_and_query_match_cave_drawings(pg):
    """SQL status, query, and LIMIT pushdown in list_learnings/list_all_learnings
    must match cave_drawings.effective_status and cave_drawings.matches_query."""
    import cave_drawings as cd
    from adapters import pg_install_store as store

    now = datetime.now(timezone.utc)
    _seed_learning_parity_rows(pg, now)

    all_a = store.list_learnings("o/a", include_inactive=True)
    all_global = store.list_all_learnings(include_inactive=True)
    assert len(all_a) == 10
    assert len(all_global) == 11

    for st in cd.STATUSES:
        is_status = lambda row, target=st: cd.effective_status(row, now=now) == target
        assert _learning_ids(store.list_learnings("o/a", include_inactive=True, status=st)) == _learning_ids(all_a, is_status)
        assert _learning_ids(store.list_all_learnings(include_inactive=True, status=st)) == _learning_ids(all_global, is_status)

    # Default include_inactive=False returns only effective active rows.
    assert _learning_ids(store.list_learnings("o/a")) == _learning_ids(
        all_a, lambda row: cd.effective_status(row, now=now) == cd.STATUS_ACTIVE
    )

    # Query parity including LIKE metacharacters (% and _), case, and cross-field match.
    for q in ("ALICE", "src/*.py", "100%", "literal_match", "o/b", "  "):
        assert _learning_ids(store.list_all_learnings(include_inactive=True, query=q)) == _learning_ids(
            all_global, lambda row, query=q: cd.matches_query(row, query)
        )

    # SQL LIMIT applies after status and query filtering.
    capped = store.list_all_learnings(limit=2, include_inactive=True, status=cd.STATUS_ACTIVE)
    assert len(capped) == 2


def test_get_learning_by_source_comment_direct_lookup_and_ttl(pg):
    """get_learning_by_source_comment resolves via direct SQL lookup across all
    statuses while honoring TTL_LIVE and repo partitioning."""
    import cave_drawings as cd
    from adapters import pg_install_store as store

    store.put_learning(repo="o/a", text="active rule", source_comment_id=101)
    store.put_learning(repo="o/a", text="disabled rule", source_comment_id=102)
    store.set_learning_status("o/a", cd.learning_id("disabled rule"), cd.STATUS_DISABLED, actor="op")
    store.put_learning(repo="o/b", text="other repo rule", source_comment_id=101)
    store.put_learning(repo="o/a", text="expired rule", source_comment_id=103)
    with pg.get_pool().connection() as conn:
        conn.execute(
            "UPDATE grug_kv SET ttl = 1 WHERE pk = %s AND sk = %s",
            ("LEARN#o/a", f"LEARNING#{cd.learning_id('expired rule')}"),
        )

    assert store.get_learning_by_source_comment("o/a", 101)["text"] == "active rule"
    assert store.get_learning_by_source_comment("o/a", 102)["text"] == "disabled rule"
    assert store.get_learning_by_source_comment("o/b", 101)["text"] == "other repo rule"
    assert store.get_learning_by_source_comment("o/a", 103) is None
    assert store.get_learning_by_source_comment("o/a", 0) is None
    assert store.get_learning_by_source_comment("o/a", 999) is None


def test_grug_kv_targeted_indexes_exist_and_avoid_seq_scans(pg):
    """_SCHEMA creates all five targeted indexes and Postgres uses index scans
    (not Seq Scan) for the six read paths once the table is populated."""
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    future_ttl = int((now + timedelta(days=90)).timestamp())
    expected_indexes = {
        "grug_kv_inst_meta_pk",
        "grug_kv_pk_sk_pattern",
        "grug_kv_act_created_at",
        "grug_kv_learning_source_comment",
        "grug_kv_learning_order",
    }
    with pg.get_pool().connection() as conn:
        idx_rows = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'grug_kv'"
        ).fetchall()
        assert expected_indexes <= {r[0] for r in idx_rows}

        batch = [
            (f"DELIVERY#{i}", "CLAIM", pg.encode_attrs({"k": i}), future_ttl)
            for i in range(600)
        ] + [
            (f"INST#{i}", "META", pg.encode_attrs({"account_login": f"o{i}"}), None)
            for i in range(1, 11)
        ] + [
            (
                "INST#1", f"ACT#sha{i:04d}#elder",
                pg.encode_attrs({"created_at": (now - timedelta(minutes=i)).isoformat()}),
                future_ttl,
            )
            for i in range(200)
        ] + [
            (
                f"LEARN#o/r{i % 5}", f"LEARNING#{i:012x}",
                pg.encode_attrs({
                    "created_at": (now - timedelta(minutes=i)).isoformat(),
                    "reinforced_at": (now - timedelta(minutes=i)).isoformat(),
                    "source_comment_id": 5000 + i,
                }),
                future_ttl,
            )
            for i in range(100)
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)",
                batch,
            )
        conn.execute("ANALYZE grug_kv")

        from psycopg import sql as pg_sql

        ttl = pg_sql.SQL(pg.TTL_LIVE)
        queries = [
            (pg_sql.SQL("SELECT pk, sk, data FROM grug_kv WHERE pk = %s AND sk LIKE 'ACT#%%' AND {ttl} ORDER BY (data->>'created_at') COLLATE \"C\" DESC LIMIT 20").format(ttl=ttl), ("INST#1",)),
            (pg_sql.SQL("SELECT pk, sk, data FROM grug_kv WHERE pk COLLATE \"C\" = %s AND sk LIKE 'LEARNING#%%' AND {ttl} ORDER BY COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE \"C\" ASC, sk COLLATE \"C\" ASC LIMIT 20").format(ttl=ttl), ("LEARN#o/r0",)),
            (pg_sql.SQL("SELECT pk, sk, data FROM grug_kv WHERE pk LIKE 'LEARN#%%' AND sk LIKE 'LEARNING#%%' AND {ttl} ORDER BY pk COLLATE \"C\" ASC, COALESCE(data->>'reinforced_at', data->>'created_at') COLLATE \"C\" ASC, sk COLLATE \"C\" ASC LIMIT 20").format(ttl=ttl), {}),
            (pg_sql.SQL("SELECT pk, sk, data FROM grug_kv WHERE pk = %s AND sk LIKE 'LEARNING#%%' AND data->>'source_comment_id' = %s AND {ttl} LIMIT 1").format(ttl=ttl), ("LEARN#o/r0", "5000")),
            (pg_sql.SQL("SELECT pk FROM grug_kv WHERE sk = 'META' AND pk LIKE 'INST#%' AND {ttl}").format(ttl=ttl), None),
            (pg_sql.SQL("SELECT DISTINCT pk FROM grug_kv WHERE pk LIKE 'LEARN#%' AND sk LIKE 'LEARNING#%' AND {ttl}").format(ttl=ttl), None),
        ]
        for query, params in queries:
            plan = "\n".join(
                r[0] for r in conn.execute(pg_sql.SQL("EXPLAIN (FORMAT TEXT) {q}").format(q=query), params).fetchall()
            )
            assert "Seq Scan" not in plan, f"Unexpected Seq Scan:\n{plan}"


# ---------------------------------------------------------------------------
# finished review cohorts (#2342)
# ---------------------------------------------------------------------------


def test_a_finished_cohort_is_read_back_until_a_day_has_passed(pg) -> None:
    """The ticket's lifetime: 24 hours, 86,400 seconds."""
    from adapters.pg_cohort_store import COHORT_PK, load_cohorts, save_cohort

    before = int(time.time())
    save_cohort("k1", {"findings": [{"message": "old"}]})
    save_cohort("k1", {"findings": [{"message": "it's | & (fine)"}]})
    save_cohort("k2", {"findings": []})
    assert load_cohorts(["k1", "k2", "missing"]) == {
        "k1": {"findings": [{"message": "it's | & (fine)"}]}, "k2": {"findings": []},
    }
    with pg.get_pool().connection() as conn:
        (ttl,) = conn.execute(
            "SELECT ttl FROM grug_kv WHERE pk = %s AND sk = 'k1'", (COHORT_PK,),
        ).fetchone()
        assert before + 86_400 <= ttl <= int(time.time()) + 86_400
        conn.execute("UPDATE grug_kv SET ttl = %s WHERE sk = 'k1'", (before - 1,))
    assert load_cohorts(["k1", "k2"]) == {"k2": {"findings": []}}


def test_a_database_that_is_away_is_reported_as_the_cohort_stores_own_error(pg, monkeypatch) -> None:
    """`cohort_resume` catches only `CohortStoreUnavailable`."""
    import psycopg

    from adapters import pg_cohort_store
    from adapters.pg_cohort_store import CohortStoreUnavailable

    def away():
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(pg_cohort_store, "get_pool", away)
    with pytest.raises(CohortStoreUnavailable):
        pg_cohort_store.load_cohorts(["k1"])
    with pytest.raises(CohortStoreUnavailable):
        pg_cohort_store.save_cohort("k1", {"findings": []})
