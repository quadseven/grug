# Shared pytest fixtures for services/{api,webhook}/tests (ADR-0014).
# Imported (not auto-discovered) by each service's conftest.py shim —
# pytest conftest discovery is directory-bound, so the per-service
# conftest.py files stay as thin sys.path bootstraps that pull the
# fixture logic from this single copy.

from __future__ import annotations

import os

import pytest

# Import-time hermeticity (#389 audit): each service's main.py runs the
# Roles Anywhere boot proof AT IMPORT, i.e. at pytest collection - before
# any fixture executes. Only conftest-import-time code can protect that
# call site from a dev shell exporting AWS_CONFIG_FILE. Lives here (not
# in the per-service shims) so a future service gets it for free; the
# proof tests setenv explicitly and are unaffected.
os.environ.pop("AWS_CONFIG_FILE", None)

# Same reason, credential side (#1340): service modules build boto3 clients
# at import, and with no keys in the env botocore walks into the developer's
# ambient profile - a login/SSO profile then fails collection with
# MissingDependencyException, a static-key one hands real keys to moto-backed
# suites. Pin the fake pair CI sets at job level (check.python.yml). An
# explicit profile makes botocore skip env keys, so the profile vars go too.
for _var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
    os.environ.pop(_var, None)
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
# Not a secret: moto's documented fake value, identical to check.python.yml.
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"  # noqa: S105
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"


@pytest.fixture(autouse=True)
def _cf_auth_bringup_mode(monkeypatch):
    """Default app-level tests to CF-auth bring-up mode (fail-open).

    CfAuthMiddleware now fail-CLOSES by default (audit #4) when the CF
    shared secret is unconfigured, so any test that drives the full app via
    TestClient without configuring the secret would 503 at the boundary even
    though it is not testing the boundary. This conftest autouse fixture
    runs BEFORE module-level autouse fixtures, so the cf_auth suites - which
    delete this flag in their own autouse fixture - still exercise the real
    fail-closed default.
    """
    monkeypatch.setenv("GRUG_CF_AUTH_FAIL_OPEN", "1")


@pytest.fixture(autouse=True)
def _fast_lane_off_by_default(monkeypatch):
    """Review in the full lane in tests by default (ADR-0029).

    Most dispatch tests drive a few-line diff, which production would put
    in the advisory fast lane, and they assert the full lane's blocking
    behavior. The fast-lane suites turn the switch back on themselves
    (innermost setenv wins)."""
    monkeypatch.setenv("GRUG_ELDER_FAST_LANE", "off")


@pytest.fixture(autouse=True)
def _file_reads_offline(monkeypatch):
    """Read changed files over REST in tests by default (grug#2020).

    `fetch_file_contents` asks GraphQL first and falls back to REST. Most
    tests fake only `httpx.get`, so the real GraphQL post would reach the
    network. Failing the transport here sends every read down the REST path
    those tests fake; the GraphQL tests patch `_post_graphql` themselves
    (innermost patch wins). A suite run without httpx (the pg store tests)
    cannot reach GitHub at all, so it has nothing to stub.
    """
    try:
        from personas import review_publish
    except ModuleNotFoundError:
        return

    def _offline(token, query, variables, **_kwargs):
        raise review_publish.GraphQLBlobsError(("OFFLINE_IN_TESTS",))

    monkeypatch.setattr(review_publish, "_post_graphql", _offline)
