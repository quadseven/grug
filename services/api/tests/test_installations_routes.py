"""Tests for installations.py route handlers + auth helpers.

Covers:
- _ensure_can_access: admin always passes
- _ensure_can_access: install owner passes
- _ensure_can_access: stranger raises 403
- _ensure_can_access: int-vs-string user_id comparison robust
- list_installations: returns user's installs from the gsi1pk-indexed lookup
- list_installations: empty for user with no installs
- RepoConfigPayload: tpm_enabled defaults None (sparse merge)
- RepoConfigPayload: explicit false validates
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException


@pytest.fixture
def _mod(pg_store):
    """Post-#354 swap: delegates to the shared real-Postgres fixture."""
    import installations as inst_routes

    yield inst_routes


def _user(user_id="100", role="user"):
    from adapters.user_store import UserIdentity
    return UserIdentity(
        github_user_id=user_id, login="alice", role=role, tier="free",
        allowlisted=True, created_at="",
        allowlisted_at=None, allowlisted_by=None,
    )


def test_ensure_can_access_admin_always_passes(_mod):
    install = {"installed_by_user_id": "999"}
    user = _user(user_id="100", role="admin")
    _mod._ensure_can_access(install, user)


def test_ensure_can_access_install_owner_passes(_mod):
    install = {"installed_by_user_id": "100"}
    user = _user(user_id="100", role="user")
    _mod._ensure_can_access(install, user)


def test_ensure_can_access_stranger_raises_403(_mod):
    install = {"installed_by_user_id": "999"}
    user = _user(user_id="100", role="user")
    with pytest.raises(HTTPException) as exc:
        _mod._ensure_can_access(install, user)
    assert exc.value.status_code == 403
    assert "not your installation" in exc.value.detail


def test_ensure_can_access_int_string_robust(_mod):
    """installed_by_user_id may be stored as int OR str depending on
    which writer produced the row (jsonb preserves the caller's type;
    rows migrated from DDB may differ). Treat them as equivalent."""
    install = {"installed_by_user_id": 100}  # int
    user = _user(user_id="100", role="user")  # str
    _mod._ensure_can_access(install, user)


def test_list_installations_returns_user_installs(_mod):
    from adapters.install_store import record_installation
    record_installation(
        install_id=1001, account_login="myorg", account_type="Organization",
        installed_by_user_id=100,
    )
    record_installation(
        install_id=1002, account_login="otherorg", account_type="Organization",
        installed_by_user_id=999,
    )
    user = _user(user_id="100")
    out = _mod.list_installations(user)
    install_ids = sorted(i["install_id"] for i in out["installations"])
    assert install_ids == [1001]


def test_list_installations_empty_for_user_with_none(_mod):
    user = _user(user_id="100")
    out = _mod.list_installations(user)
    assert out == {"installations": []}


def test_repo_config_payload_default_tpm_enabled_is_none(_mod):
    """CONTRACT CHANGE (PR #751, FLINT): `tpm_enabled` used to default
    to True. That made an omitted field indistinguishable from an explicit
    "enable it", so a sparse update touching only another persona flag
    silently un-paused a PAUSED repo and fired `_toggle_enforcement` to
    create a branch ruleset on it.

    It is now optional like every other flag: None means "leave the stored
    value alone" (the store's sparse-merge contract), and the enforcement
    branch reads the MERGED config rather than the request body. See
    test_installations_update_config.py::
    test_sparse_update_does_not_resurrect_a_paused_repo for the behavior
    this default protects."""
    p = _mod.RepoConfigPayload()
    assert p.tpm_enabled is None


def test_repo_config_payload_explicit_false(_mod):
    p = _mod.RepoConfigPayload(tpm_enabled=False)
    assert p.tpm_enabled is False


