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

    for body in (inst.RepoConfigPayload(tpm_in_scope_blocking=True, tpm_open_box_blocking=True), inst.RepoConfigPayload()):
        inst.update_repo_config(install_id=55, repo_id=1, body=body, user=_user("100"))

    assert [kw["tpm_in_scope_blocking"] for kw in saved] == [True, None]
    assert [kw["tpm_open_box_blocking"] for kw in saved] == [True, None]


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


# --- batch enforcement + shared enforcement cache (#1462) -------------------


def _shared_enforcement_store(monkeypatch, inst, *, on_query=lambda: None) -> dict:
    """Stand-in for the grug_kv row that every api pod reads: {install: {repo: state}}."""
    rows: dict[int, dict[int, str]] = {}

    def _get(iid):
        on_query()
        return dict(rows.get(iid, {}))

    def _put(iid, states, merge=True):
        on_query()
        rows.setdefault(iid, {}).update(states)

    monkeypatch.setattr(inst, "get_install_enforcement_cache", _get)
    monkeypatch.setattr(inst, "put_install_enforcement_cache", _put)
    monkeypatch.setattr(
        inst, "delete_install_enforcement_cache",
        lambda iid, rid=None: rows.get(iid, {}).pop(rid, None),
    )
    return rows


def test_batch_enforcement_validation_422_unknown_field_and_over_100_unique(monkeypatch):
    """Requirement 1 & acceptance criterion: unknown fields and >100 unique
    repo_ids return HTTP 422; 100 unique IDs (even with duplicates) succeed."""
    import auth.dependencies as deps
    import installations as inst
    import main
    from fastapi.testclient import TestClient

    monkeypatch.setenv("GRUG_CF_AUTH_FAIL_OPEN", "1")
    monkeypatch.setattr(deps, "verify_active_session", lambda _cookie: "100")
    monkeypatch.setattr(deps, "get_user", lambda _gh_id: _user("100"))
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    inst._repo_index_cache.put(
        1, {i: (f"org/r{i}", "main") for i in range(1, 102)},
    )
    rows = _shared_enforcement_store(monkeypatch, inst)
    rows[1] = {i: "grug_managed" for i in range(1, 102)}

    client = TestClient(main.app)
    client.cookies.set("grug_session", "valid")

    # Unknown field -> 422 (ConfigDict(extra="forbid"))
    resp_extra = client.post(
        "/api/v1/installations/1/enforcement/batch",
        json={"repo_ids": [1], "unknown_field": True},
    )
    assert resp_extra.status_code == 422

    # 101 unique IDs -> 422
    resp_over = client.post(
        "/api/v1/installations/1/enforcement/batch",
        json={"repo_ids": list(range(1, 102))},
    )
    assert resp_over.status_code == 422

    # 100 unique IDs (with duplicates) -> 200
    resp_ok = client.post(
        "/api/v1/installations/1/enforcement/batch",
        json={"repo_ids": list(range(1, 101)) + [1, 2]},
    )
    assert resp_ok.status_code == 200
    assert len(resp_ok.json()["results"]) == 100


def test_batch_enforcement_cross_installation_returns_403(monkeypatch):
    """Requirement 2 & acceptance criterion: cross-installation caller gets 403."""
    import installations as inst

    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "999"})
    with pytest.raises(HTTPException) as exc:
        inst.get_enforcement_batch(
            1, inst.EnforcementBatchRequest(repo_ids=[10]), user=_user("100"),
        )
    assert exc.value.status_code == 403


