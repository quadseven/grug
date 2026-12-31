"""Tests for check_run_reconciler (grug#947).

The idempotency mechanism under test: before dispatching, list the head
SHA's real check-runs and skip every persona already present. Mocks
httpx and the persona registry - no real GitHub calls.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import check_run_reconciler as reconciler
import httpx
import pytest
from personas.registry import PersonaSpec
from review_timing import ELDER_STUCK_MINUTES, MAX_REVIEW_LIFE_S


def _spec(key: str, check_run_name: str) -> PersonaSpec:
    return PersonaSpec(
        key=key,
        canonical=key,
        check_run_name=check_run_name,
        enabled_flag=f"{key}_enabled",
        enabled_default=True,
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module=f"personas.{key}.webhook_dispatch",
        posts_pr_check_run=True,
    )


_CHIEF = _spec("tpm", "Grug - Chief")
_ELDER = _spec("code_reviewer", "Grug - Elder")


@pytest.fixture(autouse=True)
def _first_repo_first(monkeypatch):
    """The start moves on with the clock; these tests name the repos in the store's order."""
    monkeypatch.setattr(reconciler, "_TICK_S", 10**12)


@pytest.fixture(autouse=True)
def _unpaused_elder(monkeypatch):
    monkeypatch.setattr(reconciler, "is_elder_paused", lambda **_: False)
    monkeypatch.setattr(reconciler, "budget_is_low", lambda install_id: False)


def _iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def test_expected_personas_filters_by_enablement_and_event():
    only_pr_event = [_CHIEF, _ELDER]
    with patch.object(reconciler.persona_registry, "REGISTRY", tuple(only_pr_event)), \
         patch(
             "check_run_reconciler.is_persona_enabled",
             side_effect=lambda _iid, _rid, key: key == "tpm",
         ):
        out = reconciler.expected_personas(1, 2)
    assert [spec.key for spec in out] == ["tpm"]


_GUARD = _spec("guard", "Grug - Guard")


def test_expected_personas_with_default_config_returns_only_real_check_posters():
    """Acceptance: with default enablement the expected set is Chief,
    Elder and Guard only - comment-only personas (Teller, Sentinel),
    closed-only personas (Warder, Sentinel) and scheduled personas
    (Pulse) never post a check-run on an open PR, so expecting them
    re-dispatches every open PR on every tick."""
    defaults = {spec.key: spec.enabled_default for spec in reconciler.persona_registry.REGISTRY}
    with patch(
        "check_run_reconciler.is_persona_enabled",
        side_effect=lambda _iid, _rid, key: defaults[key],
    ):
        out = reconciler.expected_personas(1, 2)
    assert [spec.key for spec in out] == ["tpm", "code_reviewer", "guard"]


def test_expected_personas_includes_smasher_when_enabled():
    """Smasher posts a real check-run and acts on synchronize, so it is
    expected once enabled; every other persona stays out even when its
    enablement flag is on."""
    with patch(
        "check_run_reconciler.is_persona_enabled",
        side_effect=lambda _iid, _rid, _key: True,
    ):
        out = reconciler.expected_personas(1, 2)
    assert [spec.key for spec in out] == ["tpm", "code_reviewer", "guard", "smasher"]


def test_expected_personas_excludes_comment_only_and_closed_only_specs():
    """The two non-posting shapes, pinned at the spec level: a persona
    with posts_pr_check_run unset (comment-only, however it is enabled)
    and a persona that only acts on `closed` (so a `synchronize`
    re-dispatch can never make it post on an open PR)."""
    import dataclasses

    comment_only = dataclasses.replace(
        _CHIEF, key="walkthrough", canonical="walkthrough",
        enabled_flag="walkthrough_enabled", posts_pr_check_run=False,
    )
    closed_only = dataclasses.replace(
        _ELDER, key="warder", canonical="warder",
        enabled_flag="warder_enabled", actions=("closed",),
    )
    registry = [_CHIEF, comment_only, closed_only]
    with patch.object(reconciler.persona_registry, "REGISTRY", tuple(registry)), \
         patch("check_run_reconciler.is_persona_enabled", return_value=True):
        out = reconciler.expected_personas(1, 2)
    assert [spec.key for spec in out] == ["tpm"]


def test_reconcile_repo_fully_checked_pr_dispatches_nothing_twice():
    """Acceptance: an open PR whose head already has Chief, Elder and
    Guard runs is fully checked - two consecutive poller ticks dispatch
    nothing and log no check_run_reconcile_dispatched for it."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    runs = [
        {"name": "Grug - Chief", "status": "completed"},
        {"name": "Grug - Elder", "status": "completed"},
        {"name": "Grug - Guard", "status": "completed"},
    ]
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER, _GUARD]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=runs), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch.object(reconciler.log, "info") as mock_log_info, \
         patch("dispatcher.dispatch") as mock_dispatch:
        first = reconciler.reconcile_repo("tok", 1, "o", "r", 2)
        second = reconciler.reconcile_repo("tok", 1, "o", "r", 2)
    assert first == (0, 0)
    assert second == (0, 0)
    mock_dispatch.assert_not_called()
    mock_patch.assert_not_called()
    dispatched_logs = [
        call for call in mock_log_info.call_args_list
        if call.args and call.args[0] == "check_run_reconcile_dispatched"
    ]
    assert dispatched_logs == []


def test_split_missing_present_stuck_separates_missing_from_present():
    """grug#947 acceptance #3/#4 core: a persona whose check-run is
    already on the head SHA lands in `present`, not `missing` - this is
    the mechanism that stops a race with a webhook from double-posting."""
    runs = [{"name": "Grug - Chief", "status": "completed"}, {"name": "Some Other App"}]
    with patch.object(reconciler, "_ALL_CHECK_RUN_NAMES", frozenset({"Grug - Chief", "Grug - Elder"})):
        missing, present, stuck = reconciler._split_missing_present_stuck(runs, [_CHIEF, _ELDER])
    assert [spec.key for spec in missing] == ["code_reviewer"]
    assert present == frozenset({"tpm"})
    assert stuck == []


def test_split_missing_present_stuck_finds_an_old_in_progress_run():
    """grug#887: Elder sat in_progress for 90+ minutes after a mid-review
    503. Past the age bound, it must be flagged for sweeping."""
    runs = [{
        "id": 1, "name": "Grug - Elder", "status": "in_progress",
        "started_at": _iso(minutes_ago=200),
    }]
    with patch.object(reconciler, "_ALL_CHECK_RUN_NAMES", frozenset({"Grug - Elder"})):
        _, _, stuck = reconciler._split_missing_present_stuck(runs, [])
    assert len(stuck) == 1
    assert stuck[0]["id"] == 1


def test_split_missing_present_stuck_leaves_a_fresh_in_progress_run_alone():
    """A review still genuinely working must never be swept - closing it
    would be the false-positive version of the same defect."""
    runs = [{
        "id": 1, "name": "Grug - Elder", "status": "in_progress",
        "started_at": _iso(minutes_ago=5),
    }]
    with patch.object(reconciler, "_ALL_CHECK_RUN_NAMES", frozenset({"Grug - Elder"})):
        _, _, stuck = reconciler._split_missing_present_stuck(runs, [])
    assert stuck == []


def test_split_missing_present_stuck_never_touches_a_third_party_check_run():
    """A same-named-by-coincidence or long-running third-party check-run
    must never be swept - only grug's own registry names are candidates."""
    runs = [{
        "id": 1, "name": "Some Other CI", "status": "in_progress",
        "started_at": _iso(minutes_ago=200),
    }]
    with patch.object(reconciler, "_ALL_CHECK_RUN_NAMES", frozenset({"Grug - Elder"})):
        _, _, stuck = reconciler._split_missing_present_stuck(runs, [])
    assert stuck == []