def test_repo_config_payload_accepts_smasher_enabled(_mod):
    # codex peer-review PR #494: the opt-in flag must be accepted by the payload
    # (extra="forbid" would 422 an undeclared field), else the per-repo enable
    # path is unreachable.
    p = _mod.RepoConfigPayload(smasher_enabled=True)
    assert p.smasher_enabled is True
    # unchanged default when omitted (sparse merge)
    assert _mod.RepoConfigPayload().smasher_enabled is None


def test_list_installations_skips_corrupt_pk_rows(_mod):
    """silent-failure-hunter P2 #6 regression: corrupt GSI1 row PK
    must skip + log, not crash entire endpoint."""
    from tests.conftest import seed_meta

    # Good row + corrupt-PK row both indexed under gsi1pk=100
    seed_meta(
        "INST#1001",
        {"account_login": "good", "account_type": "User",
         "installed_at": "2026-01-01T00:00:00Z", "installed_by_user_id": "100"},
        gsi1pk="100", gsi1sk="INST#1001",
    )
    seed_meta(
        "garbage-no-hash",
        {"account_login": "corrupt", "account_type": "User",
         "installed_by_user_id": "100"},
        gsi1pk="100", gsi1sk="INST#bad",
    )
    user = _user(user_id="100")
    out = _mod.list_installations(user)
    install_ids = sorted(i["install_id"] for i in out["installations"])
    assert install_ids == [1001]  # corrupt row skipped, dashboard not blank


# ── get_enforcement resilient fallback (dashboard 429 storm) ──────────

def test_get_enforcement_fallback_grug_managed_when_stored(_mod, monkeypatch):
    """GitHub rate-limited live detection (httpx error after retries) + a
    stored ruleset id → degrade to grug_managed, never 500 / false 'none'."""
    import httpx
    inst = _mod
    monkeypatch.setattr(inst, "get_installation", lambda i: {"installed_by_user_id": "999"})
    req = httpx.Request("GET", "https://api.github.com/x")
    err = httpx.HTTPStatusError("rate limited", request=req, response=httpx.Response(429, request=req))
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: (_ for _ in ()).throw(err))
    monkeypatch.setattr(inst, "get_repo_config", lambda i, r: {"enforcement_ruleset_id": 555})

    out = inst.get_enforcement(1, 2, user=_user(role="admin"))
    assert out == {"repo_id": 2, "enforcement_state": "grug_managed", "degraded": True}


def test_get_enforcement_fallback_unknown_when_no_stored(_mod, monkeypatch):
    """Rate-limited AND no stored state → 'unknown' (NOT a false 'none')."""
    import httpx
    inst = _mod
    monkeypatch.setattr(inst, "get_installation", lambda i: {"installed_by_user_id": "999"})
    monkeypatch.setattr(inst, "with_install_token_retry",
                        lambda iid, fn, **_: (_ for _ in ()).throw(httpx.ConnectError("dns")))
    monkeypatch.setattr(inst, "get_repo_config", lambda i, r: {})

    out = inst.get_enforcement(1, 2, user=_user(role="admin"))
    assert out == {"repo_id": 2, "enforcement_state": "unknown", "degraded": True}


def test_get_enforcement_404_propagates_not_swallowed(_mod, monkeypatch):
    """A legitimate 404 (repo not found) must NOT be caught by the httpx
    fallback — only rate-limit/transport errors degrade."""
    from fastapi import HTTPException
    inst = _mod
    monkeypatch.setattr(inst, "get_installation", lambda i: {"installed_by_user_id": "999"})

    def _raise_404(iid, fn, **_):
        raise HTTPException(status_code=404, detail="repo not found")

    monkeypatch.setattr(inst, "with_install_token_retry", _raise_404)
    with pytest.raises(HTTPException) as exc:
        inst.get_enforcement(1, 2, user=_user(role="admin"))
    assert exc.value.status_code == 404


# --- fix_enforcement transport-error handling (#331) ------------------------

def _throw(err):
    """Return a with_install_token_retry stub that raises `err`."""
    def _stub(install_id, fn, **_):
        raise err
    return _stub


