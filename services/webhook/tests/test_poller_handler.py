"""Tests for poller_handler.handler — the scheduled reaction-poll Lambda
entry point (#247b). Mocks install_store / auth / reactions; no DDB or
network. Webhook-only (the poller ships in the webhook image)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import poller_handler
import pytest
from adapters import install_store
from github_rulesets_client import EnforcementDetection


@pytest.fixture(autouse=True)
def _no_ambient_ra_config(monkeypatch):
    """Hermeticity (audit #388 stage-7, VERIFIED failing): a developer
    shell with AWS_CONFIG_FILE + ambient AWS_* creds sent every handler()
    test into the identity proof's tripwire. CI never caught it (hosted
    runners lack the env). The proof tests setenv explicitly, so they are
    unaffected by this delenv."""
    monkeypatch.delenv("AWS_CONFIG_FILE", raising=False)
    # The hourly Elder canary would call real models on the wall-clock's
    # first poller slot; these tests are about the other passes.
    monkeypatch.setenv("GRUG_ELDER_CANARY", "off")
    # The Chief self-heal pass has its own tests (test_chief_self_heal.py);
    # here it must not reach GitHub through the real token wrapper.
    monkeypatch.setattr("chief_self_heal.self_heal_installs", lambda installs: (0, 0))
    monkeypatch.setattr("silent_repos.report_silent_repos", lambda installs: (0, 0))
    # The deep publish retry pass reads the store; its own tests live in
    # test_deep_publish_retry.py.
    monkeypatch.setattr(poller_handler, "_deep_publish_retry_pass", lambda: (0, 0))


def _wire(monkeypatch, *, installs, records_for, retry, poll):
    monkeypatch.setattr(poller_handler, "list_allowlisted_installs", lambda: installs)
    monkeypatch.setattr(poller_handler, "list_comment_records", records_for)
    monkeypatch.setattr(poller_handler, "with_install_token_retry", retry)
    monkeypatch.setattr(poller_handler, "poll_and_annotate", poll)
    # #1187: default the living-review sync to idle so the reaction-poll
    # assertions stay about the reaction poll; it lists threads on GitHub.
    monkeypatch.setattr(
        poller_handler, "sync_due_prs", lambda records, *, install_id: 0,
    )
    # The rate-limit read is a real GET; tests never reach GitHub, and an
    # unreadable budget never blocks the poll.
    monkeypatch.setattr(poller_handler, "_github_core_budget", lambda token: None)
    # #407: stub the auto-replay to a no-op so reaction-poll tests don't hit
    # GitHub and their exact-result assertions stay about the reaction poll.
    monkeypatch.setattr(poller_handler, "_replay_missed_deliveries", lambda: {})
    # #472: default the Pulse pass to idle (no enabled repos) so the
    # reaction-poll assertions stay about the reaction poll. grug#767:
    # patched on poller_handler's OWN namespace - the four store-driven
    # passes import their lister at module scope (not lazily inside the
    # loop like before extraction), same reasoning already documented
    # below for the check-run reconcile pass.
    monkeypatch.setattr(poller_handler, "list_pulse_enabled_repos", lambda iid: [])
    # #656: same, for the comment-nudge pass.
    monkeypatch.setattr(poller_handler, "list_comment_nudge_repos", lambda iid: [])
    monkeypatch.setattr(poller_handler, "list_dep_watch_repos", lambda iid: [])
    # 2026-07-24: default the reopen-watch pass to idle (no enabled repos)
    # so the reaction-poll assertions stay about the reaction poll.
    monkeypatch.setattr(poller_handler, "list_reopen_watch_repos", lambda iid: [])
    # #655: same, for the hygiene-watch pass.
    monkeypatch.setattr(poller_handler, "list_hygiene_watch_repos", lambda iid: [])
    # grug#947: same, for the check-run reconcile pass. Patched on the
    # reconciler's OWN module namespace - it imports the name at module
    # scope (not lazily inside a function like the passes above), so
    # patching adapters.install_store here would not reach it.
    monkeypatch.setattr(
        "check_run_reconciler.list_check_run_reconcile_repos",
        lambda iid: [],
    )
    # #460: default the enforcement re-emission pass to idle (GitHub
    # reports no repos) so the reaction-poll assertions stay about the
    # reaction poll. NOTE the pass still acquires one token per install
    # (the repo listing itself is a GitHub call).
    monkeypatch.setattr(
        "github_rulesets_client.list_installation_repos",
        lambda token: [],
    )
    # grug#842: default the install-reconciliation pass to idle (no gap
    # found) so the reaction-poll assertions stay about the reaction poll.
    monkeypatch.setattr(
        poller_handler,
        "_install_reconciliation_pass",
        lambda: (0, 0, 0),
    )


def test_poller_reports_completed_second_lineage_weeks_once(monkeypatch, caplog):
    _wire(monkeypatch, installs=[], records_for=None, retry=None, poll=None)
    monkeypatch.setenv("GRUG_SECOND_LINEAGE_REVIEW", "1")
    now = datetime(2026, 5, 11, 13, tzinfo=timezone.utc)
    monkeypatch.setattr(poller_handler, "_now_epoch", now.timestamp)

    def row(day, verdict, calls=0):
        return {
            "repo": "o/r", "pr": 1, "reviewer": "elder-second-lineage",
            "class": "security", "finding": "finding", "verdict": verdict,
            "ts": f"2026-05-{day:02d}T00:00:00+00:00", "model_calls": calls,
        }

    def ledger_rows(start, end):
        assert (start, end) == (date(2026, 4, 13), date(2026, 5, 11))
        return [
            row(2, "second-lineage-run", 2), row(4, "second-lineage-run", 3),
            row(4, "second-only"), row(9, "single-lineage", 1),
        ]

    reports = {}

    def save(week_start, report):
        if week_start in reports:
            return False
        reports[week_start] = report
        return True

    monkeypatch.setattr(install_store, "get_second_lineage_report", reports.get)
    monkeypatch.setattr(install_store, "list_second_lineage_rows", ledger_rows)
    monkeypatch.setattr(install_store, "put_second_lineage_report", save)

    with caplog.at_level("INFO"):
        poller_handler.handler({}, None)
        poller_handler.handler({}, None)

    logged = [r for r in caplog.records if r.getMessage() == "elder_second_lineage_weekly"]
    assert len(logged) == 1
    assert logged[0].week_start == "2026-05-04"
    assert logged[0].week_end == "2026-05-11"
    assert logged[0].weekly == {
        "runs": 1, "second_only_blocking": 1, "single_lineage": 1,
        "model_calls": 4, "calls_per_finding": 4.0,
    }
    assert logged[0].trailing_four_weeks == {
        "runs": 2, "second_only_blocking": 1, "single_lineage": 1,
        "model_calls": 6, "calls_per_finding": 6.0,
    }


def test_poller_polls_each_allowlisted_install(monkeypatch):
    """One poll_and_annotate per allowlisted install with records; the
    token thunk resolves to the retry-supplied token; summary sums verdicts."""
    polled = []

    def _poll(records, *, install_id, fetch_token):
        polled.append(install_id)
        assert fetch_token() == "tok"  # thunk yields the retry's token
        return 2

    _wire(
        monkeypatch,
        installs=[11, 22],
        records_for=lambda iid: [{"comment_id": iid}],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=_poll,
    )
    out = poller_handler.handler({}, None)
    assert polled == [11, 22]
    assert out == {
        "installs": 2,
        "records": 2,
        "submitted": 4,
        "failed_installs": 0,
        "pulse_nudges": 0,
        "pulse_failed_installs": 0,
        "comment_nudges": 0,
        "comment_nudge_failed_installs": 0,
        "dep_watch_reports": 0,
        "dep_watch_failed_installs": 0,
        "reopen_watch_escalated": 0,
        "reopen_watch_failed_installs": 0,
        "hygiene_watch_reports": 0,
        "hygiene_watch_failed_installs": 0,
        "check_run_reconciled": 0,
        "check_run_reconcile_failed_installs": 0,
        "chief_self_heal_published": 0,
        "chief_self_heal_failed": 0,
        "deep_publish_retried": 0,
        "deep_publish_retry_failed": 0,
        "install_reconciliation_repaired": 0,
        "install_reconciliation_stale": 0,
        "install_reconciliation_failed": 0,
        "enforcement_emitted": 0,
        "enforcement_skipped": 0,
        "enforcement_failed_installs": 0,
        "silent_repos": 0,
        "silent_repo_failed_installs": 0,
    }


def test_poller_syncs_living_review_for_the_due_records(monkeypatch):
    """#1187: the reaction-poll lane carries living review - each install's
    due records go to sync_due_prs after their reactions are polled."""
    order: list[str] = []
    synced: list[tuple] = []

    def _poll(records, *, install_id, fetch_token):
        order.append("poll")
        return 0

    _wire(
        monkeypatch,
        installs=[11],
        records_for=lambda iid: [{"comment_id": 1, "repo": "o/r", "pr_number": 5}],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=_poll,
    )
    monkeypatch.setattr(
        poller_handler, "sync_due_prs",
        lambda records, *, install_id: order.append("sync")
        or synced.append((install_id, [r["comment_id"] for r in records])) or 1,
    )
    poller_handler.handler({}, None)
    assert order == ["poll", "sync"]
    assert synced == [(11, [1])]


def test_poller_low_budget_skips_living_review_too(monkeypatch):
    synced: list[int] = []
    _wire(
        monkeypatch,
        installs=[11],
        records_for=lambda iid: [{"comment_id": 1, "repo": "o/r", "pr_number": 5}],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda records, **kw: 0,
    )
    monkeypatch.setattr(poller_handler, "_github_core_budget", lambda token: (10, 5000))
    monkeypatch.setattr(
        poller_handler, "sync_due_prs",
        lambda records, *, install_id: synced.append(install_id) or 0,
    )
    poller_handler.handler({}, None)
    assert synced == []


def test_poller_one_install_failure_does_not_abort_cycle(monkeypatch, caplog):
    """A single install's token/GH failure is logged + counted, and the
    cycle continues to the next install (best-effort per install). A PARTIAL
    failure must NOT escalate to error (else a status:error monitor false-
    fires every time one of many installs hiccups)."""
    import logging as _logging

    def _retry(iid, fn, **_):
        if iid == 1:
            raise RuntimeError("install 1 token fetch failed")
        return fn("tok")

    _wire(
        monkeypatch,
        installs=[1, 2],
        records_for=lambda iid: [{"comment_id": iid}],
        retry=_retry,
        poll=lambda records, *, install_id, fetch_token: 3,
    )
    with caplog.at_level(_logging.INFO):
        out = poller_handler.handler({}, None)
    assert out["installs"] == 2
    assert out["failed_installs"] == 1
    assert out["submitted"] == 3  # install 2 still polled despite install 1 failing
    assert out["records"] == 2  # both installs' records counted as attempted
    # partial failure → cycle-complete at INFO, NOT the all-failed error.
    cycle = [r for r in caplog.records if r.msg == "reaction_poll_cycle_complete"]
    assert cycle and cycle[0].levelno == _logging.INFO
    assert not any(r.levelno >= _logging.ERROR for r in caplog.records)


def test_poller_records_listing_failure_is_best_effort(monkeypatch):
    """A CommentRecord LISTING failure (DDB error) for one install must be
    caught too — it's inside the per-install try — so the cron counts it
    failed and continues to the next install (codex BLOCK regression)."""

    def _records(iid):
        if iid == 1:
            raise RuntimeError("DDB list failure")
        return [{"comment_id": iid}]

    _wire(
        monkeypatch,
        installs=[1, 2],
        records_for=_records,
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda records, *, install_id, fetch_token: 5,
    )
    out = poller_handler.handler({}, None)
    assert out["installs"] == 2
    assert out["failed_installs"] == 1  # install 1 listing failed
    assert out["submitted"] == 5  # install 2 still polled


def test_poller_skips_installs_with_no_records(monkeypatch):
    """An install with no CommentRecords skips the REACTIONS poll, and
    with no pulse-enabled repos (store-driven targeting, #472/PR #489)
    the Pulse pass costs no token either. The #460 enforcement pass DOES
    acquire one token per install by design - its GitHub repo listing is
    the denominator - so exactly one retry call remains."""
    touched = []
    monkeypatch.setattr(poller_handler, "list_pulse_enabled_repos", lambda iid: [])
    # #656: same, for the comment-nudge pass.
    monkeypatch.setattr(poller_handler, "list_comment_nudge_repos", lambda iid: [])
    monkeypatch.setattr(poller_handler, "list_dep_watch_repos", lambda iid: [])
    _wire(
        monkeypatch,
        installs=[7],
        records_for=lambda iid: [],
        retry=lambda iid, fn, **_: touched.append(iid),
        poll=lambda *a, **k: 0,
    )
    out = poller_handler.handler({}, None)
    assert touched == [7]  # the enforcement pass's single token acquisition
    assert out == {
        "installs": 1,
        "records": 0,
        "submitted": 0,
        "failed_installs": 0,
        "pulse_nudges": 0,
        "pulse_failed_installs": 0,
        "comment_nudges": 0,
        "comment_nudge_failed_installs": 0,
        "dep_watch_reports": 0,
        "dep_watch_failed_installs": 0,
        "reopen_watch_escalated": 0,
        "reopen_watch_failed_installs": 0,
        "hygiene_watch_reports": 0,
        "hygiene_watch_failed_installs": 0,
        "check_run_reconciled": 0,
        "check_run_reconcile_failed_installs": 0,
        "chief_self_heal_published": 0,
        "chief_self_heal_failed": 0,
        "deep_publish_retried": 0,
        "deep_publish_retry_failed": 0,
        "install_reconciliation_repaired": 0,
        "install_reconciliation_stale": 0,
        "install_reconciliation_failed": 0,
        "enforcement_emitted": 0,
        "enforcement_skipped": 0,
        "enforcement_failed_installs": 0,
        "silent_repos": 0,
        "silent_repo_failed_installs": 0,
    }


# --- grug#767: per-pass isolation --------------------------------------------
# `_run_repo_scoped_pass` is the shared mechanism behind pulse/dep_watch/
# reopen_watch/hygiene_watch; acceptance #4 wants this proven per pass
# rather than by one generic all-fail test - each one here patches ONLY
# that pass's own lister + runner (via poller_handler's module namespace,
# where the shared helper's `Callable` params are resolved) so a failure
# in one pass cannot be confused with a failure in another, and confirms
# install 2 still runs despite install 1's runner blowing up.


def _idle_wire(monkeypatch, *, installs):
    """Base wiring with every store-driven pass idle - callers then
    override exactly the one pass under test."""
    _wire(
        monkeypatch,
        installs=installs,
        records_for=lambda iid: [],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda *a, **k: 0,
    )


def test_pulse_pass_one_install_failure_does_not_abort_the_others(monkeypatch):
    _idle_wire(monkeypatch, installs=[1, 2])
    monkeypatch.setattr(
        poller_handler,
        "list_pulse_enabled_repos",
        lambda iid: [{"id": iid, "full_name": f"o/r{iid}"}],
    )

    def _runner(token, install_id, repos):
        if install_id == 1:
            raise RuntimeError("pulse boom")
        return 3, 0

    monkeypatch.setattr(poller_handler, "_pulse_runner", _runner)

    out = poller_handler.handler({}, None)
    assert out["pulse_nudges"] == 3  # install 2 still ran
    assert out["pulse_failed_installs"] == 1  # install 1 counted, not silently dropped
    # unaffected: no cross-talk into the other passes' counters
    assert out["dep_watch_failed_installs"] == 0
    assert out["reopen_watch_failed_installs"] == 0
    assert out["hygiene_watch_failed_installs"] == 0


def test_dep_watch_pass_one_install_failure_does_not_abort_the_others(monkeypatch):
    _idle_wire(monkeypatch, installs=[1, 2])
    monkeypatch.setattr(
        poller_handler,
        "list_dep_watch_repos",
        lambda iid: [{"id": iid, "full_name": f"o/r{iid}"}],
    )

    def _runner(token, install_id, repos):
        if install_id == 1:
            raise RuntimeError("dep_watch boom")
        return 2, 0

    monkeypatch.setattr(poller_handler, "_dep_watch_runner", _runner)

    out = poller_handler.handler({}, None)
    assert out["dep_watch_reports"] == 2
    assert out["dep_watch_failed_installs"] == 1
    assert out["pulse_failed_installs"] == 0
    assert out["reopen_watch_failed_installs"] == 0
    assert out["hygiene_watch_failed_installs"] == 0


def test_reopen_watch_pass_one_install_failure_does_not_abort_the_others(monkeypatch):
    _idle_wire(monkeypatch, installs=[1, 2])
    monkeypatch.setattr(
        poller_handler,
        "list_reopen_watch_repos",
        lambda iid: [{"id": iid, "full_name": f"o/r{iid}"}],
    )

    def _runner(token, install_id, repos):
        if install_id == 1:
            raise RuntimeError("reopen_watch boom")
        return 4, 0

    monkeypatch.setattr(poller_handler, "_reopen_watch_runner", _runner)

    out = poller_handler.handler({}, None)
    assert out["reopen_watch_escalated"] == 4
    assert out["reopen_watch_failed_installs"] == 1
    assert out["pulse_failed_installs"] == 0
    assert out["dep_watch_failed_installs"] == 0
    assert out["hygiene_watch_failed_installs"] == 0


def test_hygiene_watch_pass_one_install_failure_does_not_abort_the_others(monkeypatch):
    _idle_wire(monkeypatch, installs=[1, 2])
    monkeypatch.setattr(
        poller_handler,
        "list_hygiene_watch_repos",
        lambda iid: [{"id": iid, "full_name": f"o/r{iid}"}],
    )

    def _runner(token, install_id, repos):
        if install_id == 1:
            raise RuntimeError("hygiene_watch boom")
        return 1, 0

    monkeypatch.setattr(poller_handler, "_hygiene_watch_runner", _runner)

    out = poller_handler.handler({}, None)
    assert out["hygiene_watch_reports"] == 1
    assert out["hygiene_watch_failed_installs"] == 1
    assert out["pulse_failed_installs"] == 0
    assert out["dep_watch_failed_installs"] == 0
    assert out["reopen_watch_failed_installs"] == 0


def test_run_repo_scoped_pass_skips_installs_the_lister_has_nothing_for(monkeypatch):
    """The shared helper itself, isolated from any real pass: an install
    with no opted-in repos costs no runner call at all."""
    monkeypatch.setattr(
        poller_handler, "with_install_token_retry", lambda iid, fn, **_: fn("tok")
    )
    calls = []

    def runner(token, install_id, repos):
        calls.append(install_id)
        return 1, 0

    done, failed = poller_handler._run_repo_scoped_pass(
        [1, 2],
        lister=lambda iid: [{"id": iid}] if iid == 2 else [],
        runner=runner,
        failed_log_event="unit_test_pass_failed",
    )
    assert calls == [2]
    assert (done, failed) == (1, 0)


# --- #407: auto-replay wiring -----------------------------------------------


def test_replay_missed_deliveries_maps_report(monkeypatch):
    """_replay_missed_deliveries calls delivery_replay.replay_since (with a
    window-derived since) and maps the report into replay_* summary keys."""
    import delivery_replay

    captured = {}

    def _fake(since):
        captured["since"] = since
        return delivery_replay.ReplayReport(
            scanned=5, failed_guids=2, redelivered=2, errors=0
        )

    monkeypatch.setattr(poller_handler.delivery_replay, "replay_since", _fake)
    out = poller_handler._replay_missed_deliveries()
    assert out == {
        "replay_scanned": 5,
        "replay_failed_guids": 2,
        "replay_redelivered": 2,
        "replay_errors": 0,
    }
    assert captured["since"].endswith("Z")  # an ISO-8601 UTC instant was passed


def test_handler_merges_replay_counts(monkeypatch):
    """The cron summary carries the replay counts so an operator/DD sees that
    auto-recovery ran each tick."""
    _wire(
        monkeypatch,
        installs=[],
        records_for=lambda iid: [],
        retry=lambda iid, fn, **_: 0,
        poll=lambda *a, **k: 0,
    )
    monkeypatch.setattr(
        poller_handler,
        "_replay_missed_deliveries",
        lambda: {"replay_scanned": 9, "replay_redelivered": 3, "replay_errors": 0},
    )
    out = poller_handler.handler({}, None)
    assert out["replay_redelivered"] == 3
    assert out["replay_scanned"] == 9


def test_handler_replay_failure_does_not_abort_cron(monkeypatch, caplog):
    """A replay blow-up (GitHub down, JWT error) must NOT abort the reaction
    poll - it's logged and surfaced as replay_error, results otherwise intact."""
    import logging as _logging

    _wire(
        monkeypatch,
        installs=[1],
        records_for=lambda iid: [{"comment_id": iid}],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda records, *, install_id, fetch_token: 1,
    )

    def _boom():
        raise RuntimeError("github down")

    monkeypatch.setattr(poller_handler, "_replay_missed_deliveries", _boom)
    with caplog.at_level(_logging.WARNING):
        out = poller_handler.handler({}, None)
    assert out["submitted"] == 1  # reaction poll still completed
    assert out["replay_error"] == "RuntimeError"
    assert any(r.msg == "delivery_replay_failed" for r in caplog.records)


def test_poller_all_installs_fail_logs_error(monkeypatch, caplog):
    """A SYSTEMIC failure (every install errors — auth/config drift) must
    escalate to log.error, not hide as info — else a status:error monitor
    never fires and it looks like a healthy idle cycle."""
    import logging as _logging

    def _retry(iid, fn, **_):
        raise RuntimeError("systemic token failure")

    _wire(
        monkeypatch,
        installs=[1, 2],
        records_for=lambda iid: [{"comment_id": iid}],
        retry=_retry,
        poll=lambda *a, **k: 0,
    )
    with caplog.at_level(_logging.WARNING):
        out = poller_handler.handler({}, None)
    assert out == {
        "installs": 2,
        "records": 2,
        "submitted": 0,
        "failed_installs": 2,
        "pulse_nudges": 0,
        "pulse_failed_installs": 0,
        "comment_nudges": 0,
        "comment_nudge_failed_installs": 0,
        "dep_watch_reports": 0,
        "dep_watch_failed_installs": 0,
        "reopen_watch_escalated": 0,
        "reopen_watch_failed_installs": 0,
        "hygiene_watch_reports": 0,
        "hygiene_watch_failed_installs": 0,
        "check_run_reconciled": 0,
        "check_run_reconcile_failed_installs": 0,
        "chief_self_heal_published": 0,
        "chief_self_heal_failed": 0,
        "deep_publish_retried": 0,
        "deep_publish_retry_failed": 0,
        "install_reconciliation_repaired": 0,
        "install_reconciliation_stale": 0,
        "silent_repos": 0,
        "silent_repo_failed_installs": 0,
        "install_reconciliation_failed": 0,
        "enforcement_emitted": 0,
        "enforcement_skipped": 0,
        "enforcement_failed_installs": 2,
    }
    errs = [r for r in caplog.records if r.msg == "reaction_poll_all_installs_failed"]
    assert errs and errs[0].levelno == _logging.ERROR
    # a partial failure (not ALL) must NOT escalate to error
    assert not any(
        r.msg == "reaction_poll_cycle_complete" and r.levelno >= _logging.ERROR
        for r in caplog.records
    )


def test_poller_no_installs_is_a_clean_noop(monkeypatch):
    _wire(
        monkeypatch,
        installs=[],
        records_for=lambda iid: [{"x": 1}],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda *a, **k: 1,
    )
    out = poller_handler.handler({}, None)
    assert out == {
        "installs": 0,
        "records": 0,
        "submitted": 0,
        "failed_installs": 0,
        "pulse_nudges": 0,
        "pulse_failed_installs": 0,
        "comment_nudges": 0,
        "comment_nudge_failed_installs": 0,
        "dep_watch_reports": 0,
        "dep_watch_failed_installs": 0,
        "reopen_watch_escalated": 0,
        "reopen_watch_failed_installs": 0,
        "hygiene_watch_reports": 0,
        "hygiene_watch_failed_installs": 0,
        "check_run_reconciled": 0,
        "check_run_reconcile_failed_installs": 0,
        "chief_self_heal_published": 0,
        "chief_self_heal_failed": 0,
        "deep_publish_retried": 0,
        "deep_publish_retry_failed": 0,
        "install_reconciliation_repaired": 0,
        "install_reconciliation_stale": 0,
        "install_reconciliation_failed": 0,
        "enforcement_emitted": 0,
        "enforcement_skipped": 0,
        "enforcement_failed_installs": 0,
        "silent_repos": 0,
        "silent_repo_failed_installs": 0,
    }


# --- grug#842: install reconciliation pass -----------------------------------


def test_install_reconciliation_repairs_missing_from_store(monkeypatch):
    """An install GitHub has but the store doesn't is repaired via the
    existing idempotent record_installation - the exact gap #842 filed on."""
    repaired = []
    gauges = []
    monkeypatch.setattr(
        "github_app_auth.list_app_installations",
        lambda: [
            {"id": 1, "account": {"id": 1001, "login": "acme", "type": "Organization"}},
            {"id": 2, "account": {"id": 2002, "login": "solo-dev", "type": "User"}},
        ],
    )
    monkeypatch.setattr("adapters.install_store.list_all_install_ids", lambda: [1])
    monkeypatch.setattr(
        "adapters.install_store.record_installation",
        lambda **kw: repaired.append(kw),
    )
    monkeypatch.setattr(
        "observability.emit_gauge",
        lambda metric, value, tags=None: gauges.append((metric, value)),
    )
    out = poller_handler._install_reconciliation_pass()
    assert out == (1, 0, 0)  # repaired=1, stale=0, failed=0
    assert repaired == [
        {
            "install_id": 2,
            "account_login": "solo-dev",
            "account_type": "User",
            "installed_by_user_id": 2002,
        }
    ]
    assert ("grug.install_reconciliation.missing_from_store", 1.0) in gauges
    assert ("grug.install_reconciliation.stale_store_rows", 0.0) in gauges


def test_install_reconciliation_flags_stale_row_without_deleting(monkeypatch):
    """An INST# row for an install GitHub no longer has is reported (stale
    count), never auto-deleted - the issue asks for visibility only."""
    repaired = []
    monkeypatch.setattr(
        "github_app_auth.list_app_installations",
        lambda: [
            {"id": 1, "account": {"id": 1001, "login": "acme", "type": "Organization"}}
        ],
    )
    monkeypatch.setattr("adapters.install_store.list_all_install_ids", lambda: [1, 2])
    monkeypatch.setattr(
        "adapters.install_store.record_installation",
        lambda **kw: repaired.append(kw),
    )
    monkeypatch.setattr("observability.emit_gauge", lambda *a, **k: None)
    out = poller_handler._install_reconciliation_pass()
    assert out == (0, 1, 0)  # repaired=0, stale=1, failed=0
    assert repaired == []  # no repair action for a stale row


def test_install_reconciliation_stays_quiet_once_repaired(monkeypatch):
    """Once GitHub and the store agree, the pass reports nothing - the
    other half of #842's 'detect... and stay quiet once repaired'."""
    repaired = []
    monkeypatch.setattr(
        "github_app_auth.list_app_installations",
        lambda: [
            {"id": 1, "account": {"id": 1001, "login": "acme", "type": "Organization"}},
            {"id": 2, "account": {"id": 2002, "login": "solo-dev", "type": "User"}},
        ],
    )
    monkeypatch.setattr("adapters.install_store.list_all_install_ids", lambda: [1, 2])
    monkeypatch.setattr(
        "adapters.install_store.record_installation",
        lambda **kw: repaired.append(kw),
    )
    monkeypatch.setattr("observability.emit_gauge", lambda *a, **k: None)
    assert poller_handler._install_reconciliation_pass() == (0, 0, 0)
    assert repaired == []


def test_install_reconciliation_pass_failure_is_best_effort(monkeypatch):
    """A GitHub/store failure during reconciliation must not raise into the
    cron - it degrades to failed=1, same best-effort contract as every
    other pass."""
    monkeypatch.setattr(
        "github_app_auth.list_app_installations",
        lambda: (_ for _ in ()).throw(RuntimeError("GitHub down")),
    )
    assert poller_handler._install_reconciliation_pass() == (0, 0, 1)


def test_handler_surfaces_install_reconciliation_counts(monkeypatch):
    """The cron summary carries the reconciliation counts so an operator/DD
    sees a repaired or stale install without reading raw poller logs."""
    _wire(
        monkeypatch,
        installs=[],
        records_for=lambda iid: [],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda *a, **k: 0,
    )
    monkeypatch.setattr(
        poller_handler,
        "_install_reconciliation_pass",
        lambda: (1, 2, 0),
    )
    out = poller_handler.handler({}, None)
    assert out["install_reconciliation_repaired"] == 1
    assert out["install_reconciliation_stale"] == 2
    assert out["install_reconciliation_failed"] == 0


# --- #460: enforcement-gauge re-emission pass --------------------------------


def _wire_enforcement(
    monkeypatch, *, installs, gh_repos, detect, config=None, stored_ids=None
):
    """Wire an idle reactions/pulse/dep-watch cycle with a live enforcement
    pass. `gh_repos` is what GitHub's /installation/repositories returns;
    `config` maps (install_id, repo_id) -> repo-config dict (default {} =
    all defaults, i.e. tpm enabled); `stored_ids` maps (install_id, repo_id)
    -> the stored enforcement_ruleset_id (default None = never enrolled).
    get_repo_config's real return already carries enforcement_ruleset_id
    (pg_install_store.get_repo_config) - the poller reuses that single
    fetch rather than a second get_enforcement_id lookup for the same
    row, so stored_ids is merged into the config dict here rather than
    mocked as a separate store call."""
    _wire(
        monkeypatch,
        installs=installs,
        records_for=lambda iid: [],
        retry=lambda iid, fn, **_: fn("tok"),
        poll=lambda *a, **k: 0,
    )
    monkeypatch.setattr(
        "github_rulesets_client.list_installation_repos",
        lambda token: gh_repos,
    )

    def _get_repo_config(iid, rid):
        cfg = dict((config or {}).get((iid, rid), {}))
        cfg.setdefault("enforcement_ruleset_id", (stored_ids or {}).get((iid, rid)))
        return cfg

    monkeypatch.setattr("adapters.install_store.get_repo_config", _get_repo_config)
    monkeypatch.setattr("github_rulesets_client.detect_enforcement", detect)


def test_enforcement_pass_emits_live_state_per_github_repo(monkeypatch):
    """#460 v2: the denominator is GitHub's /installation/repositories (a
    defaults-only install has ZERO store rows - verified live), each repo
    emits a LIVE-detected gauge using the listing's default_branch."""
    emitted = []
    detected = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        detected.append((owner, repo, branch, check_name))
        return EnforcementDetection("grug_managed" if repo == "a" else "none", None)

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 10, "full_name": "o/a", "default_branch": "trunk"},
            {"id": 11, "full_name": "o/b", "default_branch": "main"},
        ],
        detect=_detect,
    )
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    out = poller_handler.handler({}, None)
    assert emitted == [("o/a", "grug_managed"), ("o/b", "none")]
    from enforcement import GRUG_DOR_CHECK_NAME

    assert detected == [
        ("o", "a", "trunk", GRUG_DOR_CHECK_NAME),
        ("o", "b", "main", GRUG_DOR_CHECK_NAME),
    ]
    assert out["enforcement_emitted"] == 2
    assert out["enforcement_failed_installs"] == 0


