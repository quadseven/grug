"""Regression tests: a check run counts only when this App made it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from unittest.mock import MagicMock

import check_run_reconciler as reconciler
import chief_self_heal
import github_app_auth
import rerun
import review_label
from personas.registry import PersonaSpec


def _iso_ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _elder_spec() -> PersonaSpec:
    return PersonaSpec(
        key="code_reviewer",
        canonical="code_reviewer",
        check_run_name="Grug - Elder",
        enabled_flag="code_reviewer_enabled",
        enabled_default=True,
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module="personas.code_reviewer.webhook_dispatch",
        posts_pr_check_run=True,
    )


def test_reconciler_reads_only_its_own_check_run():
    other_completed = {
        "id": 777,
        "name": "Grug - Elder",
        "status": "completed",
        "conclusion": "success",
        "app": {"slug": "github-actions"},
    }
    missing, present, stuck = reconciler._split_missing_present_stuck(
        [other_completed], [_elder_spec()],
    )
    assert [s.key for s in missing] == ["code_reviewer"]
    assert present == frozenset()
    assert stuck == []


def test_reconciler_does_not_sweep_third_party_in_progress_run_or_overwrite_grug_run():
    grug_stuck = {
        "id": 100,
        "name": "Grug - Elder",
        "status": "in_progress",
        "started_at": _iso_ago(120),
        "app": {"slug": "grug-tribe"},
    }
    other_in_progress = {
        "id": 999,
        "name": "Grug - Elder",
        "status": "in_progress",
        "started_at": _iso_ago(120),
        "app": {"slug": "github-actions"},
    }
    missing, present, stuck = reconciler._split_missing_present_stuck(
        [grug_stuck, other_in_progress], [_elder_spec()],
    )
    assert missing == []
    assert present == frozenset({"code_reviewer"})
    assert [r["id"] for r in stuck] == [100]


def test_rerun_in_progress_guard_reads_only_own_check_runs(monkeypatch):
    other = {
        "id": 888,
        "name": "Grug - Elder",
        "status": "completed",
        "conclusion": "success",
        "app": {"slug": "github-actions"},
    }
    monkeypatch.setattr(github_app_auth, "get_install_token", lambda *a, **k: "tok")
    monkeypatch.setattr(rerun, "list_check_runs_for_ref", lambda *a, **k: [other])

    reason = rerun._elder_check_already_terminal_or_pending(
        install_id=11, owner="o", repo_name="r", head_sha="a" * 40,
    )
    assert reason is None


def test_rerun_in_flight_check_reads_only_own_check_runs(monkeypatch):
    other = {
        "id": 889,
        "name": "Grug - Elder",
        "status": "in_progress",
        "app": {"slug": "github-actions"},
    }
    monkeypatch.setattr(github_app_auth, "get_install_token", lambda *a, **k: "tok")
    monkeypatch.setattr(rerun, "list_check_runs_for_ref", lambda *a, **k: [other])

    assert rerun._elder_run_in_flight(11, "o", "r", "a" * 40) is None


def test_review_label_reads_only_own_check_runs(monkeypatch):
    other_running = {
        "id": 900,
        "name": "Grug - Elder",
        "status": "in_progress",
        "app": {"slug": "github-actions"},
    }
    other_completed = {
        "id": 901,
        "name": "Grug - Elder",
        "status": "completed",
        "conclusion": "success",
        "app": {"slug": "github-actions"},
    }
    assert review_label._elder_state_from_runs([other_running]) == "absent"
    assert review_label._elder_state_from_runs([other_completed]) == "absent"

    monkeypatch.setattr(review_label, "list_check_runs_for_ref", lambda *a, **k: [other_completed])
    assert review_label.elder_check_conclusion(
        token="tok", owner="o", repo="r", head_sha="a" * 40,
    ) == ""


def test_chief_self_heal_reads_only_own_check_runs(monkeypatch):
    pr = {
        "number": 7,
        "updated_at": _iso_ago(20),
        "draft": False,
        "head": {"sha": "a" * 40},
    }
    other_runs = [
        {"name": "Grug - Chief", "status": "completed", "app": {"slug": "github-actions"}},
        {"name": "Grug - Elder", "status": "completed", "app": {"slug": "github-actions"}},
    ]
    monkeypatch.setattr(chief_self_heal, "_list_recent_open_prs", lambda *a, **k: [pr])
    monkeypatch.setattr(chief_self_heal, "list_check_runs_for_ref", lambda *a, **k: other_runs)
    heal_chief = MagicMock()
    enqueue_elder = MagicMock()
    monkeypatch.setattr(chief_self_heal, "_heal_chief", heal_chief)
    monkeypatch.setattr(reconciler, "enqueue_missing_elder_review", enqueue_elder)

    run = chief_self_heal._Run(deadline=time.monotonic() + 60)
    chief_self_heal._heal_repo(
        run, "tok", 11, "o", "r", 123, chief_enabled=True, elder_enabled=True,
    )

    heal_chief.assert_called_once()
    enqueue_elder.assert_called_once()