def test_fix_enforcement_transport_error_returns_503(monkeypatch):
    """#331: a transport-level failure (httpx.RequestError) reaching GitHub
    must return 503 (retryable upstream-unreachable), not an opaque 500."""
    import httpx
    import installations as inst
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    req = httpx.Request("POST", "https://api.github.com/repos/o/r/rulesets")
    err = httpx.ConnectTimeout("dns/connect boom", request=req)
    monkeypatch.setattr(inst, "with_install_token_retry", _throw(err))
    with pytest.raises(HTTPException) as exc:
        inst.fix_enforcement(1, 2, user=_user("100"))
    assert exc.value.status_code == 503


def test_fix_enforcement_github_4xx_still_returns_502(monkeypatch):
    """Regression: a GitHub rejection (HTTPStatusError) keeps its 502 path
    (the contributor's fix must not change existing 4xx behavior)."""
    import httpx
    import installations as inst
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    req = httpx.Request("POST", "https://api.github.com/repos/o/r/rulesets")
    err = httpx.HTTPStatusError("422", request=req, response=httpx.Response(422, request=req, text="dup name"))
    monkeypatch.setattr(inst, "with_install_token_retry", _throw(err))
    with pytest.raises(HTTPException) as exc:
        inst.fix_enforcement(1, 2, user=_user("100"))
    assert exc.value.status_code == 502


# --- installation repo index cache + early-exit pagination -----------------

def _ok_resp(json_body):
    from unittest.mock import MagicMock

    r = MagicMock()
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=json_body)
    return r


def _make_paginated_client(pages):
    """Return a fake httpx.Client context manager serving `pages` in order
    for `GET /installation/repositories` and counting page fetches."""
    from unittest.mock import MagicMock

    calls = {"count": 0}

    def _get(url, *, headers=None, params=None):
        assert url.endswith("/installation/repositories")
        calls["count"] += 1
        page_num = (params or {}).get("page", 1)
        idx = page_num - 1
        if idx < len(pages):
            return _ok_resp({"repositories": pages[idx]})
        return _ok_resp({"repositories": []})

    client = MagicMock()
    client.get.side_effect = _get
    client_cls = MagicMock()
    client_cls.return_value.__enter__.return_value = client
    return client_cls, calls


def test_list_then_get_enforcement_reuses_cached_repo_index(monkeypatch):
    """Acceptance criterion: calling list_install_repos followed by R calls
    to get_enforcement invokes /installation/repositories only during
    list_install_repos (0 extra calls during get_enforcement)."""
    from unittest.mock import patch

    import github_rulesets_client
    import installations as inst

    pages = [
        [
            {"id": i, "full_name": f"myorg/repo-{i}", "private": False, "default_branch": "main"}
            for i in range(1, 101)
        ],
        [
            {"id": i, "full_name": f"myorg/repo-{i}", "private": False, "default_branch": "main"}
            for i in range(101, 121)
        ],
    ]
    client_cls, calls = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *args, **kwargs: github_rulesets_client.EnforcementDetection("grug_managed", 7),
    )

    with patch("github_rest.httpx.Client", client_cls):
        listed = inst.list_install_repos(install_id=42, user=_user("100"))
        assert len(listed["repos"]) == 120
        assert calls["count"] == 2

        for rid in (1, 50, 100, 101, 120):
            res = inst.get_enforcement(install_id=42, repo_id=rid, user=_user("100"))
            assert res == {"repo_id": rid, "enforcement_state": "grug_managed"}

    # Zero additional /installation/repositories calls across all R enforcement checks.
    assert calls["count"] == 2