def test_enforcement_pass_threads_stored_ruleset_id_per_repo(monkeypatch):
    """grug#565 regression: the poller's re-emission pass must pass each
    repo's OWN stored enforcement_ruleset_id through to detect_enforcement
    - not None, and not another repo's ID - so a ruleset whose live name
    has drifted from the Grug prefix (the exact bug: "Grug TPM gate" vs
    "Grug - ...") still gets found by ID."""
    detected_ids = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        detected_ids.append((repo, stored_ruleset_id))
        return EnforcementDetection("grug_managed", None)

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 10, "full_name": "o/a", "default_branch": "main"},
            {"id": 11, "full_name": "o/b", "default_branch": "main"},
        ],
        detect=_detect,
        stored_ids={(1, 10): 555, (1, 11): None},
    )
    monkeypatch.setattr("observability.emit_enforcement_metric", lambda *a, **k: None)
    poller_handler.handler({}, None)
    assert detected_ids == [("a", 555), ("b", None)]


def test_enforcement_pass_emits_opted_out_instead_of_dropping_the_repo(monkeypatch):
    """#716 / ADR-0022: an opted-out repo REPORTS `opted_out`, it does not
    vanish from the gauge.

    This used to assert the repo was "skipped (not emitted, not detected)".
    Not emitting is precisely what latched the enforcement-gap monitor:
    Datadog holds a silent multi-alert group in its last state for 24h, so a
    repo that was red when it opted out stayed red long after the decision.
    Live on 2026-08-01, a private fleet repo sat red for 3h18m with zero repos
    actually in the gap.

    Still not DETECTED - opting out should not spend a GitHub API call. Only
    the emit is restored, with a value (1.0) that resolves the group.
    """
    emitted = []
    detected = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        detected.append(repo)
        return EnforcementDetection("grug_managed", None)

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 10, "full_name": "o/on", "default_branch": "main"},
            {"id": 11, "full_name": "o/off", "default_branch": "main"},
        ],
        detect=_detect,
        config={(1, 11): {"tpm_enabled": False}},
    )
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    out = poller_handler.handler({}, None)
    assert emitted == [("o/on", "grug_managed"), ("o/off", "opted_out")]
    assert detected == ["on"], "an opted-out repo must not cost an API call"
    assert out["enforcement_emitted"] == 2