def test_batch_enforcement_all_five_states_and_omits_foreign_repos(monkeypatch):
    """Requirements 4, 6 & guardrail: preserve all 5 EnforcementState values
    and omit any repo_id not visible to install_id (do not leak foreign repos)."""
    from unittest.mock import patch

    import github_rulesets_client
    import installations as inst

    state_by_repo = {
        "r1": "grug_managed",
        "r2": "external",
        "r3": "none",
        "r4": "unknown",
        "r5": "permission_denied",
    }
    pages = [[
        {"id": i, "full_name": f"myorg/r{i}", "default_branch": "main"}
        for i in range(1, 6)
    ]]
    client_cls, calls = _make_paginated_client(pages)
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda _tok, _owner, repo, _br, _chk: github_rulesets_client.EnforcementDetection(
            state_by_repo[repo], None,
        ),
    )

    with patch("github_rest.httpx.Client", client_cls):
        out = inst.get_enforcement_batch(
            42,
            inst.EnforcementBatchRequest(repo_ids=[1, 2, 3, 4, 5, 9999]),
            user=_user("100"),
        )

    assert out == {
        "results": [
            {"repo_id": 1, "enforcement_state": "grug_managed"},
            {"repo_id": 2, "enforcement_state": "external"},
            {"repo_id": 3, "enforcement_state": "none"},
            {"repo_id": 4, "enforcement_state": "unknown"},
            {"repo_id": 5, "enforcement_state": "permission_denied"},
        ],
    }
    assert calls["count"] == 1


def test_batch_enforcement_429_degrades_single_repo_and_never_caches_degraded(monkeypatch):
    """Acceptance criterion: a GitHub 429 on 1 repo in a batch returns
    degraded: True (grug_managed if stored ruleset id, else unknown) for that
    repo only, returns live states for all others, and never caches degraded."""
    import httpx
    import github_rulesets_client
    import installations as inst

    inst._repo_index_cache.put(
        7,
        {
            1: ("myorg/ok", "main"),
            2: ("myorg/rate-stored", "main"),
            3: ("myorg/rate-unstored", "main"),
        },
    )
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(
        inst,
        "get_repo_configs",
        lambda iid: {2: {"enforcement_ruleset_id": 777}},
    )
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))

    rows = _shared_enforcement_store(monkeypatch, inst)
    detect_calls: list[str] = []
    fail_rate_limited = True

    def _detect(_tok, _owner, repo, _br, _chk):
        detect_calls.append(repo)
        if fail_rate_limited and repo.startswith("rate-"):
            req = httpx.Request("GET", f"https://api.github.com/repos/myorg/{repo}/rulesets")
            raise httpx.HTTPStatusError(
                "429", request=req, response=httpx.Response(429, request=req),
            )
        return github_rulesets_client.EnforcementDetection("grug_managed", 1)

    monkeypatch.setattr(github_rulesets_client, "detect_enforcement", _detect)

    first = inst.get_enforcement_batch(
        7, inst.EnforcementBatchRequest(repo_ids=[1, 2, 3]), user=_user("100"),
    )
    assert first == {
        "results": [
            {"repo_id": 1, "enforcement_state": "grug_managed"},
            {"repo_id": 2, "enforcement_state": "grug_managed", "degraded": True},
            {"repo_id": 3, "enforcement_state": "unknown", "degraded": True},
        ],
    }
    # Healthy repo 1 is cached; degraded repos 2 & 3 are NOT cached.
    assert rows == {7: {1: "grug_managed"}}

    # Once GitHub recovers, retrying only calls detect_enforcement for repos 2 & 3.
    detect_calls.clear()
    fail_rate_limited = False
    second = inst.get_enforcement_batch(
        7, inst.EnforcementBatchRequest(repo_ids=[1, 2, 3]), user=_user("100"),
    )
    assert second == {
        "results": [
            {"repo_id": 1, "enforcement_state": "grug_managed"},
            {"repo_id": 2, "enforcement_state": "grug_managed"},
            {"repo_id": 3, "enforcement_state": "grug_managed"},
        ],
    }
    assert sorted(detect_calls) == ["rate-stored", "rate-unstored"]