def test_enforcement_and_config_return_404_for_repo_not_in_installation(monkeypatch):
    """Acceptance criterion: get_enforcement, fix_enforcement, and
    update_repo_config all return 404 for a repo_id absent from the
    installation's /installation/repositories list."""
    from unittest.mock import patch

    import installations as inst

    pages = [[{"id": 1, "full_name": "myorg/repo-1", "default_branch": "main"}]]
    client_cls, _ = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))

    with patch("github_rest.httpx.Client", client_cls):
        inst.list_install_repos(install_id=42, user=_user("100"))

        with pytest.raises(HTTPException) as exc_get:
            inst.get_enforcement(install_id=42, repo_id=999, user=_user("100"))
        assert exc_get.value.status_code == 404

        with pytest.raises(HTTPException) as exc_fix:
            inst.fix_enforcement(install_id=42, repo_id=999, user=_user("100"))
        assert exc_fix.value.status_code == 404

        with pytest.raises(HTTPException) as exc_cfg:
            inst.update_repo_config(
                install_id=42,
                repo_id=999,
                body=inst.RepoConfigPayload(tpm_enabled=False),
                user=_user("100"),
            )
        assert exc_cfg.value.status_code == 404


def test_uncached_lookup_stops_early_and_populates_cache(monkeypatch):
    """Requirement 4: on a cache miss, _resolve_repo scans with early exit,
    stops on the page containing the target repo_id, and caches discovered repos."""
    from unittest.mock import patch

    import github_rulesets_client
    import installations as inst

    pages = [
        [{"id": i, "full_name": f"myorg/r{i}", "default_branch": "main"} for i in range(1, 101)],
        [{"id": i, "full_name": f"myorg/r{i}", "default_branch": "main"} for i in range(101, 201)],
        [{"id": i, "full_name": f"myorg/r{i}", "default_branch": "main"} for i in range(201, 301)],
        [{"id": i, "full_name": f"myorg/r{i}", "default_branch": "main"} for i in range(301, 401)],
    ]
    client_cls, calls = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *args, **kwargs: github_rulesets_client.EnforcementDetection("none", None),
    )

    with patch("github_rest.httpx.Client", client_cls):
        # Target repo 150 lives on page 2 -> stops after page 2 (never fetches pages 3-4).
        out = inst.get_enforcement(install_id=7, repo_id=150, user=_user("100"))
        assert out == {"repo_id": 150, "enforcement_state": "none"}
        assert calls["count"] == 2

        # Another repo from pages 1-2 now resolves from cache with 0 GitHub calls.
        out2 = inst.get_enforcement(install_id=7, repo_id=42, user=_user("100"))
        assert out2 == {"repo_id": 42, "enforcement_state": "none"}
        assert calls["count"] == 2


@pytest.mark.parametrize("status_code", [403, 404])
def test_downstream_403_404_invalidates_cached_repo_index(monkeypatch, status_code):
    """Requirement 5: when GitHub returns 403 or 404 during a downstream
    ruleset call for a cached repo, the resolver invalidates the installation's
    cached index so subsequent lookups re-query GitHub."""
    from unittest.mock import patch

    import httpx
    import enforcement
    import github_rulesets_client
    import installations as inst

    pages = [[{"id": 10, "full_name": "myorg/repo-10", "default_branch": "main"}]]
    client_cls, calls = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "get_repo_config", lambda iid, rid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))

    req = httpx.Request("GET", "https://api.github.com/repos/myorg/repo-10/rulesets")
    err = httpx.HTTPStatusError(
        f"gh {status_code}",
        request=req,
        response=httpx.Response(status_code, request=req, text="denied"),
    )

    with patch("github_rest.httpx.Client", client_cls), \
         patch.object(inst, "delete_install_repo_index") as mock_del:
        inst.list_install_repos(install_id=9, user=_user("100"))
        assert calls["count"] == 1
        assert inst._repo_index_cache.get(9) is not None

        # get_enforcement hits cache -> downstream 403/404 -> invalidates cache.
        monkeypatch.setattr(
            github_rulesets_client,
            "detect_enforcement",
            lambda *args, **kwargs: (_ for _ in ()).throw(err),
        )
        res = inst.get_enforcement(install_id=9, repo_id=10, user=_user("100"))
        assert res["degraded"] is True
        assert inst._repo_index_cache.get(9) is None
        assert mock_del.call_count == 1

        # Re-populate cache, then test fix_enforcement invalidation on 403/404.
        inst.list_install_repos(install_id=9, user=_user("100"))
        assert inst._repo_index_cache.get(9) is not None
        monkeypatch.setattr(
            enforcement,
            "ensure_enforcement",
            lambda *args, **kwargs: (_ for _ in ()).throw(err),
        )
        with pytest.raises(HTTPException) as exc:
            inst.fix_enforcement(install_id=9, repo_id=10, user=_user("100"))
        assert exc.value.status_code == 502
        assert inst._repo_index_cache.get(9) is None
        assert mock_del.call_count == 2