def test_enforcement_pass_treats_force_disable_as_an_opt_out(monkeypatch):
    """`force_disable_enforcement` is documented in CONTEXT.md as an
    enforcement opt-out, but the poller only ever checked `tpm_enabled`.

    A repo using the documented escape hatch therefore kept being polled, kept
    detecting `none`, and pinned the gap monitor red permanently - the same
    latch class, reached from the other direction.
    """
    emitted = []
    detected = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        detected.append(repo)
        return EnforcementDetection("none", None)

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[{"id": 12, "full_name": "o/forced", "default_branch": "main"}],
        detect=_detect,
        config={(1, 12): {"force_disable_enforcement": True}},
    )
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    out = poller_handler.handler({}, None)
    assert emitted == [("o/forced", "opted_out")]
    assert detected == [], "force-disabled repo must not be detected either"
    assert out["enforcement_emitted"] == 1


def test_enforcement_pass_one_repo_failure_does_not_starve_the_rest(
    monkeypatch, caplog
):
    """Per-REPO best-effort: one repo's GitHub error is logged, emits an
    explicit "error" gauge state (#518: a detection failure must never be a
    silent gap mistakable for real "none" rows), and the install's remaining
    repos still get their gauge (no install-level failure count either - the
    token was fine)."""
    import logging as _logging

    emitted = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        if repo == "bad":
            raise RuntimeError("GH 500")
        return EnforcementDetection("external", None)

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 1, "full_name": "o/bad", "default_branch": "main"},
            {"id": 2, "full_name": "o/good", "default_branch": "main"},
        ],
        detect=_detect,
    )
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    with caplog.at_level(_logging.WARNING):
        out = poller_handler.handler({}, None)
    assert emitted == [("o/bad", "error"), ("o/good", "external")]
    # The errored repo is not counted as an emitted SUCCESS.
    assert out["enforcement_emitted"] == 1
    assert out["enforcement_failed_installs"] == 0
    assert any(r.msg == "enforcement_emit_repo_failed" for r in caplog.records)


