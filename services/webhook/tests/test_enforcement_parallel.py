"""Tests for parallel inline repository enforcement, wall-clock budget, and
consolidated ruleset reads during managed-ruleset healing."""

from __future__ import annotations

import logging
import threading
import time
from unittest.mock import patch

import httpx
import pytest
from dispatcher import (
    _enforce_budget_seconds,
    _enforce_max_workers,
    _enforce_on_repos,
)
from enforcement import GRUG_DOR_CHECK_NAME, GRUG_TPM_RULESET_NAME, ensure_enforcement
from github_rulesets_client import EnforcementDetection
from personas.tribe import CHECK_ELDER


def _repo_list(count: int) -> list[dict]:
    return [
        {"id": i + 1, "full_name": f"sample-owner/repo-{i}", "default_branch": "main"}
        for i in range(count)
    ]


def test_enforce_max_workers_defaults_and_bounds(monkeypatch):
    """Worker count defaults to 4, accepts env overrides, and clamps to [1, 6]."""
    monkeypatch.delenv("GRUG_ENFORCE_MAX_WORKERS", raising=False)
    assert _enforce_max_workers() == 4

    monkeypatch.setenv("GRUG_ENFORCE_MAX_WORKERS", "2")
    assert _enforce_max_workers() == 2

    monkeypatch.setenv("GRUG_ENFORCE_MAX_WORKERS", "20")
    assert _enforce_max_workers() == 6

    monkeypatch.setenv("GRUG_ENFORCE_MAX_WORKERS", "0")
    assert _enforce_max_workers() == 1

    monkeypatch.setenv("GRUG_ENFORCE_MAX_WORKERS", "not-a-number")
    assert _enforce_max_workers() == 4


def test_enforce_budget_seconds_defaults_and_bounds(monkeypatch):
    """Wall-clock budget defaults to 6.5s and stays strictly below GitHub's 10s ACK limit."""
    monkeypatch.delenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", raising=False)
    assert _enforce_budget_seconds() == 6.5

    monkeypatch.setenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "3.0")
    assert _enforce_budget_seconds() == 3.0

    monkeypatch.setenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "15.0")
    assert _enforce_budget_seconds() == 7.5

    monkeypatch.setenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "-1")
    assert _enforce_budget_seconds() == 6.5

    monkeypatch.setenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "bad")
    assert _enforce_budget_seconds() == 6.5


def test_enforce_on_repos_runs_concurrently_with_bounded_workers(monkeypatch):
    """_enforce_on_repos executes repositories concurrently up to max_workers=4
    and fails if execution reverts to a sequential loop."""
    monkeypatch.delenv("GRUG_ENFORCE_MAX_WORKERS", raising=False)
    monkeypatch.delenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", raising=False)

    lock = threading.Lock()
    active = 0
    peak_active = 0
    completed: list[str] = []

    def fake_ensure(_token, _owner, repo, _branch, _iid, _rid):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.06)
        with lock:
            active -= 1
            completed.append(repo)
        return "grug_managed"

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _iid, fn, **_: fn("tok")), \
         patch("enforcement.ensure_enforcement", side_effect=fake_ensure), \
         patch("grug_command_labels.ensure_command_labels", return_value=True):
        t0 = time.monotonic()
        _enforce_on_repos(42, _repo_list(10))
        elapsed = time.monotonic() - t0

    assert len(completed) == 10
    assert 2 <= peak_active <= 4
    # 10 repos * 0.06s sequential = 0.60s; with 4 workers (3 waves) ~0.18s.
    assert elapsed < 0.40