def test_split_missing_present_stuck_leaves_a_completed_run_alone():
    """Only `status == in_progress` is a candidate - a completed run,
    however old, is not stuck."""
    runs = [{
        "id": 1, "name": "Grug - Elder", "status": "completed",
        "conclusion": "success", "started_at": _iso(minutes_ago=200),
    }]
    with patch.object(reconciler, "_ALL_CHECK_RUN_NAMES", frozenset({"Grug - Elder"})):
        _, _, stuck = reconciler._split_missing_present_stuck(runs, [])
    assert stuck == []


def test_close_stuck_run_patches_by_id_with_an_honest_failure():
    run = {"id": 42, "name": "Grug - Elder", "head_sha": "abc123", "started_at": _iso(90)}
    with patch("check_run_reconciler.patch_check_run") as mock_patch:
        reconciler._close_stuck_run("tok", "o", "r", run)
    mock_patch.assert_called_once()
    args, _ = mock_patch.call_args
    assert args[:4] == ("tok", "o", "r", 42)
    result = args[4]
    assert result.conclusion == "failure"
    assert result.status == "completed"
    assert "recheck" not in result.summary, (
        "/grug recheck is currently dead (grug#945) - never point an "
        "author at a lever that does not work"
    )


def test_reconcile_repo_skips_pr_with_nothing_missing_or_stuck():
    """No dispatch and no sweep when every expected persona already has a
    completed check-run - the common case on every cron tick when nothing
    is broken."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF]), \
         patch("check_run_reconciler.list_check_runs_for_ref",
               return_value=[{"name": "Grug - Chief", "status": "completed"}]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)
    assert (dispatched, swept) == (0, 0)
    mock_dispatch.assert_not_called()
    mock_patch.assert_not_called()


def test_reconcile_repo_queues_missing_elder_on_durable_lane(monkeypatch, caplog):
    """A missing Elder survives the poller exiting, without a failed handoff."""
    monkeypatch.delenv("GRUG_K8S_RUNTIME", raising=False)
    monkeypatch.delenv("GRUG_ELDER_DURABLE_QUEUE", raising=False)
    monkeypatch.setenv("GRUG_ELDER_SETTLE_SECONDS", "120")
    pr = {"number": 5, "head": {"sha": "abc"}, "base": {"sha": "base123"},
          "title": "Review", "body": "Plan"}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref",
               return_value=[{"name": "Grug - Chief", "status": "completed"}]), \
         patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={
             "tpm_enabled": False, "code_reviewer_enabled": True,
             "guard_enabled": False, "smasher_enabled": False,
             "walkthrough_enabled": False,
         }), \
         patch("rerun.enqueue_review") as enqueue, \
         patch("rerun.enqueue_rerun") as recovery_enqueue, \
         patch("async_dispatch.self_recover_review") as recover, \
         patch("async_dispatch.threading.Thread") as thread:
        result = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    enqueue.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=5,
        requested_base_sha="base123", requested_head_sha="abc",
        requested_title="Review", requested_body="Plan", settle_seconds=120,
    )
    assert result == (1, 0)
    recovery_enqueue.assert_not_called()
    recover.assert_not_called()
    thread.assert_not_called()
    assert "elder_enqueue_failed" not in caplog.messages


def test_missing_elder_enqueue_failure_logs_error_and_continues_repo(caplog):
    prs = [
        {"number": 5, "head": {"sha": "abc123456"}, "body": ""},
        {"number": 6, "head": {"sha": "def123456"}, "body": ""},
    ]
    with patch("check_run_reconciler._list_open_pull_requests", return_value=prs), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref",
               return_value=[{"name": "Grug - Chief", "status": "completed"}]), \
         patch("rerun.enqueue_review", side_effect=[RuntimeError("send failed"), None]) as enqueue, \
         patch("dispatcher.dispatch") as dispatch:
        result = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    assert result == (1, 0)
    assert [call.kwargs["pr_number"] for call in enqueue.call_args_list] == [5, 6]
    dispatch.assert_not_called()
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1
    error = errors[0]
    assert error.message == "check_run_missing_elder_enqueue_failed"
    assert (error.installation_id, error.owner, error.repo, error.pr_number) == (1, "o", "r", 5)
    assert error.head_sha == "abc12345"
    assert error.kind == "RuntimeError"
    assert "check_run_reconcile_pr_failed" not in caplog.messages


def test_webhook_elder_keeps_durable_snapshot_queue(monkeypatch):
    """Ordinary webhooks still enqueue their snapshot and quiet window."""
    from dispatcher import dispatch

    monkeypatch.setenv("GRUG_ELDER_DURABLE_QUEUE", "1")
    monkeypatch.setenv("GRUG_ELDER_SETTLE_SECONDS", "120")
    payload = {
        "action": "opened",
        "installation": {"id": 1},
        "repository": {"id": 2, "name": "r", "owner": {"login": "o"}},
        "pull_request": {
            "number": 5, "head": {"sha": "abc"}, "base": {"sha": "base123"},
            "title": "Review", "body": "",
        },
    }
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={
             "tpm_enabled": False, "code_reviewer_enabled": True,
             "guard_enabled": False, "smasher_enabled": False,
             "walkthrough_enabled": False,
         }), \
         patch("rerun.enqueue_review") as enqueue, \
         patch("rerun.enqueue_rerun") as recovery_enqueue, \
         patch("async_dispatch.self_recover_review") as recover, \
         patch("async_dispatch.threading.Thread") as thread:
        result = dispatch("pull_request", payload, delivery_id="webhook-delivery")

    enqueue.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=5,
        requested_base_sha="base123", requested_head_sha="abc",
        requested_title="Review", requested_body="", settle_seconds=120,
    )
    assert result["personas"] == [{"persona": "code_reviewer", "result": "queued"}]
    recovery_enqueue.assert_not_called()
    recover.assert_not_called()
    thread.assert_not_called()


def test_reconcile_repo_dispatches_only_for_the_missing_persona():
    """Missing Chief uses inline dispatch skipping present/durable personas,
    while missing Elder and Guard ride their durable SQS lanes."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER, _GUARD]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[]), \
         patch("rerun.enqueue_review") as enqueue_review, \
         patch("rerun.enqueue_rerun") as enqueue_rerun, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    assert (dispatched, swept) == (1, 0)
    mock_dispatch.assert_called_once()
    args, kwargs = mock_dispatch.call_args
    assert args[0] == "pull_request"
    assert args[1]["pull_request"]["head"]["sha"] == "abc"
    assert args[1]["action"] == "synchronize"
    assert kwargs["skip_personas"] == frozenset({"code_reviewer", "guard"})
    enqueue_review.assert_called_once()
    assert enqueue_review.call_args.kwargs["requested_head_sha"] == "abc"
    enqueue_rerun.assert_called_once_with(
        install_id=1,
        repo="o/r",
        pr_number=5,
        persona="guard",
        dedup_key="missing:guard:abc",
    )


