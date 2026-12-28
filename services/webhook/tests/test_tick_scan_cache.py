"""Unit and regression tests for TickScanCache and reconcile_installs budget guards.

Verifies the per-tick scan snapshot contract across `reconcile_installs`,
`self_heal_installs`, and `_enforcement_reemission_pass`, plus bounded runtime
and check-list caps on `reconcile_installs`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import check_run_reconciler as reconciler
import chief_self_heal as heal
import github_rulesets_client
import httpx
import poller_handler
import pytest
from adapters import install_store, pg_install_store
from github_app_auth import TokenPurpose
from github_rulesets_client import EnforcementDetection
from tick_scan_cache import TickScanCache


def _iso_ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_pr(number: int, repo_id: int, *, sha: str, minutes_ago: float = 30.0) -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "body": "## Why\nChange\n## Acceptance criteria\n- a\n- b\n- c\n## Out of scope\nNone\nSize: S",
        "updated_at": _iso_ago(minutes_ago),
        "head": {"sha": sha},
        "base": {"sha": "base000", "repo": {"id": repo_id}},
    }


def _complete_runs() -> list[dict]:
    return [
        {"name": "Grug - Chief", "status": "completed", "conclusion": "success"},
        {"name": "Grug - Elder", "status": "completed", "conclusion": "success"},
        {"name": "Grug - Guard", "status": "completed", "conclusion": "success"},
    ]


def _wire_idle_other_passes(monkeypatch, installs: list[int]) -> None:
    monkeypatch.setenv("GRUG_ELDER_CANARY", "off")
    monkeypatch.setattr(poller_handler, "_prove_roles_anywhere_identity", lambda: None)
    monkeypatch.setattr(poller_handler, "list_allowlisted_installs", lambda: installs)
    monkeypatch.setattr(poller_handler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr(reconciler, "is_elder_paused", lambda **_: False)
    monkeypatch.setattr(poller_handler, "list_comment_records", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "list_pulse_enabled_repos", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "list_comment_nudge_repos", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "list_dep_watch_repos", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "list_reopen_watch_repos", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "list_hygiene_watch_repos", lambda _iid: [])
    monkeypatch.setattr(poller_handler, "_deep_publish_retry_pass", lambda: (0, 0))
    monkeypatch.setattr(poller_handler, "_install_reconciliation_pass", lambda: (0, 0, 0))
    monkeypatch.setattr(poller_handler, "_replay_missed_deliveries", lambda: {})
    monkeypatch.setattr(poller_handler, "get_enforcement_checks", lambda _iid: {})
    monkeypatch.setattr(poller_handler, "put_enforcement_checks", lambda _iid, _c: None)
    monkeypatch.setattr("silent_repos.report_silent_repos", lambda _i: (0, 0))
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)
    monkeypatch.setattr("observability.emit_enforcement_metric", lambda *_a, **_k: None)
    monkeypatch.setattr("observability.emit_count", lambda *_a, **_k: None)


def test_full_tick_reuses_configs_repos_prs_and_checks_across_all_three_passes(monkeypatch):
    """Per-tick contract: at most one get_repo_configs query and one
    list_installation_repos call per install, and zero repeated open-PR or
    check-run listings in chief_self_heal for unmutated PRs."""
    installs = [10, 20]
    _wire_idle_other_passes(monkeypatch, installs)

    repos_by_install = {
        10: [
            {"id": 101, "full_name": "org1/stored", "default_branch": "main"},
            {"id": 102, "full_name": "org1/unstored", "default_branch": "main"},
        ],
        20: [
            {"id": 201, "full_name": "org2/alpha", "default_branch": "main"},
        ],
    }
    prs_by_repo = {
        ("org1", "stored"): [_open_pr(1, 101, sha="sha101a"), _open_pr(2, 101, sha="sha101b")],
        ("org1", "unstored"): [_open_pr(3, 102, sha="sha102a")],
        ("org2", "alpha"): [_open_pr(4, 201, sha="sha201a")],
    }
    stored_cfg = pg_install_store.default_repo_config()
    stored_cfg["check_run_reconcile_enabled"] = True

    counts = {
        "get_repo_configs": 0,
        "per_row_get_item": 0,
        "list_installation_repos": 0,
        "open_prs": 0,
        "check_runs": 0,
        "ruleset_tokens": 0,
    }

    def fake_get_repo_configs(iid: int) -> dict[int, dict]:
        counts["get_repo_configs"] += 1
        # Repo 102 is intentionally absent to verify fallback to default_repo_config().
        return {101: dict(stored_cfg)} if iid == 10 else {201: dict(stored_cfg)}

    def forbid_per_row(*_args, **_kwargs):
        counts["per_row_get_item"] += 1
        raise AssertionError("Per-row _get_item must not be called when TickScanCache is active")

    def fake_retry(iid: int, fn, **kwargs):
        if kwargs.get("purpose") is TokenPurpose.RULESET:
            counts["ruleset_tokens"] += 1
        return fn(f"tok-{iid}")

    def fake_list_install_repos(token: str) -> list[dict]:
        counts["list_installation_repos"] += 1
        iid = int(token.split("-")[1])
        return list(repos_by_install[iid])

    def fake_httpx_get(url: str, params=None, headers=None, timeout=None):
        counts["open_prs"] += 1
        assert params["sort"] == "updated"
        assert params["direction"] == "desc"
        owner, repo = url.split("/repos/")[1].split("/pulls")[0].split("/")
        return httpx.Response(200, request=httpx.Request("GET", url), json=prs_by_repo[(owner, repo)])

    def fake_list_check_runs(token: str, owner: str, repo: str, ref: str) -> list[dict]:
        counts["check_runs"] += 1
        return _complete_runs()

    monkeypatch.setattr(poller_handler, "with_install_token_retry", fake_retry)
    monkeypatch.setattr(reconciler, "with_install_token_retry", fake_retry)
    monkeypatch.setattr(heal, "with_install_token_retry", fake_retry)
    monkeypatch.setattr(install_store, "get_repo_configs", fake_get_repo_configs)
    monkeypatch.setattr(pg_install_store, "_get_item", forbid_per_row)
    monkeypatch.setattr(
        reconciler, "list_check_run_reconcile_repos",
        lambda iid: list(repos_by_install[iid]),
    )
    monkeypatch.setattr(github_rulesets_client, "list_installation_repos", fake_list_install_repos)
    monkeypatch.setattr(
        github_rulesets_client, "detect_enforcement",
        lambda *_a, **_k: EnforcementDetection("grug_managed", None),
    )
    monkeypatch.setattr(httpx, "get", fake_httpx_get)
    monkeypatch.setattr(reconciler, "list_check_runs_for_ref", fake_list_check_runs)
    monkeypatch.setattr(heal, "list_check_runs_for_ref", fake_list_check_runs)

    out = poller_handler.handler({}, None)

    assert out["installs"] == 2
    assert out["check_run_reconciled"] == 0
    assert out["chief_self_heal_published"] == 0
    assert out["enforcement_emitted"] == 3
    assert counts["get_repo_configs"] == 2
    assert counts["per_row_get_item"] == 0
    assert counts["list_installation_repos"] == 2
    assert counts["open_prs"] == 3
    assert counts["check_runs"] == 4
    assert counts["ruleset_tokens"] == 2


@pytest.mark.parametrize("mutation_kind", ["sweep_stuck", "dispatch_missing_chief", "enqueue_elder"])
def test_mutated_pr_invalidates_cached_check_runs_for_chief_self_heal(monkeypatch, mutation_kind):
    """Invalidation contract: sweeping a stuck run, dispatching a missing persona,
    or enqueueing Elder evicts `(owner, repo, head_sha)` so chief_self_heal reads
    fresh check-run state instead of duplicating recovery."""
    cache = TickScanCache()
    pr = _open_pr(7, 101, sha="sha_mut")
    pr["title"] = "Mutated PR"

    if mutation_kind == "sweep_stuck":
        initial_runs = [
            {"id": 91, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso_ago(200)},
            {"name": "Grug - Chief", "status": "completed", "conclusion": "success"},
            {"name": "Grug - Guard", "status": "completed", "conclusion": "success"},
        ]
    elif mutation_kind == "dispatch_missing_chief":
        initial_runs = [
            {"name": "Grug - Elder", "status": "completed", "conclusion": "success"},
            {"name": "Grug - Guard", "status": "completed", "conclusion": "success"},
        ]
    else:  # enqueue_elder
        initial_runs = [
            {"name": "Grug - Chief", "status": "completed", "conclusion": "success"},
            {"name": "Grug - Guard", "status": "completed", "conclusion": "success"},
        ]

    # After reconciliation mutates the PR, GitHub now reports fresh complete state.
    fresh_runs = _complete_runs()
    check_list_calls: list[str] = []

    def fake_list_check_runs(_token, _owner, _repo, sha):
        check_list_calls.append(sha)
        return initial_runs if len(check_list_calls) == 1 else fresh_runs

    monkeypatch.setattr(reconciler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr(reconciler, "is_elder_paused", lambda **_: False)
    monkeypatch.setattr(
        reconciler, "list_check_run_reconcile_repos",
        lambda _iid: [{"id": 101, "full_name": "org/repo"}],
    )
    monkeypatch.setattr(reconciler, "with_install_token_retry", lambda _iid, fn: fn("tok"))
    monkeypatch.setattr(reconciler, "_list_open_pull_requests", lambda *_a: [pr])
    monkeypatch.setattr(reconciler, "list_check_runs_for_ref", fake_list_check_runs)
    monkeypatch.setattr(reconciler, "patch_check_run", lambda *_a, **_k: None)
    monkeypatch.setattr("dispatcher.dispatch", lambda *_a, **_k: None)
    monkeypatch.setattr("rerun.enqueue_rerun", lambda **_k: None)
    monkeypatch.setattr("async_dispatch.enqueue_elder_durable", lambda **_k: True)
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)
    monkeypatch.setattr("observability.emit_count", lambda *_a, **_k: None)
    monkeypatch.setattr(install_store, "get_repo_configs", lambda _iid: {})

    reconciler.reconcile_installs([1], scan_cache=cache)

    # Now run chief_self_heal with the same shared cache.
    rechecks: list[dict] = []
    monkeypatch.setattr(heal, "with_install_token_retry", lambda _iid, fn: fn("tok"))
    monkeypatch.setattr(
        github_rulesets_client, "list_installation_repos",
        lambda _tok: [{"id": 101, "full_name": "org/repo"}],
    )
    monkeypatch.setattr(heal, "list_check_runs_for_ref", fake_list_check_runs)
    monkeypatch.setattr("dispatcher.run_chief_recheck", lambda **kw: rechecks.append(kw))

    published, failed = heal.self_heal_installs([1], scan_cache=cache)
    assert (published, failed) == (0, 0)
    assert check_list_calls == ["sha_mut", "sha_mut"]
    assert rechecks == []


def test_failed_db_config_lookup_is_never_cached(monkeypatch):
    """Error-isolation contract: transient DB failures in get_repo_configs must
    not be cached so a later pass in the same tick can succeed."""
    cache = TickScanCache()
    db_attempts = 0

    def flaky_db(_iid: int) -> dict[int, dict]:
        nonlocal db_attempts
        db_attempts += 1
        if db_attempts == 1:
            raise RuntimeError("transient db error")
        return {5: {"tpm_enabled": False}}

    monkeypatch.setattr(install_store, "get_repo_configs", flaky_db)
    with pytest.raises(RuntimeError, match="transient db error"):
        cache.get_repo_config(1, 5)
    assert cache.get_repo_config(1, 5) == {"tpm_enabled": False}
    assert db_attempts == 2
    assert cache.get_repo_config(1, 5) == {"tpm_enabled": False}
    assert db_attempts == 2


@pytest.mark.parametrize(
    ("method_name", "args", "exc_cls", "expected"),
    [
        ("get_installation_repos", (1,), httpx.ConnectError, [{"id": 5, "full_name": "org/repo"}]),
        ("get_open_prs", ("org", "repo"), httpx.ReadTimeout, [{"number": 1}]),
        ("get_check_runs", ("org", "repo", "sha1"), httpx.ReadTimeout, [{"name": "Grug - Chief"}]),
    ],
)
def test_failed_github_lookups_are_never_cached(method_name, args, exc_cls, expected):
    """Error-isolation contract: transient GitHub read failures must not be
    cached so a later pass in the same tick can retry and succeed."""
    cache = TickScanCache()
    attempts = 0

    def flaky_loader() -> list[dict]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise exc_cls("transient gh error")
        return expected

    method = getattr(cache, method_name)
    with pytest.raises(exc_cls):
        method(*args, flaky_loader)
    assert method(*args, flaky_loader) == expected
    assert attempts == 2
    assert method(*args, flaky_loader) == expected
    assert attempts == 2


def test_reconcile_installs_halts_cleanly_on_check_list_cap(monkeypatch, caplog):
    """Budget guard contract: reconcile_installs stops once _MAX_CHECK_LISTS
    is reached and logs a structured check_run_reconcile_tick_summary event."""
    monkeypatch.setattr(reconciler, "_MAX_CHECK_LISTS", 2)
    monkeypatch.setattr(reconciler, "_DEADLINE_S", 60.0)
    monkeypatch.setattr(reconciler.time, "time", lambda: 0.0)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr(
        reconciler, "list_check_run_reconcile_repos",
        lambda _iid: [
            {"id": 101, "full_name": "org/r1"},
            {"id": 102, "full_name": "org/r2"},
        ],
    )
    monkeypatch.setattr(reconciler, "with_install_token_retry", lambda _iid, fn: fn("tok"))
    monkeypatch.setattr(install_store, "get_repo_configs", lambda _iid: {})
    monkeypatch.setattr(
        reconciler, "_list_open_pull_requests",
        lambda _t, _o, repo, rid: [
            _open_pr(1, rid, sha=f"{repo}-1"),
            _open_pr(2, rid, sha=f"{repo}-2"),
            _open_pr(3, rid, sha=f"{repo}-3"),
        ],
    )
    seen_shas: list[str] = []

    def fake_checks(_t, _o, _r, sha):
        seen_shas.append(sha)
        return _complete_runs()

    monkeypatch.setattr(reconciler, "list_check_runs_for_ref", fake_checks)
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)

    with caplog.at_level(logging.INFO):
        total, failed = reconciler.reconcile_installs([1])

    assert (total, failed) == (0, 0)
    assert seen_shas == ["r1-1", "r1-2"]
    summary = next(r for r in caplog.records if r.getMessage() == "check_run_reconcile_tick_summary")
    assert summary.stopped_early is True
    assert summary.stop_reason == "check_list_cap"
    assert summary.check_lists == 2
    assert summary.max_check_lists == 2
    assert summary.deferred_prs == 1
    assert summary.deferred_repos == 1


def test_reconcile_installs_halts_cleanly_on_deadline(monkeypatch, caplog):
    """Budget guard contract: reconcile_installs stops immediately when
    _DEADLINE_S is already expired and logs check_run_reconcile_tick_summary."""
    monkeypatch.setattr(reconciler, "_DEADLINE_S", -1.0)
    monkeypatch.setattr(reconciler, "_MAX_CHECK_LISTS", 100)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)

    with patch.object(reconciler, "list_check_run_reconcile_repos") as mock_repos:
        with caplog.at_level(logging.INFO):
            total, failed = reconciler.reconcile_installs([1, 2])

    assert (total, failed) == (0, 0)
    mock_repos.assert_not_called()
    summary = next(r for r in caplog.records if r.getMessage() == "check_run_reconcile_tick_summary")
    assert summary.stopped_early is True
    assert summary.stop_reason == "deadline"
    assert summary.check_lists == 0


def test_a_capped_pass_starts_one_repo_further_every_tick(monkeypatch):
    """The store lists the repos in one fixed order. A pass that always stops at the
    cap would never reach the last ones, so the start moves on with each tick."""
    monkeypatch.setattr(reconciler, "_MAX_CHECK_LISTS", 1)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda _iid: False)
    monkeypatch.setattr(
        reconciler, "list_check_run_reconcile_repos",
        lambda _iid: [{"id": n, "full_name": f"org/r{n}"} for n in (1, 2, 3)],
    )
    monkeypatch.setattr(reconciler, "with_install_token_retry", lambda _iid, fn: fn("tok"))
    monkeypatch.setattr(install_store, "get_repo_configs", lambda _iid: {})
    monkeypatch.setattr(
        reconciler, "_list_open_pull_requests",
        lambda _t, _o, repo, rid: [_open_pr(1, rid, sha=repo)],
    )
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)
    first: list[str] = []
    monkeypatch.setattr(
        reconciler, "list_check_runs_for_ref",
        lambda _t, _o, _r, sha: first.append(sha) or _complete_runs(),
    )
    for tick in (300, 301, 302, 303):
        monkeypatch.setattr(reconciler.time, "time", lambda t=tick: t * 900.0 + 20)
        reconciler.reconcile_installs([7])
    assert first == ["r1", "r2", "r3", "r1"]


def test_a_capped_pass_starts_one_installation_further_every_tick(monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr("observability.emit_gauge", lambda *_a, **_k: None)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda iid: seen.append(iid) or True)
    for tick in (4, 5):
        monkeypatch.setattr(reconciler.time, "time", lambda t=tick: t * 900.0)
        reconciler.reconcile_installs([10, 20])
    assert seen == [10, 20, 20, 10]
    assert reconciler.reconcile_installs([]) == (0, 0)