def test_enforcement_shared_cache_and_store_error_resilience(monkeypatch):
    """Requirements 3, 9 & guardrail: warm shared grug_kv cache serves 0 live
    GitHub calls for both batch and single GET endpoints; psycopg.Error and
    DatabaseUrlMissingError on store reads/writes never break live detection."""
    import github_rulesets_client
    import installations as inst
    import psycopg
    from adapters.pg_base import DatabaseUrlMissingError

    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))

    # 1. Warm shared grug_kv -> 0 live GitHub calls.
    monkeypatch.setattr(
        inst,
        "get_install_enforcement_cache",
        lambda iid: {10: "external", 20: "none"},
    )
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call GitHub")),
    )
    batch_out = inst.get_enforcement_batch(
        8, inst.EnforcementBatchRequest(repo_ids=[10, 20]), user=_user("100"),
    )
    assert batch_out == {
        "results": [
            {"repo_id": 10, "enforcement_state": "external"},
            {"repo_id": 20, "enforcement_state": "none"},
        ],
    }
    single_out = inst.get_enforcement(8, 10, user=_user("100"))
    assert single_out == {"repo_id": 10, "enforcement_state": "external"}

    # 2. Store hiccups (DatabaseUrlMissingError / psycopg.Error) never break live detection.
    inst._repo_index_cache.put(8, {30: ("myorg/r30", "main")})
    monkeypatch.setattr(
        github_rulesets_client,
        "detect_enforcement",
        lambda *a, **k: github_rulesets_client.EnforcementDetection("grug_managed", 3),
    )
    for exc in (DatabaseUrlMissingError("missing"), psycopg.OperationalError("down")):
        monkeypatch.setattr(
            inst,
            "get_install_enforcement_cache",
            lambda _iid, _e=exc: (_ for _ in ()).throw(_e),
        )
        monkeypatch.setattr(
            inst,
            "put_install_enforcement_cache",
            lambda _iid, _st, merge=True, _e=exc: (_ for _ in ()).throw(_e),
        )
        out = inst.get_enforcement_batch(
            8, inst.EnforcementBatchRequest(repo_ids=[30]), user=_user("100"),
        )
        assert out == {"results": [{"repo_id": 30, "enforcement_state": "grug_managed"}]}


def test_enforcement_cache_invalidation_on_fix_and_sync_after_save(monkeypatch):
    """Requirement 7: fix_enforcement and _sync_enforcement_after_save
    invalidate the affected repo_id, and only that one, in grug_kv."""
    import installations as inst

    deleted: list[tuple[int, int | None]] = []
    monkeypatch.setattr(
        inst,
        "delete_install_enforcement_cache",
        lambda iid, rid=None: deleted.append((iid, rid)),
    )
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(
        inst,
        "with_install_token_retry",
        lambda iid, fn, **_: {"repo_id": 5, "enforcement_state": "grug_managed"},
    )

    inst.fix_enforcement(3, 5, user=_user("100"))
    assert deleted == [(3, 5)]

    # _sync_enforcement_after_save on tpm_enabled toggle
    monkeypatch.setattr(inst, "_toggle_enforcement", lambda *a, **k: None)
    monkeypatch.setattr(inst, "_reconcile_required_checks", lambda *a, **k: None)
    inst._sync_enforcement_after_save(
        3, 6, "myorg/r6", "main",
        {"tpm_enabled": True}, {"tpm_enabled": False},
    )
    assert deleted == [(3, 5), (3, 6)]