def test_enforce_on_repos_isolates_per_repo_exceptions(monkeypatch):
    """An exception in ensure_enforcement or ensure_command_labels on one repo
    must not abort enforcement for the other repositories in the batch."""
    monkeypatch.delenv("GRUG_ENFORCE_MAX_WORKERS", raising=False)
    monkeypatch.delenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", raising=False)

    lock = threading.Lock()
    enforced: list[str] = []
    labeled: list[str] = []

    def fake_ensure(_token, _owner, repo, _branch, _iid, _rid):
        if repo == "repo-1":
            raise RuntimeError("boom on repo-1")
        with lock:
            enforced.append(repo)
        return "grug_managed"

    def fake_labels(_token, _owner, repo):
        if repo == "repo-2":
            raise httpx.ConnectError("network blip")
        with lock:
            labeled.append(repo)
        return True

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _iid, fn, **_: fn("tok")), \
         patch("enforcement.ensure_enforcement", side_effect=fake_ensure), \
         patch("grug_command_labels.ensure_command_labels", side_effect=fake_labels):
        _enforce_on_repos(77, _repo_list(5))

    assert sorted(enforced) == ["repo-0", "repo-2", "repo-3", "repo-4"]
    assert sorted(labeled) == ["repo-0", "repo-1", "repo-3", "repo-4"]


def test_enforce_on_repos_stops_at_wall_clock_budget_and_logs_warning(monkeypatch, caplog):
    """Once the monotonic wall-clock budget expires, _enforce_on_repos stops
    scheduling new repos, waits boundedly for in-flight workers, and emits
    enforcement_inline_budget_exceeded with accurate counts."""
    monkeypatch.setenv("GRUG_ENFORCE_MAX_WORKERS", "2")
    monkeypatch.setenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", "0.20")

    lock = threading.Lock()
    started: list[str] = []
    finished: list[str] = []

    def slow_ensure(_token, _owner, repo, _branch, _iid, _rid):
        with lock:
            started.append(repo)
        time.sleep(0.08)
        with lock:
            finished.append(repo)
        return "grug_managed"

    caplog.set_level(logging.WARNING, logger="grug.webhook.dispatcher")
    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _iid, fn, **_: fn("tok")), \
         patch("enforcement.ensure_enforcement", side_effect=slow_ensure), \
         patch("grug_command_labels.ensure_command_labels", return_value=True):
        t0 = time.monotonic()
        _enforce_on_repos(505, _repo_list(12))
        elapsed = time.monotonic() - t0

    # Must return near the 0.20s budget rather than running all 12 repos (~0.48s).
    assert elapsed < 0.35
    assert len(started) < 12

    warnings = [r for r in caplog.records if r.getMessage() == "enforcement_inline_budget_exceeded"]
    assert len(warnings) == 1
    record = warnings[0]
    assert record.install_id == 505
    assert record.deferred_count > 0
    assert record.completed_count + record.deferred_count == 12


def test_heal_managed_ruleset_reuses_one_get_ruleset_read():
    """_heal_managed_ruleset shares one initial get_ruleset fetch across
    migrate_check_context, reconcile_persona_contexts, and pin_grug_checks."""
    ruleset = {
        "id": 555,
        "name": GRUG_TPM_RULESET_NAME,
        "rules": [{
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": GRUG_DOR_CHECK_NAME, "integration_id": 424242},
                    {"context": CHECK_ELDER, "integration_id": 424242},
                ],
            },
        }],
    }
    cfg = {"code_reviewer_enabled": True, "code_reviewer_blocking": True}

    with patch("enforcement.detect_enforcement", return_value=EnforcementDetection("grug_managed", 555)), \
         patch("adapters.install_store.get_enforcement_id", return_value=555), \
         patch("adapters.install_store.get_repo_config", return_value=cfg), \
         patch("enforcement._grug_app_id", return_value=424242), \
         patch("enforcement.get_ruleset", return_value=ruleset) as mock_get, \
         patch("enforcement.update_ruleset") as mock_update, \
         patch("observability.emit_enforcement_metric"):
        assert ensure_enforcement("tok", "o", "r", "main", 1, 2) == "grug_managed"

    mock_get.assert_called_once_with("tok", "o", "r", 555)
    mock_update.assert_not_called()


