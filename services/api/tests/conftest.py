"""api-side test fixtures (NOT a mirrored file - webhook has its own).

Post-#354 store swap: route/store tests run against the REAL Postgres
test database (CI service container). moto stays for the KMS envelope
only - mock_aws intercepts boto3, psycopg is untouched. Skips loudly
without GRUG_TEST_DATABASE_URL (same posture as test_pg_stores.py).
"""

from __future__ import annotations

import importlib
import os
import sys

import boto3
import pytest


def seed_meta(pk, attrs, *, gsi1pk=None, gsi1sk=None):
    """Seed one raw META row through the adapter's own codec — the same
    write shape record_installation/upsert_oauth_user produce. The single
    place tests are allowed to hand-write the grug_kv row shape; seed
    through this, not inline SQL, so schema drift has one home."""
    from adapters import pg_base

    with pg_base.get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO grug_kv (pk, sk, data, gsi1pk, gsi1sk) "
            "VALUES (%s, 'META', %s, %s, %s) "
            "ON CONFLICT (pk, sk) DO UPDATE SET data = EXCLUDED.data, "
            "gsi1pk = EXCLUDED.gsi1pk, gsi1sk = EXCLUDED.gsi1sk",
            (pk, pg_base.encode_attrs(attrs), gsi1pk, gsi1sk),
        )


@pytest.fixture
def pg_store(monkeypatch):
    test_db = os.environ.get("GRUG_TEST_DATABASE_URL", "")
    if not test_db:
        pytest.skip(
            "GRUG_TEST_DATABASE_URL unset - store-backed tests REQUIRE the "
            "real Postgres test database (CI provides it)"
        )
    # This fixture TRUNCATEs grug_kv. Refuse anything that doesn't look
    # like a test database so a mis-exported URL can't wipe live data.
    if "test" not in test_db.rsplit("/", 1)[-1]:
        pytest.fail(
            "GRUG_TEST_DATABASE_URL database name must contain 'test' "
            f"(got {test_db.rsplit('/', 1)[-1]!r}) - this fixture TRUNCATEs it"
        )
    from moto import mock_aws

    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        kms = boto3.client("kms", region_name="us-east-1")
        cmk = kms.create_key(Description="test-grug-tokens")
        monkeypatch.setenv("GRUG_KMS_CMK_ARN", cmk["KeyMetadata"]["Arn"])
        monkeypatch.setenv("GRUG_DATABASE_URL", test_db)

        import crypto.kms_envelope as kms_mod

        importlib.reload(kms_mod)
        from adapters import pg_base

        # Setup-truncate is the isolation boundary: each pg_store test
        # starts clean but leaves its rows behind for the NEXT setup to
        # clear. Any store-touching test must use this fixture (or one
        # depending on it) or it will see a sibling's leftovers.
        pg_base.reset_pool_for_tests()
        with pg_base.get_pool().connection() as conn:
            conn.execute("TRUNCATE grug_kv")

        import adapters.install_store as inst
        import adapters.user_store as us

        yield {"user_store": us, "install_store": inst}
        pg_base.reset_pool_for_tests()


@pytest.fixture(autouse=True)
def _fake_providers_read_any_test_code(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Most tests use OpenRouter or Poolside as a stand-in for "some backend"
    and state no repository, which this rule refuses. A module that sets
    `REAL_PUBLIC_ONLY_RULE` runs with the rule as shipped."""
    availability = sys.modules.get("model_availability")
    if availability is not None and not getattr(request.module, "REAL_PUBLIC_ONLY_RULE", False):
        monkeypatch.setattr(availability, "_PUBLIC_ONLY_BACKENDS", frozenset())


@pytest.fixture(autouse=True)
def _reset_llm_provider_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """grug#1225: the LLM provider breaker is module state, and a shell's
    GRUG_DISABLED_BACKENDS must not reach a test. Without the reset, one test
    whose fake backend answers 401 would block that provider for every later
    test in the session."""
    monkeypatch.delenv("GRUG_DISABLED_BACKENDS", raising=False)
    monkeypatch.delenv("GRUG_SHARED_BENCHES", raising=False)
    availability = sys.modules.get("model_availability")
    if availability is not None:
        monkeypatch.setattr(availability, "_provider_blocked_until", {}, raising=False)
        monkeypatch.setattr(availability, "_limit_hold_level", {}, raising=False)


@pytest.fixture(autouse=True)
def _reset_install_repo_index_cache() -> None:
    """Clear the process-local installation repo index cache between tests so
    cached entries from one test never leak into another."""
    inst_mod = sys.modules.get("installations")
    if inst_mod is not None and hasattr(inst_mod, "_InMemoryRepoIndexCache"):
        inst_mod._repo_index_cache = inst_mod._InMemoryRepoIndexCache()
    yield
    inst_mod = sys.modules.get("installations")
    if inst_mod is not None and hasattr(inst_mod, "_InMemoryRepoIndexCache"):
        inst_mod._repo_index_cache = inst_mod._InMemoryRepoIndexCache()


@pytest.fixture(autouse=True)
def _mock_api_install_allowlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assume installations are allowlisted by default in offline API route tests.

    Mutating and execution routes call `is_install_allowlisted(install_id)` for
    non-admin callers. Existing unit tests mock `get_installation` /
    `list_user_installations` without seeding Postgres; tests that verify the
    allowlist gate patch `installations.is_install_allowlisted` themselves
    (innermost patch wins).

    `make pg-test` runs `test_pg_stores.py` in a minimal virtualenv without
    `httpx`/`fastapi`, so skip patching when `installations` cannot be imported.
    """
    try:
        import installations
    except ModuleNotFoundError:
        return

    monkeypatch.setattr(installations, "is_install_allowlisted", lambda _install_id: True)
