"""Every installations route requires an authenticated session (#1636).

The handler tests call route functions with a constructed identity, so
dropping a `Depends(require_authenticated)` from a route would not fail
them. These tests read the wiring itself, the same way
test_learnings_routes.test_every_route_is_admin_only does, and then
drive each route through the real app with no session.
"""

from __future__ import annotations

import pytest

from tests._route_auth import requests_for, routes_of, top_level_deps


@pytest.fixture
def client(monkeypatch):
    # The CF origin boundary has its own suite; open it so the request
    # reaches the route's own auth dependency.
    monkeypatch.setenv("GRUG_CF_AUTH_FAIL_OPEN", "1")
    import main
    from fastapi.testclient import TestClient

    return TestClient(main.app)


def test_every_route_requires_authentication():
    import installations
    from auth.dependencies import (
        require_admin,
        require_allowlisted,
        require_authenticated,
    )

    for route in routes_of(installations.router):
        deps = top_level_deps(route)
        assert (
            require_authenticated in deps
            or require_allowlisted in deps
            or require_admin in deps
        ), route.path


def test_mutating_and_execution_routes_require_allowlisted():
    import installations
    import pre_pr_review
    from auth.dependencies import require_allowlisted, require_authenticated

    allowlisted_routes = {
        ("POST", "/api/v1/installations/{install_id}/rerun"),
        ("POST", "/api/v1/installations/{install_id}/rerun-all"),
        ("PUT", "/api/v1/installations/{install_id}/repos/{repo_id}/config"),
        ("POST", "/api/v1/installations/{install_id}/repos/{repo_id}/enforcement"),
        ("POST", "/api/v1/pre-pr-review"),
    }
    for router in (installations.router, pre_pr_review.router):
        for route in routes_of(router):
            deps = top_level_deps(route)
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                if (method, route.path) in allowlisted_routes:
                    assert require_allowlisted in deps, (method, route.path)
                else:
                    assert require_authenticated in deps, (method, route.path)


def test_every_route_answers_401_without_a_session(client):
    import installations

    for route in routes_of(installations.router):
        for method, path in requests_for(route):
            resp = client.request(method, path, json={})
            assert resp.status_code == 401, (method, path, resp.status_code)


def test_non_allowlisted_user_gets_403_on_execution_and_mutation_routes_but_200_on_reads(
    client, monkeypatch,
):
    """Non-allowlisted users can still load /api/v1/me and read-only dashboard
    views, but all execution and mutation routes return HTTP 403."""
    import auth.dependencies as deps
    import auth.github_oauth as oauth
    import installations
    from adapters.user_store import UserIdentity

    unallowlisted = UserIdentity(
        github_user_id="101",
        login="unallowlisted-user",
        role="user",
        tier="free",
        allowlisted=False,
        created_at="",
        allowlisted_at=None,
        allowlisted_by=None,
    )
    monkeypatch.setattr(deps, "verify_active_session", lambda _cookie: "101")
    monkeypatch.setattr(deps, "get_user", lambda _gh_id: unallowlisted)
    monkeypatch.setattr(oauth, "_verify_active_session", lambda _cookie: "101")
    monkeypatch.setattr(oauth, "get_user", lambda _gh_id: unallowlisted)
    monkeypatch.setattr(
        installations,
        "list_user_installations",
        lambda _uid: [
            {
                "PK": f"INST#{101}",
                "account_login": "unallowlisted-user",
                "account_type": "User",
                "installed_at": "2026-01-01T00:00:00Z",
            }
        ],
    )
    client.cookies.set("grug_session", "valid")

    me_resp = client.get("/api/v1/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["authenticated"] is True
    assert me_resp.json()["allowlisted"] is False

    list_resp = client.get("/api/v1/installations")
    assert list_resp.status_code == 200
    assert len(list_resp.json()["installations"]) == 1

    blocked = [
        (
            "POST",
            "/api/v1/pre-pr-review",
            {"repo": "unallowlisted-user/demo-repo", "base": "main", "head": "feature"},
        ),
        (
            "POST",
            "/api/v1/installations/101/rerun",
            {"repo": "unallowlisted-user/demo-repo", "pr_number": 1, "persona": "guard"},
        ),
        ("POST", "/api/v1/installations/101/rerun-all", None),
        (
            "PUT",
            "/api/v1/installations/101/repos/42/config",
            {"tpm_enabled": False},
        ),
        ("POST", "/api/v1/installations/101/repos/42/enforcement", None),
    ]
    for method, path, payload in blocked:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