def test_enforcement_pass_error_emit_failure_is_swallowed(monkeypatch, caplog):
    """The #518 error-gauge emit is best-effort: if DogStatsD emission itself
    raises for the errored repo, the loop still reaches the remaining repos."""
    import logging as _logging

    emitted = []

    def _detect(token, owner, repo, branch, check_name, stored_ruleset_id=None):
        if repo == "bad":
            raise RuntimeError("GH 500")
        return EnforcementDetection("external", None)

    def _emit(full, state, **kw):
        if state == "error":
            raise OSError("dogstatsd send failed")
        emitted.append((full, state))

    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 1, "full_name": "o/bad", "default_branch": "main"},
            {"id": 2, "full_name": "o/good", "default_branch": "main"},
        ],
        detect=_detect,
    )
    monkeypatch.setattr("observability.emit_enforcement_metric", _emit)
    with caplog.at_level(_logging.WARNING):
        out = poller_handler.handler({}, None)
    assert emitted == [("o/good", "external")]
    assert out["enforcement_emitted"] == 1


def test_enforcement_pass_one_install_failure_does_not_abort_cycle(monkeypatch, caplog):
    """Per-INSTALL best-effort: a listing/token failure for one install is
    counted and the next install still emits."""
    import logging as _logging

    emitted = []

    def _list(token):
        # First install's listing blows up; the second's succeeds. The
        # closure distinguishes installs via the wired config below.
        if _list.calls == 0:
            _list.calls += 1
            raise RuntimeError("GitHub listing down")
        return [{"id": 5, "full_name": "o/ok", "default_branch": "main"}]

    _list.calls = 0

    _wire_enforcement(
        monkeypatch,
        installs=[1, 2],
        gh_repos=[],
        detect=lambda *a, **k: EnforcementDetection("grug_managed", None),
    )
    monkeypatch.setattr("github_rulesets_client.list_installation_repos", _list)
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    with caplog.at_level(_logging.WARNING):
        out = poller_handler.handler({}, None)
    assert emitted == [("o/ok", "grug_managed")]
    assert out["enforcement_emitted"] == 1
    assert out["enforcement_failed_installs"] == 1
    assert any(r.msg == "enforcement_emit_install_failed" for r in caplog.records)