def _run_enforcement_benchmark_case(
    n: int,
    monkeypatch: pytest.MonkeyPatch,
    inst: object,
    github_rulesets_client: object,
    *,
    simulated_gh_latency_s: float = 0.005,
) -> dict[str, float | int]:
    """Run one before-vs-after benchmark measurement for `n` guarded repos."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    repo_ids = list(range(1, n + 1))
    repo_index = {rid: (f"org/repo-{rid}", "main") for rid in repo_ids}

    pg_queries = {"count": 0}
    gh_calls = {"count": 0}

    def _fake_get_installation(_iid: int) -> dict[str, str]:
        pg_queries["count"] += 1
        return {"installed_by_user_id": "100"}

    def _fake_get_repo_configs(_iid: int) -> dict:
        pg_queries["count"] += 1
        return {}

    def _fake_detect(_tok: str, _owner: str, _repo: str, _br: str, _chk: str):
        gh_calls["count"] += 1
        time.sleep(simulated_gh_latency_s)
        return github_rulesets_client.EnforcementDetection("grug_managed", 1)

    monkeypatch.setattr(inst, "get_installation", _fake_get_installation)
    monkeypatch.setattr(inst, "get_repo_configs", _fake_get_repo_configs)
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    # Cache reads and writes are Postgres queries too, so they count.
    def _count_query() -> None:
        pg_queries["count"] += 1

    rows = _shared_enforcement_store(monkeypatch, inst, on_query=_count_query)
    monkeypatch.setattr(github_rulesets_client, "detect_enforcement", _fake_detect)

    # BEFORE: N individual GET /enforcement requests in waves of 5, uncached.
    # Each HTTP request also runs 1 get_user query in require_authenticated.
    inst._repo_index_cache.put(n, repo_index)
    cached_read = inst._get_cached_enforcement_states
    cached_write = inst._store_enforcement_states
    monkeypatch.setattr(inst, "_get_cached_enforcement_states", lambda iid, ids: {})
    monkeypatch.setattr(inst, "_store_enforcement_states", lambda iid, states: None)
    pg_queries["count"] = 0
    gh_calls["count"] = 0
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=5) as wave_pool:
        def _single_get(rid: int) -> dict:
            pg_queries["count"] += 1  # get_user in require_authenticated
            return inst.get_enforcement(n, rid, user=_user("100"))

        before_out = list(wave_pool.map(_single_get, repo_ids))
    before_ms = (time.perf_counter() - t0) * 1000.0
    before_http = n
    before_pg = pg_queries["count"]
    before_gh = gh_calls["count"]
    assert len(before_out) == n
    assert before_pg == 2 * n
    assert before_gh == n

    # AFTER (cold cache): 1 POST /enforcement/batch request.
    inst._repo_index_cache.put(n, repo_index)
    monkeypatch.setattr(inst, "_get_cached_enforcement_states", cached_read)
    monkeypatch.setattr(inst, "_store_enforcement_states", cached_write)
    assert rows == {}
    pg_queries["count"] = 0
    gh_calls["count"] = 0
    t1 = time.perf_counter()
    pg_queries["count"] += 1  # get_user in require_authenticated
    cold_out = inst.get_enforcement_batch(
        n, inst.EnforcementBatchRequest(repo_ids=repo_ids), user=_user("100"),
    )
    after_cold_ms = (time.perf_counter() - t1) * 1000.0
    after_http = 1
    after_cold_pg = pg_queries["count"]
    after_cold_gh = gh_calls["count"]
    assert len(cold_out["results"]) == n
    assert after_cold_pg == 5  # user + installation + configs + cache read + cache write
    assert after_cold_gh == n

    # AFTER (warm cache): 1 POST /enforcement/batch request, 0 live GitHub calls.
    pg_queries["count"] = 0
    gh_calls["count"] = 0
    t2 = time.perf_counter()
    pg_queries["count"] += 1  # get_user in require_authenticated
    warm_out = inst.get_enforcement_batch(
        n, inst.EnforcementBatchRequest(repo_ids=repo_ids), user=_user("100"),
    )
    after_warm_ms = (time.perf_counter() - t2) * 1000.0
    after_warm_pg = pg_queries["count"]
    after_warm_gh = gh_calls["count"]
    assert len(warm_out["results"]) == n
    assert after_warm_pg == 3  # user + installation + cache read
    assert after_warm_gh == 0

    assert after_http < before_http
    assert after_cold_pg < before_pg
    assert after_warm_ms < before_ms

    return {
        "before_http": before_http,
        "after_http": after_http,
        "before_pg": before_pg,
        "after_cold_pg": after_cold_pg,
        "after_warm_pg": after_warm_pg,
        "before_ms": round(before_ms, 2),
        "after_cold_ms": round(after_cold_ms, 2),
        "after_warm_ms": round(after_warm_ms, 2),
    }


def test_benchmark_batch_enforcement_15_50_100_repos(monkeypatch):
    """Repeatable benchmark measuring before (per-repo GET /enforcement in
    waves of 5, uncached) vs. after (POST /enforcement/batch, cold + warm)
    HTTP request counts, Postgres query counts, and wall-clock latency for
    15, 50, and 100 guarded repositories."""
    import github_rulesets_client
    import installations as inst

    metrics = {
        n: _run_enforcement_benchmark_case(n, monkeypatch, inst, github_rulesets_client)
        for n in (15, 50, 100)
    }
    assert set(metrics.keys()) == {15, 50, 100}


def _batch_setup(monkeypatch, inst, repos=(1, 2)) -> None:
    monkeypatch.setattr(inst, "get_installation", lambda iid: {"installed_by_user_id": "100"})
    monkeypatch.setattr(inst, "get_repo_configs", lambda iid: {2: {"enforcement_ruleset_id": 9}})
    monkeypatch.setattr(inst, "with_install_token_retry", lambda iid, fn, **_: fn("tok"))
    monkeypatch.setattr(
        inst, "get_install_repo_index", lambda iid: {r: (f"o/r{r}", "main") for r in repos},
    )


def _batch(inst, repo_ids, user_id="100", install_id=42):
    body = inst.EnforcementBatchRequest(repo_ids=repo_ids)
    return inst.get_enforcement_batch(install_id, body, user=_user(user_id))["results"]


def test_an_invalidation_reaches_every_api_process(monkeypatch):
    """After a fix clears the shared row, no process answers from its memory."""
    import github_rulesets_client as rules
    import installations as inst

    _batch_setup(monkeypatch, inst)
    rows = _shared_enforcement_store(monkeypatch, inst)
    live = {"r1": "none", "r2": "none"}
    monkeypatch.setattr(
        rules, "detect_enforcement",
        lambda _t, _o, repo, _b, _c: rules.EnforcementDetection(live[repo], None),
    )
    assert _batch(inst, [1])[0]["enforcement_state"] == "none"
    live["r1"] = "grug_managed"
    rows[42].pop(1)  # another pod, or the webhook service, cleared the shared entry
    assert _batch(inst, [1])[0]["enforcement_state"] == "grug_managed"
    assert inst.get_enforcement(42, 1, user=_user("100"))["enforcement_state"] == "grug_managed"


def test_a_malformed_repo_list_degrades_the_repos_instead_of_dropping_them(monkeypatch):
    import installations as inst
    from github_rest import GitHubMalformedPayload

    _batch_setup(monkeypatch, inst)
    rows = _shared_enforcement_store(monkeypatch, inst)
    monkeypatch.setattr(inst, "get_install_repo_index", lambda iid: None)

    def _malformed(*_a, **_k):
        raise GitHubMalformedPayload("no repositories key")

    monkeypatch.setattr(inst, "paginate_all", _malformed)
    assert _batch(inst, [1, 2]) == [
        {"repo_id": 1, "enforcement_state": "unknown", "degraded": True},
        {"repo_id": 2, "enforcement_state": "grug_managed", "degraded": True},
    ]
    assert rows == {}


def test_one_unreadable_answer_degrades_only_its_repo(monkeypatch):
    import json

    import github_rulesets_client as rules
    import installations as inst

    _batch_setup(monkeypatch, inst)
    rows = _shared_enforcement_store(monkeypatch, inst)

    def _detect(_t, _o, repo, _b, _c):
        if repo == "r1":
            json.loads("<html>")  # what resp.json() raises on a page that is no JSON
        return rules.EnforcementDetection("none", None)

    monkeypatch.setattr(rules, "detect_enforcement", _detect)
    assert _batch(inst, [1, 2]) == [
        {"repo_id": 1, "enforcement_state": "unknown", "degraded": True},
        {"repo_id": 2, "enforcement_state": "none"},
    ]
    assert rows == {42: {2: "none"}}


def test_a_warm_cache_answers_only_the_owner_of_its_installation(monkeypatch):
    import installations as inst
    from fastapi import HTTPException

    _batch_setup(monkeypatch, inst)
    rows = _shared_enforcement_store(monkeypatch, inst)
    rows.update({42: {1: "none"}, 43: {7: "external"}})
    for read in (
        lambda: _batch(inst, [1], user_id="200"),
        lambda: inst.get_enforcement(42, 1, user=_user("200")),
    ):
        with pytest.raises(HTTPException) as refused:
            read()
        assert refused.value.status_code == 403
    monkeypatch.setattr(inst, "paginate_all", lambda *a, **k: [])
    assert _batch(inst, [7]) == []