def test_reconcile_repo_sweeps_a_stuck_run_and_requeues_it_with_the_missing():
    """A persona can be simultaneously STUCK (sweep it) while another is
    fully absent (dispatch for that one) - the two halves of one pass.

    grug#1275 supersedes the #947 no-retry rule for Elder/Chief: the
    swept Elder is re-queued on the durable rerun lane while the missing
    Chief still gets its inline dispatch. The loop risk #947 cited is
    bounded structurally: the sweep completes the orphaned run (it can
    never be flagged stuck again) and the re-queued review starts a new
    run with a fresh deadline."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 9, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso(200)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    assert (dispatched, swept) == (1, 1)
    mock_patch.assert_called_once()
    mock_enqueue.assert_called_once_with(
        install_id=1, repo="o/r", pr_number=5, persona="elder",
        dedup_key="restart-recovery:9",
    )
    mock_dispatch.assert_called_once()
    _, kwargs = mock_dispatch.call_args
    assert kwargs["skip_personas"] == frozenset({"code_reviewer"}), (
        "Elder rides the rerun lane - the inline dispatch is for the "
        "missing Chief only"
    )
    assert kwargs["delivery_id"] == "reconcile:o/r:abc"


def test_reconcile_repo_sweeps_a_stuck_run_and_still_skips_it_as_present():
    """A persona can be simultaneously STUCK (sweep it) while another is
    fully absent (dispatch for that one) - the two halves of one pass.

    Deliberate: a swept persona outside Elder/Chief is NOT re-dispatched
    in the same cycle (grug#1275 re-queues only those two). `present`
    means "a check-run with this name exists", regardless of its status -
    a closed-by-sweep failure is a real, visible verdict the author can
    act on (push a new commit), not a silence the reconciler needs to
    paper over."""
    guard = _spec("guard", "Grug - Guard")
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 9, "name": "Grug - Guard", "status": "in_progress", "started_at": _iso(200)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, guard]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    assert swept == 1
    mock_patch.assert_called_once()
    assert dispatched == 1, "tpm is fully absent and must still be dispatched"
    _, kwargs = mock_dispatch.call_args
    assert kwargs["skip_personas"] == frozenset({"guard"}), (
        "guard already has a check-run (now being swept) - it "
        "counts as present and must not also be dispatched"
    )


def test_reconcile_repo_one_pr_failure_does_not_abort_the_rest():
    good_pr = {"number": 1, "head": {"sha": "aaa"}, "body": ""}
    bad_pr = {"number": 2, "head": {"sha": "bbb"}, "body": ""}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[bad_pr, good_pr]), \
         patch(
             "check_run_reconciler.list_check_runs_for_ref",
             side_effect=[RuntimeError("boom"), []],
         ), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF]), \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)

    assert dispatched == 1, "the good PR must still be reconciled despite the bad one erroring"
    mock_dispatch.assert_called_once()


def test_reconcile_installs_skips_installs_with_no_opted_in_repos():
    with patch("check_run_reconciler.list_check_run_reconcile_repos", return_value=[]), \
         patch("check_run_reconciler.with_install_token_retry") as mock_retry:
        total, failed = reconciler.reconcile_installs([1, 2])
    assert (total, failed) == (0, 0)
    mock_retry.assert_not_called()


def test_reconcile_installs_yields_to_reviews_when_budget_is_low(monkeypatch):
    """Each tick lists every open PR and reads every head's check-runs, about
    300 charged calls on a busy installation. Below the non-urgent share of
    the hourly budget that spend starved the reviews it exists to repair."""
    monkeypatch.setattr(reconciler, "budget_is_low", lambda install_id: install_id == 1)
    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 9, "full_name": "o/r"}]) as mock_repos, \
         patch("check_run_reconciler.with_install_token_retry", return_value=(2, 1)):
        total, failed = reconciler.reconcile_installs([1, 2])
    assert (total, failed) == (3, 0)
    mock_repos.assert_called_once_with(2)


def test_reconcile_installs_sums_dispatched_and_swept_across_repos():
    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 9, "full_name": "o/r"}]), \
         patch("check_run_reconciler.with_install_token_retry", return_value=(2, 1)):
        total, failed = reconciler.reconcile_installs([1])
    assert (total, failed) == (3, 0)


def test_reconcile_installs_leaves_out_repos_taken_off_on_purpose(monkeypatch):
    """A deleted repo keeps its row in the store. Asking GitHub for it is a 404
    in every tick, which counted the whole installation as failed (#1462)."""
    monkeypatch.setenv("GRUG_REPOS_OFF_ON_PURPOSE", "9, 11")
    rows = [{"id": 9, "full_name": "o/gone"}, {"id": 10, "full_name": "o/r"}]
    with patch("check_run_reconciler.list_check_run_reconcile_repos", return_value=rows), \
         patch("check_run_reconciler._call_reconcile_repo", return_value=(2, 1)) as mock_repo, \
         patch("check_run_reconciler.with_install_token_retry",
               side_effect=lambda _iid, call: call("tok")):
        total, failed = reconciler.reconcile_installs([1])
    assert [c.args[3] for c in mock_repo.call_args_list] == ["r"]
    assert (total, failed) == (3, 0)


def test_reconcile_installs_still_fails_on_a_404_of_a_repo_not_named_there(monkeypatch):
    """The setting names repos one by one: any other repo that is gone stays loud."""
    monkeypatch.setenv("GRUG_REPOS_OFF_ON_PURPOSE", "9")
    gone = httpx.HTTPStatusError(
        "404", request=httpx.Request("GET", "https://api.github.com"),
        response=httpx.Response(404),
    )
    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 10, "full_name": "o/r"}]), \
         patch("check_run_reconciler.with_install_token_retry", side_effect=gone):
        assert reconciler.reconcile_installs([1]) == (0, 1)


def test_reconcile_installs_one_install_failure_does_not_abort_the_cron():
    with patch(
        "check_run_reconciler.list_check_run_reconcile_repos",
        side_effect=[RuntimeError("boom"), [{"id": 9, "full_name": "o/r"}]],
    ), patch("check_run_reconciler.with_install_token_retry", return_value=(1, 0)):
        total, failed = reconciler.reconcile_installs([1, 2])
    assert total == 1
    assert failed == 1