def test_enforcement_pass_skips_malformed_full_name(monkeypatch):
    """A listing entry without an owner/name full_name is skipped, not
    crashed on."""
    emitted = []
    _wire_enforcement(
        monkeypatch,
        installs=[1],
        gh_repos=[
            {"id": 1, "full_name": "no-slash", "default_branch": "main"},
            {"id": 2, "full_name": "o/r", "default_branch": "main"},
        ],
        detect=lambda *a, **k: EnforcementDetection("none", None),
    )
    monkeypatch.setattr(
        "observability.emit_enforcement_metric",
        lambda full, state, **kw: emitted.append((full, state)),
    )
    out = poller_handler.handler({}, None)
    assert emitted == [("o/r", "none")]
    assert out["enforcement_emitted"] == 1


# ── Roles Anywhere identity proof (#388, audit stage-2 CRITICAL) ──────


def test_identity_proof_skips_without_ra_config(monkeypatch):
    monkeypatch.delenv("AWS_CONFIG_FILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "static")  # irrelevant without the marker
    import poller_handler as ph

    ph._prove_roles_anywhere_identity()  # must not raise, must not call AWS


def test_identity_proof_refuses_static_env_creds(monkeypatch, caplog):
    """Env creds out-rank credential_process - their presence means the
    pod would silently bypass the cert path. Refuse loudly. EITHER
    half of the pair triggers (peer review #504: secret-only partial env
    is still config drift worth refusing)."""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/etc/grug-aws/config")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "static-half")
    import pytest as _pytest

    import poller_handler as ph

    with _pytest.raises(RuntimeError, match="Roles Anywhere"):
        ph._prove_roles_anywhere_identity()
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "static")
    import pytest

    import poller_handler as ph

    import logging

    import aws_identity

    with caplog.at_level(logging.ERROR, logger=aws_identity.log.name):
        with pytest.raises(RuntimeError, match="Roles Anywhere"):
            ph._prove_roles_anywhere_identity()
    assert any(r.msg == "roles_anywhere_identity_failed" for r in caplog.records)