def test_update_repo_config_uses_cache_and_keeps_uncapped_miss_pagination(monkeypatch):
    """Requirements 3 & 6: update_repo_config resolves cached repos without
    calling GitHub, and on cache miss scans past page 10 with early exit."""
    from unittest.mock import patch

    import installations as inst

    # 13 pages (1,250 repos): repo 1150 sits on page 12 (beyond the 10-page cap).
    pages = [
        [
            {"id": p * 100 + i + 1, "full_name": f"myorg/r{p * 100 + i + 1}", "default_branch": "main"}
            for i in range(100 if p < 12 else 50)
        ]
        for p in range(13)
    ]
    client_cls, calls = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(inst, "get_repo_config", lambda iid, rid: {"tpm_enabled": True})
    monkeypatch.setattr(inst, "set_repo_config", lambda **kw: {"sentinel_enabled": True})
    monkeypatch.setattr(inst, "_sync_enforcement_after_save", lambda *args: None)

    with patch("github_rest.httpx.Client", client_cls):
        # Cache miss for repo 1150 on page 12 -> scans pages 1..12 and exits early (skips page 13).
        out = inst.update_repo_config(
            install_id=55,
            repo_id=1150,
            body=inst.RepoConfigPayload(sentinel_enabled=True),
            user=_user("100"),
        )
        assert out["full_name"] == "myorg/r1150"
        assert calls["count"] == 12

        # Second update on the same repo (now cached) makes 0 GitHub calls.
        out2 = inst.update_repo_config(
            install_id=55,
            repo_id=1150,
            body=inst.RepoConfigPayload(sentinel_enabled=True),
            user=_user("100"),
        )
        assert out2["full_name"] == "myorg/r1150"
        assert calls["count"] == 12


def test_update_repo_config_saves_in_scope_blocking(monkeypatch):
    """The payload field reaches the store; unset stays None, "leave it"."""
    import installations as inst

    saved = []
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "_resolve_repo_from_github", lambda *a, **k: ("myorg/r1", "main"))
    monkeypatch.setattr(inst, "_lookup_cached_repo", lambda *a: ("myorg/r1", "main"))
    monkeypatch.setattr(inst, "get_repo_config", lambda iid, rid: {})
    monkeypatch.setattr(inst, "set_repo_config", lambda **kw: saved.append(kw) or {})
    monkeypatch.setattr(inst, "_sync_enforcement_after_save", lambda *args: None)

    for body in (inst.RepoConfigPayload(tpm_in_scope_blocking=True), inst.RepoConfigPayload()):
        inst.update_repo_config(install_id=55, repo_id=1, body=body, user=_user("100"))

    assert [kw["tpm_in_scope_blocking"] for kw in saved] == [True, None]


def test_shared_store_index_reused_when_in_process_cache_cold(monkeypatch):
    """Cross-replica reuse: when in-process cache is cold, _lookup_cached_repo
    reads from grug_kv (get_install_repo_index) and skips GitHub pagination."""
    from unittest.mock import patch

    import github_rulesets_client
    import installations as inst

    client_cls, calls = _make_paginated_client([])
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        inst,
        "get_install_repo_index",
        lambda iid: {77: ("myorg/shared-repo", "develop")},
    )
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *args, **kwargs: github_rulesets_client.EnforcementDetection("external", None),
    )

    with patch("github_rest.httpx.Client", client_cls):
        out = inst.get_enforcement(install_id=88, repo_id=77, user=_user("100"))
    assert out == {"repo_id": 77, "enforcement_state": "external"}
    assert calls["count"] == 0