def test_reconcile_installs_emits_dense_stuck_count_metric_when_nothing_stuck():
    """grug#948: the stuck-check-run alert signal must be DENSE - a clean
    pass (nothing swept) still emits 0.0, not silence, so a healthy
    stretch is distinguishable from no data at all."""
    import observability  # type: ignore

    emitted: list[tuple[str, float]] = []
    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 9, "full_name": "o/r"}]), \
         patch("check_run_reconciler.with_install_token_retry", return_value=(1, 0)), \
         patch.object(observability, "emit_gauge",
                      lambda metric, value, **_kw: emitted.append((metric, value))):
        reconciler.reconcile_installs([1])
    assert emitted == [("grug.check_run.stuck_count", 0.0)]


def test_reconcile_installs_emits_stuck_count_metric_summed_across_repos():
    """The metric feeds the same detection `reconcile_repo` already does
    (never a second implementation of it) - it just sums what came back."""
    import observability  # type: ignore

    emitted: list[tuple[str, float]] = []
    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 9, "full_name": "o/r"}, {"id": 10, "full_name": "o/r2"}]), \
         patch("check_run_reconciler.with_install_token_retry", side_effect=[(0, 2), (1, 1)]), \
         patch.object(observability, "emit_gauge",
                      lambda metric, value, **_kw: emitted.append((metric, value))):
        reconciler.reconcile_installs([1])
    assert emitted == [("grug.check_run.stuck_count", 3.0)]


def test_reconcile_repo_requeues_a_stuck_elder_once_after_sweeping_it():
    """grug#1275: a stuck Elder run past the review deadline is swept AND
    re-queued exactly once in the same pass, on the durable rerun lane (the
    `/grug improve` path, run by the consumers - not a thread inside the
    poller CronJob). The SQS dedup key is the orphaned run's id. No PR
    comment is posted, and the swept run says a fresh review is coming."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 9, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso(200)}
    chief_run = {"name": "Grug - Chief", "status": "completed"}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run, chief_run]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)
    assert (dispatched, swept) == (1, 1)
    mock_patch.assert_called_once()
    result = mock_patch.call_args.args[4]
    assert result.conclusion == "failure"
    assert "re-queued a fresh review" in result.summary
    mock_enqueue.assert_called_once()
    assert mock_enqueue.call_args.kwargs["persona"] == "elder"
    assert mock_enqueue.call_args.kwargs["dedup_key"] == "restart-recovery:9"
    mock_dispatch.assert_not_called()


def test_reconcile_repo_requeues_a_stuck_chief_inline_keyed_by_its_run():
    """grug#1275: Chief has no rerun lane, so a stuck Chief is re-queued
    through the inline dispatch - not skipped as present - under a delivery
    id keyed by the orphaned run, never the per-head reconcile key."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 21, "name": "Grug - Chief", "status": "in_progress", "started_at": _iso(200)}
    elder_run = {"name": "Grug - Elder", "status": "completed"}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run, elder_run]), \
         patch("check_run_reconciler.patch_check_run"), \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        assert reconciler.reconcile_repo("tok", 1, "o", "r", 2) == (1, 1)
    mock_enqueue.assert_not_called()
    mock_dispatch.assert_called_once()
    _, kwargs = mock_dispatch.call_args
    assert kwargs["skip_personas"] == frozenset({"code_reviewer"})
    assert kwargs["delivery_id"] == "restart-recovery:o/r:21"