def test_identity_proof_calls_sts_and_propagates_failure(monkeypatch, caplog):
    """The proof is deliberately UNGUARDED: a credential failure must crash
    the Job (KSM monitor pages) instead of dissolving into the per-install
    best-effort swallow."""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/etc/grug-aws/config")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    import boto3
    import pytest

    import poller_handler as ph

    class _Sts:
        def get_caller_identity(self):
            raise RuntimeError("CredentialRetrievalError: helper exploded")

    monkeypatch.setattr(boto3, "client", lambda service: _Sts())
    import logging

    import aws_identity

    with caplog.at_level(logging.ERROR, logger=aws_identity.log.name):
        with pytest.raises(RuntimeError, match="helper exploded"):
            ph._prove_roles_anywhere_identity()
    # The monitorable event is HALF the credential monitor's trigger -
    # a rename would disarm it while every test stayed green (stage 7).
    assert any(r.msg == "roles_anywhere_identity_failed" for r in caplog.records)


def test_identity_proof_logs_the_assumed_arn(monkeypatch, caplog):
    import logging

    monkeypatch.setenv("AWS_CONFIG_FILE", "/etc/grug-aws/config")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    import boto3

    import poller_handler as ph

    class _Sts:
        def get_caller_identity(self):
            return {"Arn": "arn:aws:sts::1:assumed-role/ra-grug/x", "Account": "1"}

    monkeypatch.setattr(boto3, "client", lambda service: _Sts())
    # The proof MOVED to aws_identity (#389) - capture ITS logger, not the
    # poller's (the stale target made this test ordering-dependent: audit).
    import aws_identity

    with caplog.at_level(logging.INFO, logger=aws_identity.log.name):
        ph._prove_roles_anywhere_identity()
    (rec,) = [r for r in caplog.records if r.msg == "roles_anywhere_identity_proven"]
    assert "ra-grug" in rec.assumed_arn