def test_benchmark_500_repo_dashboard_load_reduces_pagination_calls(monkeypatch):
    """Acceptance criterion benchmark: on a mocked 500-repo (5-page)
    installation, compare uncached baseline ((500 + 1) x 6 = 3,006
    /installation/repositories calls) vs cached dashboard load (6 calls)."""
    from unittest.mock import patch

    import github_rulesets_client
    import installations as inst

    num_pages = 5
    per_page = 100
    total_repos = num_pages * per_page  # 500 repos
    pages = [
        [
            {"id": p * per_page + i + 1, "full_name": f"org/repo-{p * per_page + i + 1}",
             "private": False, "default_branch": "main"}
            for i in range(per_page)
        ]
        for p in range(num_pages)
    ]

    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *args, **kwargs: github_rulesets_client.EnforcementDetection("grug_managed", 1),
    )

    # Before (uncached baseline: no cache hit, full pagination per repo).
    # With 500 repos at per_page=100, paginate_all makes 6 requests per scan
    # (5 full pages of 100 + 1 terminating empty page), so 501 scans = 3,006 calls.
    expected_pages_per_scan = num_pages + 1
    before_client_cls, before_calls = _make_paginated_client(pages)
    with patch("github_rest.httpx.Client", before_client_cls), \
         patch.object(inst, "_lookup_cached_repo", return_value=None), \
         patch.object(inst, "_store_install_repo_index", return_value=None), \
         patch("installations.paginate_all", side_effect=lambda *a, **kw: __import__("github_rest").paginate_all(*a, **{k: v for k, v in kw.items() if k != "stop_when"})):
        inst.list_install_repos(install_id=500, user=_user("100"))
        for rid in range(1, total_repos + 1):
            inst.get_enforcement(install_id=500, repo_id=rid, user=_user("100"))

    assert before_calls["count"] == (total_repos + 1) * expected_pages_per_scan  # 3,006

    # After (cached dashboard load: list_install_repos + 500 get_enforcement calls).
    inst._repo_index_cache.invalidate(500)
    after_client_cls, after_calls = _make_paginated_client(pages)
    with patch("github_rest.httpx.Client", after_client_cls):
        listed = inst.list_install_repos(install_id=500, user=_user("100"))
        assert len(listed["repos"]) == total_repos
        for rid in range(1, total_repos + 1):
            res = inst.get_enforcement(install_id=500, repo_id=rid, user=_user("100"))
            assert res["enforcement_state"] == "grug_managed"

    assert after_calls["count"] == expected_pages_per_scan  # 6 (501x reduction from 3,006)


def test_fix_enforcement_non_allowlisted_install_returns_403(monkeypatch):
    import installations as inst

    called = False
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "is_install_allowlisted", lambda _iid: False)

    def _never(*_a, **_k):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(inst, "with_install_token_retry", _never)
    with pytest.raises(HTTPException) as exc:
        inst.fix_enforcement(1, 2, user=_user("100"))
    assert exc.value.status_code == 403
    assert not called


def test_fix_enforcement_admin_bypasses_install_allowlist(monkeypatch):
    import installations as inst

    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "999"})
    monkeypatch.setattr(inst, "is_install_allowlisted", lambda _iid: False)
    monkeypatch.setattr(
        inst,
        "with_install_token_retry",
        lambda iid, fn, **_: {"repo_id": 2, "enforcement_state": "grug_managed"},
    )
    out = inst.fix_enforcement(1, 2, user=_user("100", role="admin"))
    assert out == {"repo_id": 2, "enforcement_state": "grug_managed"}