def test_heal_managed_ruleset_propagates_mutations_without_extra_gets():
    """When migrate_check_context and reconcile_persona_contexts update the
    ruleset, pin_grug_checks sees the updated rules without re-fetching."""
    stale_unpinned = {
        "id": 555,
        "name": GRUG_TPM_RULESET_NAME,
        "rules": [{
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": "Grug — Definition of Ready"},
                ],
            },
        }],
    }
    cfg = {"code_reviewer_enabled": True, "code_reviewer_blocking": True}

    with patch("enforcement.detect_enforcement", return_value=EnforcementDetection("grug_managed", 555)), \
         patch("adapters.install_store.get_enforcement_id", return_value=555), \
         patch("adapters.install_store.get_repo_config", return_value=cfg), \
         patch("enforcement._grug_app_id", return_value=424242), \
         patch("enforcement.get_ruleset", return_value=stale_unpinned) as mock_get, \
         patch("enforcement.update_ruleset") as mock_update, \
         patch("observability.emit_enforcement_metric"):
        assert ensure_enforcement("tok", "o", "r", "main", 1, 2) == "grug_managed"

    mock_get.assert_called_once_with("tok", "o", "r", 555)
    final_rules = mock_update.call_args.args[4]
    final_checks = final_rules[0]["parameters"]["required_status_checks"]
    assert final_checks == [
        {"context": GRUG_DOR_CHECK_NAME, "integration_id": 424242},
        {"context": CHECK_ELDER, "integration_id": 424242},
    ]


def test_enforce_on_repos_logs_an_unexpected_error_from_a_worker(monkeypatch, caplog):
    """A bug in one repo's step is caught by no handler inside the worker. It
    must still reach the log, and the other repos must still be handled."""
    monkeypatch.delenv("GRUG_ENFORCE_MAX_WORKERS", raising=False)
    monkeypatch.delenv("GRUG_ENFORCE_INLINE_BUDGET_SECONDS", raising=False)
    labeled: list[str] = []

    def fake_labels(_token, _owner, repo):
        if repo == "repo-1":
            raise KeyError("a bug, not a network fault")
        labeled.append(repo)
        return True

    caplog.set_level(logging.WARNING, logger="grug.webhook.dispatcher")
    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _iid, fn, **_: fn("tok")), \
         patch("enforcement.ensure_enforcement", return_value="grug_managed"), \
         patch("grug_command_labels.ensure_command_labels", side_effect=fake_labels):
        _enforce_on_repos(88, _repo_list(3))

    assert sorted(labeled) == ["repo-0", "repo-2"]
    failed = [r for r in caplog.records if r.getMessage() == "enforcement_repo_failed"]
    assert [(r.install_id, r.repo, r.kind) for r in failed] == [
        (88, "sample-owner/repo-1", "KeyError"),
    ]


def test_heal_managed_ruleset_reads_again_after_a_write_without_an_answer():
    """GitHub may have applied a write whose answer was lost. The next step must
    read the ruleset again, not write from the copy taken before that write."""
    def ruleset(context: str) -> dict:
        return {
            "id": 555,
            "name": GRUG_TPM_RULESET_NAME,
            "rules": [{
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [
                    {"context": context, "integration_id": 424242},
                ]},
            }],
        }

    live = {"now": ruleset("Grug \u2014 Definition of Ready")}
    writes: list[list[dict]] = []

    def write(_token, _owner, _repo, _rid, rules):
        live["now"] = {**live["now"], "rules": rules}
        writes.append(rules)
        if len(writes) == 1:
            raise httpx.ReadTimeout("applied, but the answer was lost")

    cfg = {"code_reviewer_enabled": True, "code_reviewer_blocking": True}
    with patch("enforcement.detect_enforcement", return_value=EnforcementDetection("grug_managed", 555)), \
         patch("adapters.install_store.get_enforcement_id", return_value=555), \
         patch("adapters.install_store.get_repo_config", return_value=cfg), \
         patch("enforcement._grug_app_id", return_value=424242), \
         patch("enforcement.get_ruleset", side_effect=lambda *_: live["now"]) as mock_get, \
         patch("enforcement.update_ruleset", side_effect=write), \
         patch("observability.emit_enforcement_metric"):
        assert ensure_enforcement("tok", "o", "r", "main", 1, 2) == "grug_managed"

    assert mock_get.call_count == 2
    checks = live["now"]["rules"][0]["parameters"]["required_status_checks"]
    assert [c["context"] for c in checks] == [GRUG_DOR_CHECK_NAME, CHECK_ELDER]