def test_handler_runs_identity_proof_before_any_install_work(monkeypatch):
    """The proof's two production duties (fail-loud cred channel, expiry
    canary) hang on ONE call site at the top of handler(); the four unit
    tests all call the proof directly and would stay green if it were
    deleted (audit stage-7 CRITICAL). Ordering matters: the proof must
    fire BEFORE any per-install best-effort swallow can absorb it."""

    def _boom():
        raise RuntimeError("proof ran")

    monkeypatch.setattr(poller_handler, "_prove_roles_anywhere_identity", _boom)
    monkeypatch.setattr(
        poller_handler,
        "list_allowlisted_installs",
        lambda: pytest.fail("install work reached before the proof"),
    )
    with pytest.raises(RuntimeError, match="proof ran"):
        poller_handler.handler({}, None)


def test_identity_proof_rejects_malformed_expected_arn(monkeypatch):
    """An unsubstituted placeholder or mangled ARN must be an actionable
    ValueError (still logged + raised), not a cryptic IndexError."""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/etc/grug-aws/config")
    monkeypatch.setenv("GRUG_RA_ROLE_ARN", "RA_ROLE_ARN_PLACEHOLDER")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    import boto3

    monkeypatch.setattr(
        boto3,
        "client",
        lambda s: type("S", (), {"get_caller_identity": lambda self: {"Arn": "x"}})(),
    )
    import pytest as _pytest

    import poller_handler as ph

    with _pytest.raises(ValueError, match="not an IAM role ARN"):
        ph._prove_roles_anywhere_identity()


