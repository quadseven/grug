"""Tests for services/_shared/http_pool.py and Phase 1 pooled transport migration.

Verifies thread-safe singleton reuse, explicit connection limits, absence of
default Authorization headers, FastAPI lifespan shutdown hooks, test helpers,
and pooled routing across the six migrated core transport modules.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import github_app_auth
import github_checks_client
import github_rest
import github_reviews_client
import github_rulesets_client
import http_pool
import provider_wire


@pytest.fixture(autouse=True)
def _clean_http_pool():
    http_pool.reset_clients_for_tests()
    yield
    http_pool.reset_clients_for_tests()


def test_github_and_llm_clients_are_thread_safe_singletons():
    """Requirement 1: concurrent callers receive the exact same httpx.Client
    singleton per pool, and the GitHub and LLM pools remain distinct."""
    workers = 8
    barrier = threading.Barrier(workers)

    def _fetch_github(_idx: int) -> httpx.Client:
        barrier.wait()
        return http_pool.get_github_client()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        gh_clients = list(pool.map(_fetch_github, range(workers)))

    assert len({id(c) for c in gh_clients}) == 1

    barrier2 = threading.Barrier(workers)

    def _fetch_llm(_idx: int) -> httpx.Client:
        barrier2.wait()
        return http_pool.get_llm_client()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        llm_clients = list(pool.map(_fetch_llm, range(workers)))

    assert len({id(c) for c in llm_clients}) == 1
    assert gh_clients[0] is not llm_clients[0]


def test_pool_limits_and_no_default_authorization_header():
    """Requirements 2 & 3: explicit httpx.Limits match the spec
    (GitHub 100/20/20s, LLM 50/10/3s) and neither client carries a default
    Authorization header."""
    assert http_pool.GITHUB_POOL_LIMITS == httpx.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=20.0,
    )
    assert http_pool.LLM_POOL_LIMITS == httpx.Limits(
        max_connections=50,
        max_keepalive_connections=10,
        keepalive_expiry=3.0,
    )

    gh = http_pool.get_github_client()
    llm = http_pool.get_llm_client()

    gh_pool = gh._transport._pool  # noqa: SLF001
    assert gh_pool._max_connections == 100  # noqa: SLF001
    assert gh_pool._max_keepalive_connections == 20  # noqa: SLF001
    assert gh_pool._keepalive_expiry == 20.0  # noqa: SLF001

    llm_pool = llm._transport._pool  # noqa: SLF001
    assert llm_pool._max_connections == 50  # noqa: SLF001
    assert llm_pool._max_keepalive_connections == 10  # noqa: SLF001
    assert llm_pool._keepalive_expiry == 3.0  # noqa: SLF001

    assert "authorization" not in {k.lower() for k in gh.headers}
    assert "authorization" not in {k.lower() for k in llm.headers}


@pytest.mark.parametrize(
    ("send", "client"),
    [(http_pool.github_post, http_pool.get_github_client), (http_pool.llm_post, http_pool.get_llm_client)],
    ids=["github", "llm"],
)
def test_a_cookie_never_goes_along_with_the_next_call(send, client):
    """One client serves every installation and provider, so what one answer
    sets must not reach the next caller."""
    seen: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "who=a; Path=/"})

    client()._transport = httpx.MockTransport(answer)
    for _ in range(2):
        send("https://api.example.com/x", json={})
    assert seen == [None, None]
    assert len(client().cookies.jar) == 0


@pytest.mark.parametrize(
    ("limits", "closed_by_the_other_side_after"),
    [(http_pool.GITHUB_POOL_LIMITS, 30.0), (http_pool.LLM_POOL_LIMITS, 5.0)],
    ids=["github", "own-gateway"],
)
def test_an_idle_connection_goes_before_the_other_side_closes_it(limits, closed_by_the_other_side_after):
    """A call sent at the moment of that closing fails, and most callers do not
    ask twice. Both times were measured live on 2026-12-28."""
    assert limits.keepalive_expiry <= closed_by_the_other_side_after - 2


def test_close_all_clients_closes_and_recreates_lazily():
    """Requirement 4: close_all_clients closes both singletons cleanly and is
    idempotent; subsequent calls lazily initialize fresh open clients."""
    gh_first = http_pool.get_github_client()
    llm_first = http_pool.get_llm_client()
    assert not gh_first.is_closed
    assert not llm_first.is_closed

    http_pool.close_all_clients()
    assert gh_first.is_closed
    assert llm_first.is_closed

    # Idempotent second call
    http_pool.close_all_clients()

    gh_second = http_pool.get_github_client()
    llm_second = http_pool.get_llm_client()
    assert gh_second is not gh_first
    assert llm_second is not llm_first
    assert not gh_second.is_closed
    assert not llm_second.is_closed


def test_set_client_for_tests_and_reset():
    """Requirement 6: set_client_for_tests injects custom clients, closes any
    replaced singleton, rejects unknown pool names, and reset_clients_for_tests
    tears them down."""
    initial_gh = http_pool.get_github_client()
    custom_gh = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)))

    http_pool.set_client_for_tests("github", custom_gh)
    assert initial_gh.is_closed
    assert http_pool.get_github_client() is custom_gh

    with pytest.raises(ValueError, match="unknown pool name"):
        http_pool.set_client_for_tests("other", custom_gh)  # type: ignore[arg-type]

    http_pool.reset_clients_for_tests()
    assert custom_gh.is_closed
    assert http_pool.get_github_client() is not custom_gh


def test_webhook_fastapi_shutdown_closes_pooled_clients():
    """Requirement 4: services/webhook/main.py closes pooled clients on
    FastAPI lifespan shutdown."""
    import main as webhook_main

    gh = http_pool.get_github_client()
    llm = http_pool.get_llm_client()
    assert not gh.is_closed
    assert not llm.is_closed

    with TestClient(webhook_main.app) as client:
        resp = client.get("/livez")
        assert resp.status_code == 200

    assert gh.is_closed
    assert llm.is_closed


def test_api_fastapi_shutdown_closes_pooled_clients(monkeypatch):
    """Requirement 4: services/api/main.py closes pooled clients on FastAPI
    lifespan shutdown."""
    api_dir = Path(__file__).resolve().parents[2] / "api"
    monkeypatch.syspath_prepend(str(api_dir))
    monkeypatch.setenv("GRUG_ENV", "dev")
    spec = importlib.util.spec_from_file_location("grug_api_main_test", api_dir / "main.py")
    assert spec is not None and spec.loader is not None
    api_main = importlib.util.module_from_spec(spec)
    sys.modules["grug_api_main_test"] = api_main
    try:
        spec.loader.exec_module(api_main)
        gh = http_pool.get_github_client()
        llm = http_pool.get_llm_client()
        assert not gh.is_closed
        assert not llm.is_closed

        with TestClient(api_main.app) as client:
            resp = client.get("/livez")
            assert resp.status_code == 200

        assert gh.is_closed
        assert llm.is_closed
    finally:
        sys.modules.pop("grug_api_main_test", None)


def test_migrated_github_rest_and_provider_wire_use_pooled_clients():
    """Requirement 5: github_rest (request + paginate_all) routes through the
    shared GitHub client without closing it, and provider_wire.post routes
    through the shared LLM client."""
    gh_seen: list[tuple[str, str]] = []

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        gh_seen.append((request.method, str(request.url)))
        if "installation/repositories" in str(request.url):
            return httpx.Response(200, json={"repositories": [{"id": 1}]})
        return httpx.Response(200, json={"ok": True})

    gh_client = httpx.Client(transport=httpx.MockTransport(_gh_handler))
    http_pool.set_client_for_tests("github", gh_client)

    resp = github_rest.github_request("GET", "https://api.github.com/repos/o/r", "tok-1")
    assert resp.json() == {"ok": True}
    items = github_rest.paginate_all(
        "tok-1",
        "https://api.github.com/installation/repositories",
        item_key="repositories",
    )
    assert items == [{"id": 1}]
    assert not gh_client.is_closed
    assert len(gh_seen) == 2

    llm_seen: list[tuple[str, str]] = []

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        llm_seen.append((request.method, str(request.url)))
        return httpx.Response(200, json={"choices": []})

    llm_client = httpx.Client(transport=httpx.MockTransport(_llm_handler))
    http_pool.set_client_for_tests("llm", llm_client)

    llm_resp = provider_wire.post(
        "https://llm.example.com/v1/chat/completions",
        json={"model": "test"},
        timeout=5.0,
    )
    assert llm_resp.status_code == 200
    assert llm_seen == [("POST", "https://llm.example.com/v1/chat/completions")]
    assert not llm_client.is_closed


def test_migrated_github_checks_client_routes_through_shared_pool():
    """Requirement 5: github_checks_client reuses the shared GitHub pool."""
    seen: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json={"id": 10})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": 10})
        return httpx.Response(200, json={"total_count": 0, "check_runs": []})

    gh_client = httpx.Client(transport=httpx.MockTransport(_handler))
    http_pool.set_client_for_tests("github", gh_client)

    check = github_checks_client.CheckRunResult(
        name="Grug - Chief",
        head_sha="abc123",
        status="completed",
        conclusion="success",
        title="ok",
        summary="done",
    )
    assert github_checks_client.post_check_run("tok", "o", "r", check) == {"id": 10}
    assert github_checks_client.list_check_runs_for_ref("tok", "o", "r", "abc123") == []
    assert not github_checks_client.has_completed_check_run(
        "tok", "o", "r", "abc123", app_id="1", name="Grug - Chief", external_id="ext",
    )
    assert github_checks_client.patch_check_run("tok", "o", "r", 10, check) == {"id": 10}
    assert len(seen) == 4
    assert not gh_client.is_closed


def test_migrated_github_reviews_client_routes_through_shared_pool():
    """Requirement 5: github_reviews_client reuses the shared GitHub pool."""
    seen: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/dismissals"):
            return httpx.Response(200, json={"id": 20, "state": "DISMISSED"})
        return httpx.Response(200, json={"id": 20})

    gh_client = httpx.Client(transport=httpx.MockTransport(_handler))
    http_pool.set_client_for_tests("github", gh_client)

    review = github_reviews_client.ReviewResult(
        commit_id="abc123", event="COMMENT", body="ok", comments=(),
    )
    assert github_reviews_client.post_review("tok", "o", "r", pull_number=1, result=review) == {"id": 20}
    assert github_reviews_client.list_reviews("tok", "o", "r", pull_number=1) == []
    github_reviews_client.update_review_body("tok", "o", "r", pull_number=1, review_id=20, body="new")
    assert github_reviews_client.dismiss_review(
        "tok", "o", "r", pull_number=1, review_id=20, message="done",
    )["state"] == "DISMISSED"
    assert github_reviews_client.get_review_comments("tok", "o", "r", pull_number=1, review_id=20) == []
    assert len(seen) == 5
    assert not gh_client.is_closed


def test_migrated_github_rulesets_client_routes_through_shared_pool():
    """Requirement 5: github_rulesets_client reuses the shared GitHub pool."""
    seen: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        if request.method == "POST":
            return httpx.Response(201, json={"id": 30})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": 30})

    gh_client = httpx.Client(transport=httpx.MockTransport(_handler))
    http_pool.set_client_for_tests("github", gh_client)

    assert github_rulesets_client.list_rulesets("tok", "o", "r") == []
    assert github_rulesets_client.create_ruleset("tok", "o", "r", "Grug - Chief", ["Grug - Chief"]) == {"id": 30}
    assert github_rulesets_client.update_ruleset("tok", "o", "r", 30, []) == {"id": 30}
    github_rulesets_client.delete_ruleset("tok", "o", "r", 30)
    assert len(seen) == 4
    assert not gh_client.is_closed


def test_migrated_github_app_auth_routes_through_shared_pool():
    """Requirement 5: github_app_auth reuses the shared GitHub pool."""
    seen: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/rate_limit":
            return httpx.Response(
                200,
                json={"resources": {"core": {"remaining": 4999, "limit": 5000, "reset": 123}}},
            )
        if request.url.path == "/app/installations":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"token": "scoped-tok"})

    gh_client = httpx.Client(transport=httpx.MockTransport(_handler))
    http_pool.set_client_for_tests("github", gh_client)

    assert github_app_auth.core_rate_limit("tok") == (4999, 5000, 123)
    with patch.object(github_app_auth, "get_app_jwt", return_value="jwt-1"):
        assert github_app_auth.list_app_installations() == []
        assert github_app_auth.get_scoped_install_token(
            42, repositories=["r"], permissions={"contents": "read"},
        ) == "scoped-tok"
    assert len(seen) == 3
    assert not gh_client.is_closed


def test_httpx_monkeypatch_test_seam_remains_compatible():
    """Guardrail: monkeypatching top-level httpx.{get,post,put,patch,delete,request}
    intercepts http_pool dispatch helpers so existing unit tests stay compatible."""
    fake_resp = MagicMock(spec=httpx.Response)
    fake_resp.status_code = 200

    with patch("httpx.get", return_value=fake_resp) as m_get:
        assert http_pool.github_get("https://api.github.com/x") is fake_resp
        m_get.assert_called_once()

    with patch("httpx.post", return_value=fake_resp) as m_post:
        assert http_pool.github_post("https://api.github.com/x") is fake_resp
        assert http_pool.llm_post("https://llm.example.com/v1") is fake_resp
        assert m_post.call_count == 2

    with patch("httpx.put", return_value=fake_resp) as m_put:
        assert http_pool.github_put("https://api.github.com/x") is fake_resp
        m_put.assert_called_once()

    with patch("httpx.patch", return_value=fake_resp) as m_patch:
        assert http_pool.github_patch("https://api.github.com/x") is fake_resp
        m_patch.assert_called_once()

    with patch("httpx.delete", return_value=fake_resp) as m_del:
        assert http_pool.github_delete("https://api.github.com/x") is fake_resp
        m_del.assert_called_once()

    with patch("httpx.request", return_value=fake_resp) as m_req:
        assert http_pool.github_request("GET", "https://api.github.com/x") is fake_resp
        m_req.assert_called_once()