def test_reconcile_repo_a_failed_elder_requeue_still_sweeps_honestly():
    """A rerun-queue send failure must not abort the pass or leave the run
    hanging: the run is still swept, but as a plain failure that asks for a
    push - it never promises a re-review that was not queued."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 9, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso(200)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun", side_effect=RuntimeError("no queue")), \
         patch("dispatcher.dispatch") as mock_dispatch:
        assert reconciler.reconcile_repo("tok", 1, "o", "r", 2) == (0, 1)
    mock_patch.assert_called_once()
    summary = mock_patch.call_args.args[4].summary
    assert "Push a new commit" in summary
    assert "re-queued" not in summary
    mock_dispatch.assert_not_called()


def test_reconcile_repo_does_not_requeue_a_stuck_non_elder_chief_run():
    """grug#1275 scope: only Elder/Chief stuck runs are re-queued. Any
    other persona's stuck run is still swept to a failure, not retried."""
    guard = _spec("guard", "Grug - Guard")
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    stuck_run = {"id": 11, "name": "Grug - Guard", "status": "in_progress", "started_at": _iso(200)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[guard]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[stuck_run]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler.reconcile_repo("tok", 1, "o", "r", 2)
    assert (dispatched, swept) == (0, 1)
    assert "Push a new commit" in mock_patch.call_args.args[4].summary
    mock_dispatch.assert_not_called()
    mock_enqueue.assert_not_called()


def test_restart_recovery_flow_requeues_once_and_then_leaves_the_new_run_alone():
    """grug#1275 acceptance drill, at the poller seam: a review was started
    (in_progress Elder run), the consumers rolled mid-review and the run
    was orphaned past its deadline. Pass 1 sweeps it and re-queues once;
    pass 2 sees the swept run completed and the re-queued review's FRESH
    in_progress run - and does nothing. The PR gets its Elder conclusion
    from the re-queued run with no manual command and no second requeue."""
    pr = {"number": 5, "head": {"sha": "abc"}, "body": ""}
    orphaned = {"id": 9, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso(200)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[orphaned]), \
         patch("check_run_reconciler.patch_check_run"), \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        assert reconciler.reconcile_repo("tok", 1, "o", "r", 2) == (1, 1)
    assert mock_enqueue.call_count == 1
    mock_dispatch.assert_not_called()

    swept = {"id": 9, "name": "Grug - Elder", "status": "completed", "conclusion": "failure", "started_at": _iso(200)}
    fresh = {"id": 10, "name": "Grug - Elder", "status": "in_progress", "started_at": _iso(1)}
    with patch("check_run_reconciler._list_open_pull_requests", return_value=[pr]), \
         patch("check_run_reconciler.expected_personas", return_value=[_ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[swept, fresh]), \
         patch("check_run_reconciler.patch_check_run") as mock_patch2, \
         patch("rerun.enqueue_rerun") as mock_enqueue2, \
         patch("dispatcher.dispatch") as mock_dispatch2:
        assert reconciler.reconcile_repo("tok", 1, "o", "r", 2) == (0, 0)
    mock_enqueue2.assert_not_called()
    mock_dispatch2.assert_not_called()
    mock_patch2.assert_not_called()


# --- grug#1872: a NEUTRAL Elder left over from before the repo went blocking ---


def _neutral_elder(run_id: int = 31) -> dict:
    return {
        "id": run_id, "name": "Grug - Elder", "status": "completed",
        "conclusion": "neutral", "started_at": _iso(600),
    }


class _ClaimStore:
    """In-memory stand-in for the per-head stale-neutral claim."""

    def __init__(self) -> None:
        self.held: set[tuple[int, str, str]] = set()

    def claim(self, install_id: int, repo: str, head_sha: str) -> bool:
        key = (install_id, repo, head_sha)
        if key in self.held:
            return False
        self.held.add(key)
        return True

    def release(self, install_id: int, repo: str, head_sha: str) -> None:
        self.held.discard((install_id, repo, head_sha))


def _stale_pass(runs, *, blocking, claims, budget=None, prs=None, expected=None):
    """One reconcile_repo pass with the store, queue and dispatch mocked."""
    prs = prs or [{"number": 5, "head": {"sha": "abc"}, "body": ""}]
    cfg = (
        {"side_effect": blocking} if isinstance(blocking, Exception)
        else {"return_value": {"code_reviewer_blocking": blocking}}
    )
    with patch("check_run_reconciler._list_open_pull_requests", return_value=prs), \
         patch("check_run_reconciler.expected_personas",
               return_value=expected if expected is not None else [_CHIEF, _ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=runs), \
         patch("check_run_reconciler.get_repo_config", **cfg) as mock_cfg, \
         patch("check_run_reconciler.claim_stale_neutral_requeue", side_effect=claims.claim), \
         patch("check_run_reconciler.release_stale_neutral_requeue", side_effect=claims.release), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        result = reconciler.reconcile_repo("tok", 1, "o", "r", 2, stale_budget=budget)
    return result, mock_enqueue, mock_dispatch, mock_patch, mock_cfg


_CHIEF_DONE = {"name": "Grug - Chief", "status": "completed"}


def test_stale_neutral_elder_on_a_blocking_repo_is_requeued_once_with_no_comment():
    """Acceptance 1: head carries a completed NEUTRAL Elder from advisory
    mode and the repo is now blocking. One pass re-queues Elder once on
    the rerun lane, keyed by the stale run's id, posts nothing to the PR
    and dispatches nothing inline; a second pass does nothing."""
    claims = _ClaimStore()
    runs = [_neutral_elder(31), _CHIEF_DONE]
    result, enqueue, dispatch, patch_run, _ = _stale_pass(runs, blocking=True, claims=claims)
    assert result == (1, 0)
    enqueue.assert_called_once()
    assert enqueue.call_args.kwargs["persona"] == "elder"
    assert enqueue.call_args.kwargs["pr_number"] == 5
    assert enqueue.call_args.kwargs["repo"] == "o/r"
    assert enqueue.call_args.kwargs["dedup_key"] == "stale-neutral:31"
    dispatch.assert_not_called()
    patch_run.assert_not_called()

    result2, enqueue2, dispatch2, patch2, _ = _stale_pass(runs, blocking=True, claims=claims)
    assert result2 == (0, 0)
    enqueue2.assert_not_called()
    dispatch2.assert_not_called()
    patch2.assert_not_called()


def test_neutral_elder_on_an_advisory_repo_is_left_alone():
    """Acceptance 2: in advisory mode NEUTRAL is Elder's normal verdict."""
    claims = _ClaimStore()
    result, enqueue, dispatch, _, _ = _stale_pass(
        [_neutral_elder(), _CHIEF_DONE], blocking=False, claims=claims,
    )
    assert result == (0, 0)
    enqueue.assert_not_called()
    dispatch.assert_not_called()
    assert claims.held == set()


def test_unreadable_elder_mode_requeues_nothing():
    """A config-store error is not proof the repo is blocking."""
    claims = _ClaimStore()
    result, enqueue, _, _, _ = _stale_pass(
        [_neutral_elder(), _CHIEF_DONE], blocking=RuntimeError("db down"), claims=claims,
    )
    assert result == (0, 0)
    enqueue.assert_not_called()
    assert claims.held == set()


def test_a_neutral_from_blocking_mode_elder_is_not_requeued_in_a_loop():
    """Acceptance 3: the re-queued review runs in blocking mode and may
    itself conclude NEUTRAL on purpose (a skip). That run has a new id, so
    a key on the run id alone would re-queue it every tick. The claim is
    held per head, so the same head is re-queued at most once."""
    claims = _ClaimStore()
    result, enqueue, _, _, _ = _stale_pass([_neutral_elder(31), _CHIEF_DONE], blocking=True, claims=claims)
    assert result == (1, 0)
    assert enqueue.call_count == 1

    for later_run_id in (32, 33):
        result, enqueue, dispatch, _, _ = _stale_pass(
            [_neutral_elder(later_run_id), _CHIEF_DONE], blocking=True, claims=claims,
        )
        assert result == (0, 0)
        enqueue.assert_not_called()
        dispatch.assert_not_called()

    # A new push is a new head: it gets its own single chance.
    pushed = [{"number": 5, "head": {"sha": "def"}, "body": ""}]
    result, enqueue, _, _, _ = _stale_pass(
        [_neutral_elder(40), _CHIEF_DONE], blocking=True, claims=claims, prs=pushed,
    )
    assert result == (1, 0)
    assert enqueue.call_args.kwargs["dedup_key"] == "stale-neutral:40"


def test_elder_success_or_failure_on_a_blocking_repo_is_not_requeued():
    claims = _ClaimStore()
    for conclusion in ("success", "failure"):
        run = {**_neutral_elder(), "conclusion": conclusion}
        result, enqueue, _, _, cfg = _stale_pass([run, _CHIEF_DONE], blocking=True, claims=claims)
        assert result == (0, 0)
        enqueue.assert_not_called()
        cfg.assert_not_called()  # the mode is read only when a NEUTRAL is seen


def test_stale_neutral_requeues_are_bounded_per_tick_and_logged():
    """Acceptance 4: a mode switch on a repo with many open PRs drains a
    bounded number per tick. PRs past the budget are not claimed, so a
    later tick still re-queues them."""
    claims = _ClaimStore()
    prs = [{"number": n, "head": {"sha": f"sha{n}"}, "body": ""} for n in range(1, 6)]
    budget = reconciler.StaleNeutralBudget(limit=2)
    with patch.object(reconciler.log, "info") as mock_info:
        result, enqueue, _, _, cfg = _stale_pass(
            [_neutral_elder(), _CHIEF_DONE], blocking=True, claims=claims, budget=budget, prs=prs,
        )
    assert result == (2, 0)
    assert enqueue.call_count == 2
    assert cfg.call_count == 1  # the mode is read once per repo pass
    assert (budget.requeued, budget.deferred) == (2, 3)
    assert len(claims.held) == 2
    events = [c.args[0] for c in mock_info.call_args_list]
    assert events.count("check_run_stale_neutral_requeued") == 2

    next_tick = reconciler.StaleNeutralBudget(limit=2)
    result, _, _, _, _ = _stale_pass(
        [_neutral_elder(), _CHIEF_DONE], blocking=True, claims=claims, budget=next_tick, prs=prs,
    )
    assert result == (2, 0)
    assert len(claims.held) == 4


def test_a_failed_stale_neutral_send_releases_the_claim_for_the_next_tick():
    claims = _ClaimStore()
    with patch("check_run_reconciler._list_open_pull_requests",
               return_value=[{"number": 5, "head": {"sha": "abc"}, "body": ""}]), \
         patch("check_run_reconciler.expected_personas", return_value=[_ELDER]), \
         patch("check_run_reconciler.list_check_runs_for_ref", return_value=[_neutral_elder()]), \
         patch("check_run_reconciler.get_repo_config", return_value={"code_reviewer_blocking": True}), \
         patch("check_run_reconciler.claim_stale_neutral_requeue", side_effect=claims.claim), \
         patch("check_run_reconciler.release_stale_neutral_requeue", side_effect=claims.release), \
         patch("rerun.enqueue_rerun", side_effect=RuntimeError("no queue")), \
         patch.object(reconciler.log, "error") as mock_error:
        assert reconciler.reconcile_repo("tok", 1, "o", "r", 2) == (0, 0)
    assert claims.held == set()
    assert mock_error.call_args.args[0] == "check_run_stale_neutral_requeue_failed"


def test_stale_neutral_is_ignored_when_elder_is_disabled():
    claims = _ClaimStore()
    result, enqueue, _, _, _ = _stale_pass(
        [_neutral_elder(), _CHIEF_DONE], blocking=True, claims=claims, expected=[_CHIEF],
    )
    assert result == (0, 0)
    enqueue.assert_not_called()


def test_reconcile_installs_shares_one_stale_neutral_budget_and_logs_it():
    budgets: list = []

    def fake_reconcile_repo(token, iid, owner, repo, repo_id, *, stale_budget=None):
        budgets.append(stale_budget)
        return (0, 0)

    with patch("check_run_reconciler.list_check_run_reconcile_repos",
               return_value=[{"id": 9, "full_name": "o/r"}, {"id": 10, "full_name": "o/r2"}]), \
         patch("check_run_reconciler.with_install_token_retry",
               side_effect=lambda iid, fn: fn("tok")), \
         patch("check_run_reconciler.reconcile_repo", side_effect=fake_reconcile_repo), \
         patch.object(reconciler.log, "info") as mock_info:
        reconciler.reconcile_installs([1, 2])
    assert len(budgets) == 4
    assert all(b is budgets[0] for b in budgets)
    assert budgets[0].limit == reconciler._STALE_NEUTRAL_REQUEUE_MAX_PER_TICK
    events = [c.args[0] for c in mock_info.call_args_list]
    assert "check_run_stale_neutral_tick" in events


def test_reconcile_pr_enqueues_missing_guard_and_smasher_on_rerun_lane(monkeypatch):
    """Missing Guard and Smasher checks must be enqueued directly onto the
    durable rerun lane with deterministic dedup_keys (`missing:<persona>:<sha>`)
    and never routed through dispatcher.dispatch into local threads."""
    smasher = _spec("smasher", "Grug - Smasher")
    pr = {"number": 12, "head": {"sha": "head999"}, "body": ""}
    runs = [
        {"name": "Grug - Chief", "status": "completed"},
        {"name": "Grug - Elder", "status": "completed"},
    ]
    with patch(
        "check_run_reconciler.expected_personas",
        return_value=[_CHIEF, _ELDER, _GUARD, smasher],
    ), patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler._reconcile_pr(
            "tok", 1, "o", "r", 2, pr, lambda: False,
            reconciler.StaleNeutralBudget(10), runs,
        )

    assert (dispatched, swept) == (1, 0)
    mock_dispatch.assert_not_called()
    assert mock_enqueue.call_count == 2
    assert [call.kwargs for call in mock_enqueue.call_args_list] == [
        {
            "install_id": 1,
            "repo": "o/r",
            "pr_number": 12,
            "persona": "guard",
            "dedup_key": "missing:guard:head999",
        },
        {
            "install_id": 1,
            "repo": "o/r",
            "pr_number": 12,
            "persona": "smasher",
            "dedup_key": "missing:smasher:head999",
        },
    ]


def test_reconcile_pr_sweeps_and_requeues_stuck_teller_run(monkeypatch):
    """A stuck Grug - Teller run (in_progress past 60 min) is swept with
    requeued=True wording and re-queued onto the durable rerun lane as
    persona='walkthrough', even though Teller stays out of expected_personas."""
    pr = {"number": 15, "head": {"sha": "tellerhead"}, "body": ""}
    stuck_teller = {
        "id": 77,
        "name": "Grug - Teller",
        "head_sha": "tellerhead",
        "status": "in_progress",
        "started_at": _iso(minutes_ago=75),
    }
    runs = [
        {"name": "Grug - Chief", "status": "completed"},
        {"name": "Grug - Elder", "status": "completed"},
        stuck_teller,
    ]
    with patch("check_run_reconciler.expected_personas", return_value=[_CHIEF, _ELDER]), \
         patch(
             "check_run_reconciler.is_persona_enabled",
             side_effect=lambda _iid, _rid, key: key == "walkthrough",
         ), \
         patch("check_run_reconciler.patch_check_run") as mock_patch, \
         patch("rerun.enqueue_rerun") as mock_enqueue, \
         patch("dispatcher.dispatch") as mock_dispatch:
        dispatched, swept = reconciler._reconcile_pr(
            "tok", 1, "o", "r", 2, pr, lambda: False,
            reconciler.StaleNeutralBudget(10), runs,
        )

    assert (dispatched, swept) == (1, 1)
    mock_dispatch.assert_not_called()
    mock_enqueue.assert_called_once_with(
        install_id=1,
        repo="o/r",
        pr_number=15,
        persona="walkthrough",
        dedup_key="restart-recovery:77",
    )
    mock_patch.assert_called_once()
    result = mock_patch.call_args.args[4]
    assert result.conclusion == "failure"
    assert "re-queued a fresh review" in result.summary


def _listing(status, *ids):
    import httpx

    return httpx.Response(
        status, request=httpx.Request("GET", "https://api.github.com/repos/o/old/pulls"),
        headers={"Location": "https://example.invalid/untrusted"},
        json=[{"base": {"repo": {"id": rid}}, "head": {"sha": "abc"}, "number": i}
              for i, rid in enumerate(ids, 1)],
    )


def test_rename_uses_installed_id_and_current_name():
    with patch("httpx.get", side_effect=[_listing(301), _listing(200, 9)]) as get, \
         patch("github_rest.paginate_all", return_value=[
             {"id": 8, "full_name": "o/old"}, {"id": 9, "full_name": "o/new"},
         ]) as lookup, patch.object(reconciler, "list_check_runs_for_ref", return_value=[]), \
         patch.object(reconciler, "refresh_repo_name", return_value=True), \
         patch.object(reconciler, "_reconcile_pr", return_value=(1, 0)) as dispatch:
        assert reconciler.reconcile_repo("tok", 1, "o", "old", 9) == (1, 0)
    assert [call.args[0] for call in get.call_args_list] == [
        "https://api.github.com/repos/o/old/pulls", "https://api.github.com/repos/o/new/pulls",
    ]
    assert lookup.call_args.args[1] == "https://api.github.com/installation/repositories"
    assert dispatch.call_args.args[2:5] == ("o", "new", 9)


@pytest.mark.parametrize("ids", [[], [8], [9, 8]])
def test_unverified_rename_never_dispatches(ids):
    with patch("httpx.get", side_effect=[_listing(301), _listing(200, *ids)]) as get, \
         patch("github_rest.paginate_all", return_value=[
             {"id": 9 if ids else 8, "full_name": "o/new"},
         ]), patch.object(reconciler, "_reconcile_pr") as dispatch, pytest.raises(ValueError):
        reconciler.reconcile_repo("tok", 1, "o", "old", 9)
    assert get.call_count == (2 if ids else 1)
    dispatch.assert_not_called()


def test_refresh_verified_repo_name():
    """#2250: only a rename proven by installation membership for the
    numeric ID *and* a pulls listing whose bases match that ID is stored.
    Missing membership and a reused name (base-ID mismatch) write nothing."""
    with patch("httpx.get", side_effect=[_listing(301), _listing(200, 9)]), \
         patch("github_rest.paginate_all", return_value=[
             {"id": 8, "full_name": "o/old"}, {"id": 9, "full_name": "o/new"},
         ]), patch.object(reconciler, "list_check_runs_for_ref", return_value=[]), \
         patch.object(reconciler, "refresh_repo_name", return_value=True) as refresh, \
         patch.object(reconciler, "_reconcile_pr", return_value=(1, 0)):
        assert reconciler.reconcile_repo("tok", 1, "o", "old", 9) == (1, 0)
    refresh.assert_called_once_with(1, 9, "o/old", "o/new")

    # An idle renamed repository has no open PRs; membership is the
    # positive identity proof, so it still stops rediscovering.
    with patch("httpx.get", side_effect=[_listing(301), _listing(200)]), \
         patch("github_rest.paginate_all", return_value=[
             {"id": 9, "full_name": "o/new"},
         ]), patch.object(reconciler, "refresh_repo_name", return_value=True) as refresh:
        assert reconciler.reconcile_repo("tok", 1, "o", "old", 9) == (0, 0)
    refresh.assert_called_once_with(1, 9, "o/old", "o/new")

    # The former slug reused by another repository answers 200, not 301;
    # the base-ID check rejects it and nothing is stored.
    with patch("httpx.get", side_effect=[_listing(200, 8)]), \
         patch.object(reconciler, "refresh_repo_name") as refresh, \
         pytest.raises(ValueError):
        reconciler.reconcile_repo("tok", 1, "o", "old", 9)
    refresh.assert_not_called()

    for installed, listing in (
        ([{"id": 8, "full_name": "o/new"}], [_listing(301)]),
        ([{"id": 9, "full_name": "o/new"}], [_listing(301), _listing(200, 8)]),
    ):
        with patch("httpx.get", side_effect=listing), \
             patch("github_rest.paginate_all", return_value=installed), \
             patch.object(reconciler, "refresh_repo_name") as refresh, \
             pytest.raises(ValueError):
            reconciler.reconcile_repo("tok", 1, "o", "old", 9)
        refresh.assert_not_called()


def test_repeated_recovery_after_rename(caplog):
    """#2250: the pass after a verified rename reads the stored new
    name, so installation discovery runs once; a failed write is logged
    and the unrelated repository in the same installation still runs."""
    rows = [{"id": 9, "full_name": "o/old"}, {"id": 10, "full_name": "o/other"}]
    urls = []

    def get(url, **_kw):
        urls.append(url)
        if url.endswith("/o/old/pulls"):
            return _listing(301)
        return _listing(200, 9 if url.endswith("/o/new/pulls") else 10)

    def store_name(_iid, _repo_id, _stale, full_name):
        rows[0]["full_name"] = full_name  # only repo 9 is renamed here
        return True

    with patch("httpx.get", side_effect=get), \
         patch("github_rest.paginate_all", return_value=[
             {"id": 9, "full_name": "o/new"},
         ]) as lookup, \
         patch.object(reconciler, "list_check_run_reconcile_repos",
                      side_effect=lambda _iid: [dict(row) for row in rows]), \
         patch.object(reconciler, "with_install_token_retry",
                      side_effect=lambda _iid, fn: fn("tok")), \
         patch.object(reconciler, "list_check_runs_for_ref", return_value=[]), \
         patch.object(reconciler, "refresh_repo_name", side_effect=store_name), \
         patch.object(reconciler, "_reconcile_pr", return_value=(0, 0)), \
         patch.object(reconciler, "_emit_stuck_check_run_metric"):
        assert reconciler.reconcile_installs([1]) == (0, 0)
        urls.clear()
        assert reconciler.reconcile_installs([1]) == (0, 0)
    lookup.assert_called_once()
    assert urls == [
        "https://api.github.com/repos/o/new/pulls",
        "https://api.github.com/repos/o/other/pulls",
    ]

    rows[0]["full_name"] = "o/old"
    urls.clear()
    with patch("httpx.get", side_effect=get), \
         patch("github_rest.paginate_all", return_value=[
             {"id": 9, "full_name": "o/new"},
         ]), \
         patch.object(reconciler, "list_check_run_reconcile_repos",
                      side_effect=lambda _iid: [dict(row) for row in rows]), \
         patch.object(reconciler, "with_install_token_retry",
                      side_effect=lambda _iid, fn: fn("tok")), \
         patch.object(reconciler, "list_check_runs_for_ref", return_value=[]), \
         patch.object(reconciler, "refresh_repo_name",
                      side_effect=RuntimeError("store down")), \
         patch.object(reconciler, "_reconcile_pr", return_value=(0, 0)) as dispatch, \
         patch.object(reconciler, "_emit_stuck_check_run_metric"):
        assert reconciler.reconcile_installs([1]) == (0, 0)
    assert urls[-1] == "https://api.github.com/repos/o/other/pulls"
    assert dispatch.call_count == 2
    assert [r.repo_id for r in caplog.records
            if r.msg == "check_run_reconcile_repo_name_refresh_failed"] == [9]


def test_partial_install_retains_sweeps_and_continues(caplog):
    repos = [{"id": i, "full_name": f"o/r{i}"} for i in range(4)]
    with patch.object(reconciler, "list_check_run_reconcile_repos", return_value=repos), \
         patch.object(reconciler, "with_install_token_retry", side_effect=lambda iid, fn: fn("tok")), \
         patch.object(reconciler, "reconcile_repo", side_effect=[
             (1, 2), ValueError("missing"), _status_error(404), (3, 4),
         ]) as run, patch.object(reconciler, "_emit_stuck_check_run_metric") as gauge:
        assert reconciler.reconcile_installs([1]) == (10, 1)
    assert [c.args[4] for c in run.call_args_list] == [0, 1, 2, 3]
    gauge.assert_called_once_with(6)
    assert [r.repo_id for r in caplog.records if r.msg == "check_run_reconcile_repo_failed"] == [1, 2]


def _status_error(status, message=None):
    import httpx

    messages = {401: "Bad credentials", 403: "API rate limit exceeded",
                404: "Not Found", 429: "You have exceeded a secondary rate limit"}
    response = httpx.Response(
        status, request=httpx.Request("GET", "https://api.github.com/repos/o/r/pulls"),
        json={"message": message or messages[status], "status": str(status)},
    )
    with pytest.raises(httpx.HTTPStatusError) as failure:
        response.raise_for_status()
    return failure.value


def test_auth_retry_does_not_replay_earlier_repositories():
    repos = [{"id": 9, "full_name": "o/a"}, {"id": 10, "full_name": "o/b"}]
    with patch.object(reconciler, "list_check_run_reconcile_repos", return_value=repos), \
         patch("github_app_auth.get_install_token", return_value="tok") as token, \
         patch.object(reconciler, "reconcile_repo", side_effect=[
             (1, 0), _status_error(401), (2, 0),
         ]) as run:
        assert reconciler.reconcile_installs([1]) == (3, 0)
    assert token.call_args.kwargs["force_refresh"]
    assert [c.args[4] for c in run.call_args_list] == [9, 10, 10]
    assert len({id(c.kwargs["stale_budget"]) for c in run.call_args_list}) == 1


@pytest.mark.parametrize("status", [401, 429, 403])
def test_exhausted_install_stops_only_its_own_pass(status):
    failure = _status_error(status)
    if status == 403:
        failure.response.headers["X-RateLimit-Remaining"] = "0"
    repos = [{"id": 9, "full_name": "o/a"}, {"id": 10, "full_name": "o/b"}]
    with patch.object(reconciler, "list_check_run_reconcile_repos", side_effect=[repos, repos[:1]]), \
         patch.object(reconciler, "with_install_token_retry", side_effect=[failure, (1, 0)]) as retry:
        assert reconciler.reconcile_installs([1, 2]) == (1, 1)
    assert [c.args[0] for c in retry.call_args_list] == [1, 2]


def test_secondary_limit_on_listing_stops_before_next_repo():
    failure = _status_error(403, "You have exceeded a secondary rate limit")
    failure.response.headers.update({"X-RateLimit-Remaining": "200", "Retry-After": "30"})
    repos = [{"id": 9, "full_name": "o/a"}, {"id": 10, "full_name": "o/b"}]
    with patch.object(reconciler, "list_check_run_reconcile_repos", return_value=repos), \
         patch.object(reconciler, "with_install_token_retry", side_effect=failure) as retry:
        assert reconciler.reconcile_installs([1]) == (0, 1)
    retry.assert_called_once()


def test_check_read_limit_retains_prior_work_without_replaying_dispatch():
    repos = [{"id": 9, "full_name": "o/a"}, {"id": 10, "full_name": "o/b"}]
    prs = [{"number": i, "head": {"sha": str(i)}} for i in (1, 2, 3)]
    with patch.object(reconciler, "list_check_run_reconcile_repos", return_value=repos), \
         patch.object(reconciler, "_list_open_pull_requests", return_value=prs) as listing, \
         patch("github_app_auth.get_install_token", return_value="tok"), \
         patch.object(reconciler, "list_check_runs_for_ref", side_effect=[[], _status_error(429)]) as read, \
         patch.object(reconciler, "expected_personas", return_value=[_CHIEF]), \
         patch("dispatcher.dispatch") as dispatch:
        assert reconciler.reconcile_installs([1]) == (1, 1)
    listing.assert_called_once()
    assert read.call_count == 2
    dispatch.assert_called_once()


def test_expired_check_read_refreshes_before_dispatch():
    prs = [{"number": i, "head": {"sha": str(i)}} for i in (1, 2)]
    with patch.object(reconciler, "_list_open_pull_requests", return_value=prs), \
         patch.object(reconciler, "get_install_token", return_value="fresh"), \
         patch.object(reconciler, "list_check_runs_for_ref", side_effect=[[], _status_error(401), []]) as read, \
         patch.object(reconciler, "expected_personas", return_value=[_CHIEF]), \
         patch("dispatcher.dispatch") as dispatch:
        assert reconciler.reconcile_repo("old", 1, "o", "a", 9) == (2, 0)
    assert [c.args[3] for c in read.call_args_list] == ["1", "2", "2"]
    assert read.call_args.args[0] == "fresh"
    assert dispatch.call_count == 2


@pytest.mark.parametrize(("message", "blocked"), [
    ("You have exceeded a secondary rate limit", True),
    ("Resource not accessible by integration", False),
])
def test_403_without_retry_header_distinguishes_permission_from_throttling(message, blocked):
    error = _status_error(403, message)
    assert error.response.json()["message"] == message
    assert reconciler._installation_blocked(error) is blocked


def _pending_check(spec, age_s):
    return {"id": 42, "name": spec.check_run_name, "status": "in_progress",
            "started_at": _iso(age_s / 60)}


@pytest.mark.parametrize("age_s", [724, 800, 840, 880, 960, 1110])
def test_elder_keeps_review_budget(age_s):
    """#2232: 1110s is the 840s deadline cap, the 180s grace and 90s to drain,
    close and exit. A check swept earlier queues a second review beside it."""
    _, _, stuck = reconciler._split_missing_present_stuck([_pending_check(_ELDER, age_s)], [])
    assert not stuck


@pytest.mark.parametrize("wait_min", [27, 36, 52])
def test_a_review_still_waiting_in_the_queue_is_not_lost(wait_min):
    """The check is posted when the review is queued, so its age holds the
    wait for a free worker. These are the shortest, median and longest waits
    of the checks that were called lost on 2026-12-27 while their review was
    still in line; each then ran for up to the full review life."""
    age_s = wait_min * 60 + MAX_REVIEW_LIFE_S
    with patch("check_run_reconciler.patch_check_run") as publish:
        _, _, stuck = reconciler._split_missing_present_stuck(
            [_pending_check(_ELDER, age_s)], [_ELDER],
        )
    assert not stuck
    publish.assert_not_called()


def test_overdue_elder_recovery():
    # Past the queue wait and the review life nothing can still finish it.
    run = _pending_check(_ELDER, (ELDER_STUCK_MINUTES + 1) * 60)
    _, _, stuck = reconciler._split_missing_present_stuck([run], [_ELDER])
    assert stuck == [run]
    with patch("check_run_reconciler.patch_check_run") as publish:
        reconciler._close_stuck_run("tok", "o", "r", run)
    result = publish.call_args.args[4]
    assert result.conclusion == "failure"
    assert f"{ELDER_STUCK_MINUTES} minutes" in result.summary


def test_sweep_preserves_other_personas():
    """Each check has its own limit: at 61 minutes Chief is past its hour and
    Elder may still be waiting; at 59 minutes neither is touched."""
    late = [_pending_check(_CHIEF, 61 * 60), _pending_check(_ELDER, 61 * 60)]
    _, _, stuck = reconciler._split_missing_present_stuck(late, [_CHIEF, _ELDER])
    assert stuck == [late[0]]
    early = [_pending_check(_CHIEF, 59 * 60), _pending_check(_ELDER, 59 * 60)]
    _, _, stuck = reconciler._split_missing_present_stuck(early, [_CHIEF, _ELDER])
    assert stuck == []