def test_identity_proof_asserts_the_expected_role(monkeypatch):
    """Peer review (confirmed 3x): a wrong-but-VALID identity - swapped
    SSM ARN, ambient instance profile - must FAIL the proof, not pass
    observationally."""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/etc/grug-aws/config")
    monkeypatch.setenv("GRUG_RA_ROLE_ARN", "arn:aws:iam::111122223333:role/ra-grug")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    import boto3

    class _WrongSts:
        def get_caller_identity(self):
            return {
                "Arn": "arn:aws:sts::999988887777:assumed-role/other-role/x",
                "Account": "999988887777",
            }

    monkeypatch.setattr(boto3, "client", lambda service: _WrongSts())
    with pytest.raises(RuntimeError, match="wrong AWS identity"):
        poller_handler._prove_roles_anywhere_identity()

    class _RightSts:
        def get_caller_identity(self):
            return {
                "Arn": "arn:aws:sts::111122223333:assumed-role/ra-grug/session1",
                "Account": "111122223333",
            }

    monkeypatch.setattr(boto3, "client", lambda service: _RightSts())
    poller_handler._prove_roles_anywhere_identity()  # must not raise


def test_smoke_mode_proves_identity_store_and_token_then_stops(monkeypatch):
    """The deploy's poller-smoke job proves the image boots with its Roles
    Anywhere identity, store access and a GitHub App token. Running the full
    poll there took 4-7 minutes against a 5-minute wait and failed a deploy
    on 2026-10-05. Smoke mode does the proofs and skips every pass."""
    monkeypatch.setenv("GRUG_POLLER_SMOKE", "1")
    calls = []
    monkeypatch.setattr(poller_handler, "_prove_roles_anywhere_identity", lambda: calls.append("identity"))
    monkeypatch.setattr(poller_handler, "list_allowlisted_installs", lambda: calls.append("store") or [111])
    monkeypatch.setattr(poller_handler, "with_install_token_retry", lambda iid, fn, **_: calls.append(("token", iid)) or fn("tok"))

    def boom(*a, **k):
        raise AssertionError("smoke mode must not run the poll passes")

    monkeypatch.setattr(poller_handler, "_reaction_poll_pass", boom)
    out = poller_handler.handler({}, None)
    assert calls == ["identity", "store", ("token", 111)]
    assert out["smoke"] == "ok"
