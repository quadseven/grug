"""Tests for webhook → persona dispatcher.

Covers routing decisions, payload-shape gates, allowlist gating, and
installation event handling. TPM evaluator + install_store are
patched.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import personas.tpm.persona  # noqa: F401 — register submodule for patch path
import pytest
from dispatcher import dispatch
from dispatcher import _ensure_enforcement_on_pr as _real_ensure_enforcement_on_pr
from dispatcher import _recheck_chief_for_ticket as _real_recheck_chief_for_ticket
from personas import registry as persona_registry


def test_unknown_event_no_op():
    out = dispatch("issues", {})
    assert out["status"] == "no_op"


def test_pull_request_review_placeholder():
    out = dispatch("pull_request_review", {})
    assert out["status"] == "no_op" and "code-reviewer" not in out["reason"]


def test_installation_repositories_no_id_skips():
    out = dispatch("installation_repositories", {})
    assert out["status"] == "skip"


def test_installation_repositories_removed_no_ops():
    """grug#833 out of scope: a removed repo's ruleset goes with it."""
    payload = {
        "action": "removed",
        "installation": {"id": 555},
        "repositories_removed": [{"id": 1, "full_name": "quadseven/gone"}],
    }
    with patch("dispatcher._enforce_on_repos") as mock_enforce:
        out = dispatch("installation_repositories", payload)
    assert out["status"] == "no_op"
    mock_enforce.assert_not_called()


def test_installation_repositories_added_enforces_exactly_those_repos():
    """grug#833: a repo added to an EXISTING install used to sit ungated -
    dispatcher no-op'd this event entirely and only a persona toggle ever
    called `_enforce_on_repos`. Live 2026-08-08: a private fleet repo was
    ungated for >1h until the enforcement-gap monitor fired."""
    payload = {
        "action": "added",
        "installation": {"id": 555},
        "repositories_added": [
            {"id": 1, "full_name": "quadseven/new-repo", "default_branch": "main"},
        ],
        "repositories_removed": [],
    }
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._enforce_on_repos") as mock_enforce:
        out = dispatch("installation_repositories", payload)
    assert out["status"] == "recorded" and out["action"] == "repositories_added"
    mock_enforce.assert_called_once_with(555, payload["repositories_added"])


def test_installation_repositories_added_skips_non_allowlisted():
    """Same defense-in-depth allowlist gate as the `installation` created
    path (Slice 5 #26) - a non-allowlisted install's added repos are never
    auto-enforced."""
    payload = {
        "action": "added",
        "installation": {"id": 555},
        "repositories_added": [{"id": 1, "full_name": "quadseven/new-repo"}],
    }
    with patch("dispatcher.is_install_allowlisted", return_value=False), \
         patch("dispatcher._enforce_on_repos") as mock_enforce:
        out = dispatch("installation_repositories", payload)
    assert out["status"] == "recorded"
    mock_enforce.assert_not_called()


def test_pull_request_skip_personas_omits_named_persona_only(monkeypatch):
    """grug#947: the reconciler passes skip_personas for a persona whose
    check-run already exists on this head SHA - dispatch must skip
    exactly that one and still run everything else enabled, never both
    or neither."""
    import personas.code_reviewer.webhook_dispatch

    mock_tpm_eval = MagicMock(return_value=type("R", (), {"passed": True})())
    mock_tpm_pub = MagicMock(return_value={"persona": "tpm", "result": "pass"})
    mock_cr_dispatch = MagicMock(return_value={"persona": "code_reviewer", "result": "queued"})
    monkeypatch.setattr(
        personas.code_reviewer.webhook_dispatch, "dispatch_pull_request", mock_cr_dispatch,
    )
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch(
             "dispatcher.get_repo_config",
             return_value=_repo_cfg("tpm", "code_reviewer"),
         ), \
         patch("personas.tpm.persona.evaluate_pull_request", mock_tpm_eval), \
         patch("personas.tpm.persona.publish_tpm_evaluation", mock_tpm_pub):
        out = dispatch(
            "pull_request", _full_pr_payload(), skip_personas=frozenset({"tpm"}),
        )

    assert out["status"] == "dispatched"
    keys = {p["persona"] for p in out["personas"]}
    assert keys == {"code_reviewer"}, "tpm must be skipped, code_reviewer must still run"
    mock_tpm_eval.assert_not_called()
    mock_cr_dispatch.assert_called_once()


def test_pull_request_unhandled_action_skips():
    payload = {"action": "labeled", "pull_request": {}, "repository": {}}
    out = dispatch("pull_request", payload)
    assert out["status"] == "no_op" and "labeled" in out["reason"]


def test_pull_request_incomplete_payload_skips():
    payload = {"action": "opened", "pull_request": {}, "repository": {}, "installation": {}}
    out = dispatch("pull_request", payload)
    assert out["status"] == "skip" and out["reason"] == "incomplete_payload"


def test_pull_request_ensures_enforcement():
    """The first PR on a repo enrolled while empty is the moment the repo
    provably has commits - the handler ensures the enforcement gate then
    (idempotent when it already exists)."""
    cfg = _repo_cfg("tpm")
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=cfg), \
         patch("dispatcher._ensure_enforcement_on_pr") as mock_ensure, \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub:
        mock_eval.return_value = type("R", (), {"passed": True})()
        _mock_pub.return_value = {"persona": "tpm", "result": "pass"}
        dispatch("pull_request", _full_pr_payload())
    mock_ensure.assert_called_once_with(
        999, 7777, "quadseven", "infra", "main", repo_config=cfg,
    )


def test_pull_request_skips_enforcement_when_no_repo_id():
    """No repository.id -> no enforcement ensure (can't key the store)."""
    payload = _full_pr_payload()
    payload["repository"]["owner"]["login"] = "o"
    payload["repository"]["name"] = "r"
    del payload["repository"]["id"]
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config") as mock_cfg, \
         patch("dispatcher._ensure_enforcement_on_pr") as mock_ensure, \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub, \
         patch("async_dispatch.enqueue_elder_review", return_value=True):
        mock_eval.return_value = type("R", (), {"passed": True})()
        _mock_pub.return_value = {"persona": "tpm", "result": "pass"}
        dispatch("pull_request", payload)
    mock_cfg.assert_not_called()
    mock_ensure.assert_not_called()


@pytest.fixture(autouse=True)
def _fresh_enforcement_memo(monkeypatch):
    """Each test starts with no confirmed repos and a healthy budget."""
    import dispatcher

    monkeypatch.setattr(dispatcher, "_enforcement_confirmed_at", {})
    monkeypatch.setattr("github_budget.budget_is_low", lambda install_id: False)


def _run_ensure(state, *, cfg=None, times=1):
    """Run the PR-event ensure `times` times with ensure_enforcement
    returning `state`; returns the ensure mock."""
    with patch("dispatcher.get_repo_config", return_value=cfg or {}), \
         patch("github_app_auth.with_install_token_retry") as mock_retry, \
         patch("enforcement.ensure_enforcement", return_value=state) as mock_ensure:
        mock_retry.side_effect = lambda install_id, fn, **_: fn("tok")
        for _ in range(times):
            _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
    return mock_ensure


def test_ensure_enforcement_on_pr_runs_once_per_repo_within_the_memo_window():
    """Every PR event re-read the repo's rulesets to confirm a gate that was
    already there. Once Grug-managed, later events skip the reads."""
    mock_ensure = _run_ensure("grug_managed", times=2)
    mock_ensure.assert_called_once_with("tok", "o", "r", "main", 1, 2)


@pytest.mark.parametrize("state", ["none", "permission_denied", "external"])
def test_ensure_enforcement_on_pr_never_memoizes_an_unenforced_state(state):
    """Only a real Grug-managed gate is a confirmation."""
    assert _run_ensure(state, times=2).call_count == 2


def test_ensure_enforcement_on_pr_retries_after_a_failure():
    """A failed ensure is not a confirmation: the next event tries again."""
    with patch("dispatcher.get_repo_config", return_value={}), \
         patch("github_app_auth.with_install_token_retry") as mock_retry:
        mock_retry.side_effect = RuntimeError("boom")
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
    assert mock_retry.call_count == 2


def test_ensure_enforcement_on_pr_rechecks_after_a_config_change():
    """A changed repo config (persona modes live there) drops the record."""
    _run_ensure("grug_managed", cfg={"tpm_enabled": True})
    assert _run_ensure("grug_managed", cfg={"tpm_enabled": True, "x": 1}).call_count == 1


def test_repository_ruleset_event_clears_the_memo():
    """Any ruleset change makes a recorded confirmation stale."""
    import dispatcher

    _run_ensure("grug_managed")
    assert (1, 2) in dispatcher._enforcement_confirmed_at
    dispatch("repository_ruleset", {
        "action": "edited",
        "installation": {"id": 1},
        "repository": {"id": 2, "name": "r", "owner": {"login": "o"}},
        "repository_ruleset": {"id": 9, "name": "anything"},
    })
    assert (1, 2) not in dispatcher._enforcement_confirmed_at
    assert _run_ensure("grug_managed").call_count == 1


def test_repository_ruleset_event_invalidates_shared_enforcement_cache(monkeypatch):
    """Any repository_ruleset webhook invalidates the shared grug_kv enforcement
    cache for that repo_id, and ignores store hiccups (DatabaseUrlMissingError /
    psycopg.Error) without breaking webhook handling."""
    import dispatcher
    import psycopg
    from adapters.pg_base import DatabaseUrlMissingError

    deleted: list[tuple[int, int]] = []
    monkeypatch.setattr(
        dispatcher,
        "delete_install_enforcement_cache",
        lambda iid, rid=None: deleted.append((iid, rid)),
    )
    payload = {
        "action": "edited",
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "r", "owner": {"login": "o"}},
        "repository_ruleset": {"id": 9, "name": "anything"},
    }
    out = dispatch("repository_ruleset", payload)
    assert out["status"] == "no_op"
    assert deleted == [(11, 22)]

    for exc in (DatabaseUrlMissingError("missing"), psycopg.OperationalError("down")):
        monkeypatch.setattr(
            dispatcher,
            "delete_install_enforcement_cache",
            lambda _iid, _rid=None, _exc=exc: (_ for _ in ()).throw(_exc),
        )
        out = dispatch("repository_ruleset", payload)
        assert out["status"] == "no_op"


def test_failed_heal_clears_the_memo():
    import dispatcher

    _run_ensure("grug_managed")
    with patch("github_app_auth.with_install_token_retry", side_effect=RuntimeError("boom")):
        dispatcher._heal_enforcement_on_repo(1, 2, "o", "r", "main", 9)
    assert (1, 2) not in dispatcher._enforcement_confirmed_at


def test_low_budget_still_enforces_a_repo_never_confirmed(monkeypatch):
    """A deferral must never leave an unconfirmed repo ungated."""
    monkeypatch.setattr("github_budget.budget_is_low", lambda install_id: True)
    assert _run_ensure("none").call_count == 1


def test_low_budget_defers_a_repo_already_confirmed(monkeypatch):
    """Below the non-urgent share of the budget, a repo already seen
    Grug-managed waits once its record lapses, so reviews keep the calls."""
    import dispatcher

    _run_ensure("grug_managed")
    dispatcher._enforcement_confirmed_at[(1, 2)] = (
        dispatcher._enforcement_confirmed_at[(1, 2)][0] - dispatcher._ENFORCEMENT_CONFIRM_TTL_S - 1,
        dispatcher._enforcement_confirmed_at[(1, 2)][1],
    )
    monkeypatch.setattr("github_budget.budget_is_low", lambda install_id: True)
    assert _run_ensure("grug_managed").call_count == 0


def test_ensure_enforcement_on_pr_skips_when_tpm_disabled():
    """Operator opt-out (tpm disabled) -> never gate the repo."""
    with patch("dispatcher.get_repo_config", return_value={"tpm_enabled": False}), \
         patch("github_app_auth.with_install_token_retry") as mock_retry:
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
    mock_retry.assert_not_called()


def test_ensure_enforcement_on_pr_skips_when_force_disabled():
    """Escape hatch (force_disable_enforcement) -> never gate the repo."""
    with patch("dispatcher.get_repo_config", return_value={"force_disable_enforcement": True}), \
         patch("github_app_auth.with_install_token_retry") as mock_retry:
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
    mock_retry.assert_not_called()


def test_ensure_enforcement_on_pr_calls_ensure():
    """Happy path: token minted, ensure_enforcement runs, never raises."""
    with patch("dispatcher.get_repo_config", return_value={}), \
         patch("github_app_auth.with_install_token_retry") as mock_retry, \
         patch("enforcement.ensure_enforcement") as mock_ensure:
        mock_retry.side_effect = lambda install_id, fn, **_: fn("tok")
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")
    mock_ensure.assert_called_once_with("tok", "o", "r", "main", 1, 2)


def test_ensure_enforcement_on_pr_failure_does_not_raise():
    """A token/API failure here must not block the persona reviews."""
    with patch("dispatcher.get_repo_config", return_value={}), \
         patch("github_app_auth.with_install_token_retry", side_effect=RuntimeError("boom")):
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")  # must not raise


def test_ensure_enforcement_on_pr_store_outage_skips_silently():
    """A config-store outage fails open: skip the ensure, never block reviews."""
    from psycopg import Error as PsycopgError

    with patch("dispatcher.get_repo_config", side_effect=PsycopgError("conn down")), \
         patch("github_app_auth.with_install_token_retry") as mock_retry:
        _real_ensure_enforcement_on_pr(1, 2, "o", "r", "main")  # must not raise
    mock_retry.assert_not_called()


def _full_pr_payload(with_walkthrough_label: bool = False):
    pr = {
        "number": 42,
        "body": "## Why\nbecause we need it badly\n## Acceptance criteria\n- a\n- b\n- c\n## Out of scope\nx\nSize: S\ncloses #1",
        "head": {"sha": "abc123def456"},
    }
    if with_walkthrough_label:
        pr["labels"] = [{"name": "grug:walkthrough"}]
    return {
        "action": "opened",
        "pull_request": pr,
        "repository": {"id": 7777, "name": "infra", "owner": {"login": "quadseven"}, "full_name": "quadseven/infra"},
        "installation": {"id": 999},
    }


_ALL_PERSONA_KEYS = (
    "tpm",
    "code_reviewer",
    "guard",
    "warder",
    "sentinel",
    "pulse",
    "smasher",
    "walkthrough",
)


def _repo_cfg(*enabled: str, **overrides: object) -> dict:
    """Build a repo-config dict enabling only the named persona keys."""
    cfg: dict = {f"{key}_enabled": key in enabled for key in _ALL_PERSONA_KEYS}
    cfg.update(overrides)
    return cfg


def test_pull_request_dispatches_when_allowlisted():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub:
        mock_eval.return_value = type("R", (), {"passed": True})()
        _mock_pub.return_value = {"persona": "tpm", "result": "pass"}
        out = dispatch("pull_request", _full_pr_payload())
    assert out["status"] == "dispatched"
    assert len(out["personas"]) == 1
    assert out["personas"][0]["persona"] == "tpm"
    assert out["personas"][0]["result"] == "pass"
    mock_eval.assert_called_once()


def test_pull_request_no_op_when_all_personas_disabled():
    """Per-repo opt-out — all personas disabled short-circuits AFTER
    allowlist with `no_op`. Previously only TPM existed; now an opt-out
    must cover both."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg()), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub:
        out = dispatch("pull_request", _full_pr_payload())
    assert out["status"] == "no_op" and "all personas disabled" in out["reason"]
    mock_eval.assert_not_called()


def test_pull_request_fail_propagates():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub:
        mock_eval.return_value = type("R", (), {"passed": False})()
        _mock_pub.return_value = {"persona": "tpm", "result": "fail"}
        out = dispatch("pull_request", _full_pr_payload())
    assert out["personas"][0]["result"] == "fail"


def test_pull_request_blocked_when_not_allowlisted():
    """Defense-in-depth: non-allowlisted installs no_op silently and
    NEVER reach the TPM evaluator (no GitHub API call, no check-run)."""
    with patch("dispatcher.is_install_allowlisted", return_value=False), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as _mock_pub:
        out = dispatch("pull_request", _full_pr_payload())
    assert out["status"] == "no_op" and "not allowlisted" in out["reason"]
    mock_eval.assert_not_called()


def test_pull_request_publish_failure_surfaces_sentinel():
    """Since #550, publish_tpm_evaluation never raises on a failed
    publish — the shared seam classifies the failure (any exception in
    the token/POST chain, not just httpx shapes), records the honest
    errored Activity row, and returns the "publish_failed" sentinel.
    The dispatch must surface it per-persona without short-circuiting."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "publish_failed"}):
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    # Publish failure no longer short-circuits the whole dispatcher —
    # it's recorded per-persona so the other persona can still run.
    assert out["status"] == "dispatched"
    assert out["personas"][0] == {"persona": "tpm", "result": "publish_failed"}


def test_pull_request_publish_failure_skips_ticket_compliance():
    """Pre-#550 a failed publish raised past the ticket-compliance
    advisory block, so the advisory never ran on that path. The seam
    migration must preserve that flow: publish_failed -> return
    immediately, run_ticket_compliance never called."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "publish_failed"}), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance") as mock_compliance:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    assert out["personas"][0] == {"persona": "tpm", "result": "publish_failed"}
    mock_compliance.assert_not_called()


def test_pull_request_publish_unexpected_raise_hits_final_guard():
    """The httpx-shaped catch around publish is gone (#550) — an
    UNEXPECTED raise from publish_tpm_evaluation (a bug, not a publish
    failure: those are classified inside the seam) must still be
    contained by the final guard, not propagate into main.py."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               side_effect=RuntimeError("seam contract bug")):
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    assert out["status"] == "dispatched"
    assert out["personas"][0] == {"persona": "tpm", "result": "unhandled_error"}


def test_pull_request_dispatches_all_personas_independently():
    """Acceptance criterion (#185): the personas run on the same event,
    producing independent verdicts. All must appear in the results
    list. Order: TPM first, Elder second, Guard third (#466), Smasher
    fourth (#469), Teller fifth (#554) - Warder/Pulse are filtered by
    `actions`/`events`, not by this test's universal enable patch."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review", return_value=True) as mock_enq, \
         patch("async_dispatch.enqueue_guard_review", return_value=True) as mock_guard_enq, \
         patch("async_dispatch.enqueue_smasher_review", return_value=True) as mock_smasher_enq, \
         patch("async_dispatch.enqueue_walkthrough_review", return_value=True) as mock_teller_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload(with_walkthrough_label=True))

    assert out["status"] == "dispatched"
    assert len(out["personas"]) == 5
    assert out["personas"][0]["persona"] == "tpm"
    # Elder + Guard + Smasher + Teller are OFFLOADED (#272/#466/#469/#554): the sync path enqueues.
    assert out["personas"][1] == {"persona": "code_reviewer", "result": "queued"}
    assert out["personas"][2] == {"persona": "guard", "result": "queued"}
    assert out["personas"][3] == {"persona": "smasher", "result": "queued"}
    assert out["personas"][4] == {"persona": "walkthrough", "result": "queued"}
    mock_enq.assert_called_once()
    mock_guard_enq.assert_called_once()
    mock_teller_enq.assert_called_once()
    mock_smasher_enq.assert_called_once()


def test_pull_request_walkthrough_opt_in_required_without_label():
    """Walkthrough requires the grug:walkthrough label on the PR.
    Without it, the persona returns opt_in_required instead of queued."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review", return_value=True), \
         patch("async_dispatch.enqueue_guard_review", return_value=True), \
         patch("async_dispatch.enqueue_smasher_review", return_value=True), \
         patch("async_dispatch.enqueue_walkthrough_review", return_value=True) as mock_teller_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        # No label = opt_in_required
        out = dispatch("pull_request", _full_pr_payload(with_walkthrough_label=False))

    assert out["status"] == "dispatched"
    # TPM runs, Elder/Guard/Smasher run, but walkthrough requires opt-in
    assert out["personas"][0]["persona"] == "tpm"
    assert out["personas"][1] == {"persona": "code_reviewer", "result": "queued"}
    assert out["personas"][2] == {"persona": "guard", "result": "queued"}
    assert out["personas"][3] == {"persona": "smasher", "result": "queued"}
    assert out["personas"][4] == {"persona": "walkthrough", "result": "opt_in_required"}
    # enqueue_walkthrough_review should NOT have been called
    mock_teller_enq.assert_not_called()


def test_pull_request_tpm_failure_does_not_skip_elder_enqueue():
    """One persona failing must not skip the other — independence is
    the load-bearing property. With #272, "Elder runs" means "Elder is
    enqueued": a TPM publish failure must not stop the self-invoke."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "publish_failed"}), \
         patch("async_dispatch.enqueue_elder_review", return_value=True) as mock_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    # TPM publish failed → recorded but did not skip the dispatcher.
    assert out["personas"][0] == {"persona": "tpm", "result": "publish_failed"}
    # Elder still enqueued.
    mock_enq.assert_called_once()
    assert out["personas"][1] == {"persona": "code_reviewer", "result": "queued"}


def test_pull_request_tpm_evaluator_exception_does_not_skip_elder_enqueue():
    """An unhandled exception in `evaluate_pull_request` (TPM evaluator
    bug) must not propagate up `_handle_pull_request` and skip the Elder
    enqueue. The broad final guard in personas/tpm/webhook_dispatch.py
    catches it (moved from the old dispatcher._dispatch_tpm, #465)."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request",
               side_effect=RuntimeError("evaluator regression")), \
         patch("async_dispatch.enqueue_elder_review", return_value=True) as mock_enq:
        out = dispatch("pull_request", _full_pr_payload())

    # TPM unhandled — but Elder still enqueued.
    assert out["personas"][0] == {"persona": "tpm", "result": "unhandled_error"}
    mock_enq.assert_called_once()
    assert out["personas"][1] == {"persona": "code_reviewer", "result": "queued"}


def test_pull_request_elder_enqueue_failure_does_not_skip_tpm_status():
    """Inverse: a failed Elder ENQUEUE (rare Lambda throttle) must not
    corrupt the TPM result. Elder's status becomes `enqueue_failed`; the
    sync path does NOT fall back to a synchronous Elder run (that would
    re-block the <10s ACK guarantee, #272)."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review", return_value=False):
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    assert out["personas"][0]["result"] == "pass"  # TPM unaffected
    assert out["personas"][1] == {
        "persona": "code_reviewer", "result": "enqueue_failed",
    }


def test_pull_request_durable_enqueue_error_propagates_for_retry():
    """A failed durable handoff must become a non-2xx webhook response."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=False,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation") as mock_pub, \
         patch("async_dispatch.enqueue_elder_review",
               side_effect=RuntimeError("durable queue unavailable")), \
         patch("async_dispatch.enqueue_guard_review", return_value=True), \
         patch("async_dispatch.enqueue_smasher_review", return_value=True), \
         patch("async_dispatch.enqueue_walkthrough_review", return_value=True):
        mock_eval.return_value = type("R", (), {"passed": True})()
        mock_pub.return_value = {"persona": "tpm", "result": "pass"}
        with pytest.raises(RuntimeError, match="durable queue unavailable"):
            dispatch("pull_request", _full_pr_payload(), delivery_id="retry-me")

    # Isolation is preserved: inline TPM still completed before the handoff
    # error was re-raised to the HTTP boundary.
    mock_pub.assert_called_once()


def test_pull_request_threads_delivery_id_to_enqueue():
    """The X-GitHub-Delivery id must reach the enqueue so the async
    worker can key its idempotency claim on it (#272)."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg(
             *_ALL_PERSONA_KEYS, code_reviewer_blocking=True,
         )), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review", return_value=True) as mock_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        dispatch("pull_request", _full_pr_payload(), delivery_id="deliv-abc")

    _, kwargs = mock_enq.call_args
    assert kwargs["delivery_id"] == "deliv-abc"
    assert kwargs["blocking"] is True  # plumbed from code_reviewer_blocking


def test_pull_request_missing_repo_id_runs_elder_and_tpm():
    """With Elder's missing_repo_policy now "enabled", a payload missing `repo_id`
    (a shape glitch) no longer skips Elder: both Chief (TPM) and Elder dispatch
    via the enabled default (`_handle_pull_request` line ~304). Elder enqueues
    with blocking=blocking_default (True) since there's no repo config to read.
    It degrades to neutral downstream if it cannot fetch the diff (fail-open)."""
    payload = _full_pr_payload()
    payload["repository"].pop("id", None)

    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config") as mock_cfg, \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review") as mock_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", payload)

    mock_cfg.assert_not_called()
    personas_ran = [p["persona"] for p in out["personas"]]
    assert "tpm" in personas_ran
    assert "code_reviewer" in personas_ran
    mock_enq.assert_called_once()
    # Assert the blocking contract, not just the enqueue: with no repo config to
    # read, Elder must dispatch at blocking_default (True), not silently non-blocking.
    assert mock_enq.call_args.kwargs.get("blocking") is True


def test_pull_request_code_reviewer_disabled_skips_only_elder():
    """When `code_reviewer_enabled=False`, the Elder dispatch is skipped
    but TPM still runs (and vice versa)."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("async_dispatch.enqueue_elder_review") as mock_enq:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    assert len(out["personas"]) == 1
    assert out["personas"][0]["persona"] == "tpm"
    mock_enq.assert_not_called()


def test_installation_created_records_row():
    payload = {
        "action": "created",
        "installation": {
            "id": 555,
            "account": {"login": "quadseven", "type": "User", "id": 100},
        },
        "sender": {"id": 100, "login": "quadseven"},
    }
    with patch("dispatcher.record_installation") as mock_rec, \
         patch("dispatcher.is_install_allowlisted", return_value=False):
        out = dispatch("installation", payload)
    assert out["status"] == "recorded" and out["action"] == "created"
    mock_rec.assert_called_once_with(
        install_id=555, account_login="quadseven", account_type="User",
        installed_by_user_id=100,
    )


def test_installation_created_org_uses_sender_id():
    """Org installs: installed_by must be the human sender, not the org."""
    payload = {
        "action": "created",
        "installation": {
            "id": 555,
            "account": {"login": "acme-org", "type": "Organization", "id": 9},
        },
        "sender": {"id": 100, "login": "alice"},
    }
    with patch("dispatcher.record_installation") as mock_rec, \
         patch("dispatcher.is_install_allowlisted", return_value=False):
        dispatch("installation", payload)
    assert mock_rec.call_args.kwargs["installed_by_user_id"] == 100


def test_installation_deleted_removes_row():
    payload = {"action": "deleted", "installation": {"id": 555}}
    with patch("dispatcher.delete_installation") as mock_del:
        out = dispatch("installation", payload)
    assert out["status"] == "recorded" and out["action"] == "deleted"
    mock_del.assert_called_once_with(555)


def test_installation_no_id_skips():
    out = dispatch("installation", {"action": "created", "installation": {}})
    assert out["status"] == "skip"


def test_installation_unhandled_action():
    out = dispatch("installation", {"action": "suspend", "installation": {"id": 1}})
    assert out["status"] == "no_op" and "suspend" in out["reason"]


# Codex post-review #51 — preserve installer on perm-accept / unsuspend


def test_new_permissions_accepted_preserves_existing_installer():
    payload = {
        "action": "new_permissions_accepted",
        "installation": {
            "id": 555,
            "account": {"login": "acme-org", "type": "Organization", "id": 9},
        },
        "sender": {"id": 999, "login": "different-admin"},  # NOT original installer
    }
    with patch("dispatcher.get_installation", return_value={"PK": "INST#555"}), \
         patch("dispatcher.record_installation") as mock_rec:
        out = dispatch("installation", payload)
    assert out["status"] == "no_op" and "preserved" in out["reason"]
    mock_rec.assert_not_called()


def test_unsuspend_preserves_existing_installer():
    payload = {
        "action": "unsuspend",
        "installation": {"id": 555, "account": {"login": "acme", "type": "User", "id": 1}},
        "sender": {"id": 999, "login": "another-user"},
    }
    with patch("dispatcher.get_installation", return_value={"PK": "INST#555"}), \
         patch("dispatcher.record_installation") as mock_rec:
        out = dispatch("installation", payload)
    assert out["status"] == "no_op"
    mock_rec.assert_not_called()


def test_new_permissions_accepted_backfills_when_no_existing_row():
    """Edge case: missed the `created` event somehow → record now."""
    payload = {
        "action": "new_permissions_accepted",
        "installation": {"id": 555, "account": {"login": "alice", "type": "User", "id": 100}},
        "sender": {"id": 100, "login": "alice"},
    }
    with patch("dispatcher.get_installation", return_value=None), \
         patch("dispatcher.record_installation") as mock_rec:
        out = dispatch("installation", payload)
    assert out["status"] == "recorded" and "backfill" in out["action"]
    mock_rec.assert_called_once()


# ── repository_ruleset (self-healing) ───────────────────────────────


def _ruleset_deleted_payload(
    *,
    ruleset_name: str = "Grug - TPM Enforcement",
    ruleset_id: int = 42,
    install_id: int = 999,
    repo_id: int = 7777,
    repo_full_name: str = "quadseven/infra",
    default_branch: str = "main",
):
    return {
        "action": "deleted",
        "repository_ruleset": {"id": ruleset_id, "name": ruleset_name},
        "repository": {
            "id": repo_id,
            "name": repo_full_name.split("/")[1],
            "full_name": repo_full_name,
            "owner": {"login": repo_full_name.split("/")[0]},
            "default_branch": default_branch,
        },
        "installation": {"id": install_id},
    }


def test_repository_ruleset_non_delete_action_noop():
    out = dispatch("repository_ruleset", {"action": "created", "repository_ruleset": {"id": 1, "name": "x"}})
    assert out["status"] == "no_op"


def test_repository_ruleset_non_grug_ruleset_noop():
    payload = _ruleset_deleted_payload(ruleset_name="CI Required")
    out = dispatch("repository_ruleset", payload)
    assert out["status"] == "no_op" and "not grug-managed" in out["reason"]


def test_repository_ruleset_heals_when_tpm_enabled():
    payload = _ruleset_deleted_payload()
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={
             "tpm_enabled": True, "enforcement_ruleset_id": 42,
             "force_disable_enforcement": False,
         }), \
         patch("dispatcher._heal_enforcement_on_repo") as mock_heal:
        out = dispatch("repository_ruleset", payload)
    assert out["status"] == "healed"
    mock_heal.assert_called_once()


def test_repository_ruleset_skips_when_not_allowlisted():
    payload = _ruleset_deleted_payload()
    with patch("dispatcher.is_install_allowlisted", return_value=False):
        out = dispatch("repository_ruleset", payload)
    assert out["status"] == "no_op" and "not allowlisted" in out["reason"]


def test_repository_ruleset_skips_when_tpm_disabled():
    payload = _ruleset_deleted_payload()
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={"tpm_enabled": False}):
        out = dispatch("repository_ruleset", payload)
    assert out["status"] == "no_op" and "tpm disabled" in out["reason"]


def test_repository_ruleset_skips_when_force_disable():
    payload = _ruleset_deleted_payload()
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={
             "tpm_enabled": True, "enforcement_ruleset_id": 42,
             "force_disable_enforcement": True,
         }):
        out = dispatch("repository_ruleset", payload)
    assert out["status"] == "no_op" and "force_disable" in out["reason"]


def test_pull_request_publish_success_runs_ticket_compliance():
    """Positive twin of the skip test above: the #550 early return made
    the #529 advisory invocation CONDITIONAL, and the advisory block
    swallows its own errors - an inverted sentinel comparison would
    silently kill compliance comments forever with no error anywhere.
    Pin that a clean publish still invokes run_ticket_compliance."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=_repo_cfg("tpm")), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn, **_: fn("tok")), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance",
               return_value={"status": "ok"}) as mock_compliance:
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload())

    assert out["personas"][0] == {"persona": "tpm", "result": "pass"}
    mock_compliance.assert_called_once()


# --- reply-mined learnings inbound handler (#670, ADR-0020) -----------------

def _review_reply_payload(**over):
    p = {
        "action": "created",
        "comment": {
            "id": 5001,
            "in_reply_to_id": 4000,
            "body": "we always prefer early returns here, monitoring tracks the codes",
            "user": {"login": "dev", "type": "User"},
        },
        "pull_request": {"number": 42, "user": {"login": "dev"}},
        "repository": {"id": 7777, "name": "infra", "owner": {"login": "quadseven"},
                       "full_name": "quadseven/infra"},
        "installation": {"id": 999},
        "sender": {"login": "dev"},
    }
    for k, v in over.items():
        if k in ("comment", "pull_request", "sender") and isinstance(v, dict):
            p[k] = {**p[k], **v}
        else:
            p[k] = v
    return p


def _maintainer_reply(payload, commits=frozenset({"lane-app[bot]"})):
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._actor_permission", return_value="admin"), \
         patch("dispatcher._pr_commit_logins", return_value=commits), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    return out, mock_enq


def test_review_reply_pr_author_cannot_teach_even_with_admin():
    # #1571: the reviewed must not teach the reviewer, whatever their role.
    out, mock_enq = _maintainer_reply(_review_reply_payload())
    assert out["status"] == "no_op" and "wrote this PR" in out["reason"]
    mock_enq.assert_not_called()


def test_review_reply_pr_author_check_ignores_login_case():
    out, mock_enq = _maintainer_reply(_review_reply_payload(sender={"login": "DEV"}))
    assert out["status"] == "no_op"
    mock_enq.assert_not_called()


def test_review_reply_commit_author_cannot_teach():
    out, mock_enq = _maintainer_reply(
        _review_reply_payload(sender={"login": "pusher"}),
        commits=frozenset({"pusher"}),
    )
    assert out["status"] == "no_op" and "wrote this PR" in out["reason"]
    mock_enq.assert_not_called()


def test_review_reply_is_refused_when_the_commits_cannot_be_read():
    out, mock_enq = _maintainer_reply(
        _review_reply_payload(sender={"login": "teammate"}), commits=None,
    )
    assert out == {"status": "skip", "reason": "pr_commits_unreadable"}
    mock_enq.assert_not_called()


def test_review_reply_app_sender_cannot_teach():
    out, mock_enq = _maintainer_reply(
        _review_reply_payload(sender={"login": "lane-app[bot]", "type": "Bot"}),
    )
    assert out == {"status": "no_op", "reason": "reply author is a bot"}
    mock_enq.assert_not_called()


def test_review_reply_with_no_reason_cannot_teach():
    out, mock_enq = _maintainer_reply(_review_reply_payload(
        sender={"login": "teammate"}, comment={"body": "not a bug"},
    ))
    assert out == {"status": "no_op", "reason": "reply gives no reason"}
    mock_enq.assert_not_called()


def test_review_reply_enqueues_for_write_author():
    # The reply's author has write perm -> enqueued, the reply author threaded
    # as the teacher. Since #1571 that author must not have written the PR, so
    # the sender is a maintainer on someone else's PR (the PR author's own
    # reply is refused: test_review_reply_pr_author_cannot_teach_even_with_admin).
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._pr_commit_logins", return_value=frozenset({"lane-app[bot]"})), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "admin"), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch(
            "pull_request_review_comment",
            _review_reply_payload(sender={"login": "teammate"}),
        )
    assert out == {"status": "enqueued", "kind": "learn"}
    kw = mock_enq.call_args.kwargs
    assert kw["repo"] == "quadseven/infra" and kw["parent_comment_id"] == 4000
    assert kw["comment_id"] == 5001 and kw["pr_number"] == 42
    assert kw["author"] == "teammate"  # the reply sender is the teacher


def test_review_reply_fork_author_without_write_is_blocked():
    # THE poisoning guard: a fork contributor IS the PR author on their own
    # fork PR but has only read access -> must NOT be able to teach.
    payload = _review_reply_payload(
        pull_request={"number": 42, "user": {"login": "forkuser"}},
        sender={"login": "forkuser"},
    )
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "read"), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    assert out["status"] == "no_op" and "lacks write perm" in out["reason"]
    mock_enq.assert_not_called()


def test_review_reply_not_a_reply_is_no_op():
    payload = _review_reply_payload(comment={"in_reply_to_id": None})
    with patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    assert out["status"] == "no_op" and out["reason"] == "not a reply"
    mock_enq.assert_not_called()


def test_review_reply_from_bot_is_ignored():
    payload = _review_reply_payload(comment={"user": {"login": "grug[bot]", "type": "Bot"}})
    with patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    assert out["status"] == "no_op" and out["reason"] == "reply author is a bot"
    mock_enq.assert_not_called()


def test_review_reply_from_non_collaborator_is_blocked():
    # sender != PR author, and the permission lookup returns "read".
    payload = _review_reply_payload(sender={"login": "randopublic"})
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "read"), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    assert out["status"] == "no_op" and "lacks write perm" in out["reason"]
    mock_enq.assert_not_called()


def test_review_reply_reviewer_disabled_is_no_op():
    # Gated on the REVIEWER persona (learnings feed Elder), not tpm.
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=False), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", _review_reply_payload())
    assert out["status"] == "no_op" and "code_reviewer disabled" in out["reason"]
    mock_enq.assert_not_called()


def test_review_reply_write_collaborator_enqueues():
    payload = _review_reply_payload(sender={"login": "teammate"})
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._pr_commit_logins", return_value=frozenset()), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "write"), \
         patch("rerun.enqueue_learn") as mock_enq:
        out = dispatch("pull_request_review_comment", payload)
    assert out == {"status": "enqueued", "kind": "learn"}
    mock_enq.assert_called_once()


def _decline_run(record, outcomes):
    payload = _review_reply_payload(sender={"login": "teammate", "type": "User"})
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._pr_commit_logins", return_value=frozenset({"coder"})), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "write"), \
         patch("adapters.install_store.get_comment_record", return_value=record), \
         patch("adapters.install_store.put_decline_outcome") as put_out, \
         patch("adapters.install_store.list_decline_outcomes", return_value=outcomes), \
         patch("adapters.install_store.put_rule_proposals") as put_props, \
         patch("rerun.enqueue_learn"):
        out = dispatch("pull_request_review_comment", payload)
    return out, put_out, put_props


def test_review_reply_keeps_a_decline_outcome_and_proposes_rules():
    record = {"finding_tags": {"rule_name": "magic-number", "category": "style"}}
    out, put_out, put_props = _decline_run(record, [])
    assert out == {"status": "enqueued", "kind": "learn"}
    repo, comment_id, outcome = put_out.call_args.args
    assert (repo, comment_id) == ("quadseven/infra", 5001)
    assert outcome["finding_class"] == "magic-number"
    assert outcome["declined_by"] == "teammate"
    assert outcome["pr_author"] == "dev" and outcome["commit_authors"] == ["coder"]
    put_props.assert_called_once_with([])


def test_review_reply_without_a_finding_record_keeps_no_outcome():
    out, put_out, put_props = _decline_run(None, [])
    assert out == {"status": "enqueued", "kind": "learn"}
    put_out.assert_not_called()
    put_props.assert_not_called()


def test_review_reply_enqueue_sqs_failure_is_skip_not_500():
    # A botocore/SQS send failure must return skip, never bubble to a 500.
    class _Boom(Exception):
        pass
    def _raise_enqueue(**kw):
        raise _Boom("sqs unavailable")
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._pr_commit_logins", return_value=frozenset()), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "write"), \
         patch("rerun.enqueue_learn", side_effect=_raise_enqueue):
        out = dispatch(
            "pull_request_review_comment",
            _review_reply_payload(sender={"login": "teammate"}),
        )
    assert out["status"] == "skip" and out["reason"] == "enqueue_failed"


# --- issues event: Chief's issue-time DoR surface ---------------------------
# Grug's FIRST non-PR review surface. These pin the gates, not the rendering
# (that lives in test_issue_dor.py) - a write-enabled surface reached by a
# public webhook has to fail CLOSED on every ambiguity.

def _issue_payload(**over):
    p = {
        "action": "opened",
        "issue": {"number": 7, "body": "bare"},
        "repository": {"id": 5, "name": "r", "owner": {"login": "o"}},
        "installation": {"id": 1},
    }
    p.update(over)
    return p


@pytest.mark.parametrize("action", ["closed", "labeled", "assigned", "deleted"])
def test_issues_only_gates_opened_and_edited(action):
    out = dispatch("issues", _issue_payload(action=action))
    assert out["status"] == "no_op" and "not gated" in out["reason"]


def test_issues_event_carrying_a_pull_request_is_refused():
    """An `issues` event never fires for a PR today. If GitHub ever changed
    that, commenting here would DOUBLE up with the PR-time DoR check."""
    out = dispatch("issues", _issue_payload(
        issue={"number": 7, "body": "x", "pull_request": {"url": "..."}}))
    assert out["status"] == "no_op" and "on a PR" in out["reason"]


def test_issues_requires_allowlisted_install():
    with patch("dispatcher.is_install_allowlisted", return_value=False):
        out = dispatch("issues", _issue_payload())
    assert out["status"] == "no_op" and "not allowlisted" in out["reason"]


def test_issues_missing_repo_id_fails_closed():
    """Chief's PR path treats a missing repo_id as ENABLED (a missing id
    must not skip DoR). This surface WRITES a public comment, so it fails
    the other way - defaulting a write ON for a malformed payload is the
    wrong direction."""
    with patch("dispatcher.is_install_allowlisted", return_value=True):
        out = dispatch("issues", _issue_payload(
            repository={"name": "r", "owner": {"login": "o"}}))
    assert out["status"] == "no_op" and "fails closed" in out["reason"]


def test_issues_is_off_unless_its_own_flag_is_on():
    """Must NOT ride `tpm_enabled`: Chief being on for pull requests cannot
    silently start commenting on every issue in the repo."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={"tpm_enabled": True}):
        out = dispatch("issues", _issue_payload())
    assert out["status"] == "no_op" and "issue_dor_enabled off" in out["reason"]


def test_issues_dispatches_when_flag_on():
    seen = {}

    def _run(token, owner, repo, number, body, *, fetch_facts, refresh_only):
        seen.update(owner=owner, repo=repo, number=number, body=body,
                    refresh_only=refresh_only, has_facts=callable(fetch_facts))
        return {"status": "ok", "reason": "advisory posted"}

    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={"issue_dor_enabled": True}), \
         patch("personas.tpm.issue_dor.run_issue_dor", _run), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda iid, fn, **_: fn("tok")):
        out = dispatch("issues", _issue_payload())
    assert out["status"] == "ok"
    assert seen == {"owner": "o", "repo": "r", "number": 7, "body": "bare",
                    "refresh_only": False, "has_facts": True}


def test_issues_incomplete_payload_skips():
    out = dispatch("issues", _issue_payload(installation={}))
    assert out["status"] == "skip"


# --- sub_issues: a link changed, refresh the advisory (grug#1035) ------------

def _sub_payload(action):
    return {
        "action": action,
        "sub_issue": {"number": 7, "body": "child body"},
        "parent_issue": {"number": 3, "body": "parent body"},
        "repository": {"id": 5, "name": "r", "owner": {"login": "o"}},
        "installation": {"id": 1},
    }


@pytest.mark.parametrize("action,number,body", [
    ("parent_issue_added", 7, "child body"),
    ("parent_issue_removed", 7, "child body"),
    ("sub_issue_added", 3, "parent body"),
    ("sub_issue_removed", 3, "parent body"),
])
def test_sub_issues_refreshes_the_issue_whose_membership_changed(action, number, body):
    """The child's `epic` line clears or returns; the parent becomes or stops
    being an epic. Always refresh-only: a link event never starts a comment."""
    seen = {}

    def _run(token, owner, repo, n, b, *, fetch_facts, refresh_only):
        seen.update(number=n, body=b, refresh_only=refresh_only)
        return {"status": "ok", "reason": "advisory refreshed"}

    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={"issue_dor_enabled": True}), \
         patch("personas.tpm.issue_dor.run_issue_dor", _run), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda iid, fn, **_: fn("tok")):
        out = dispatch("sub_issues", _sub_payload(action))
    assert out["status"] == "ok"
    assert seen == {"number": number, "body": body, "refresh_only": True}


# --- a ticket gains or loses an epic: re-run Chief on the PRs naming it ------
# The `which epic` row is blocking, and its fix (link the ticket to an epic,
# or write `Part of #N` in it) changes the TICKET, not the PR. Without these
# triggers the PR keeps its red Chief until its body is edited or someone
# comments `/grug recheck`.

def _ticket_pr(number, body, sha):
    return {"number": number, "body": body, "head": {"sha": sha},
            "user": {"login": "someone"}}


def _ticket_recheck(event, payload, *, prs, issue_dor=False):
    """Dispatch with the open-PR list faked and Chief's recheck mocked.

    Returns (audit dict, run_chief_recheck mock)."""
    recheck = MagicMock(return_value=(MagicMock(passed=True), {"persona": "tpm", "result": "posted"}))
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher.get_repo_config",
               return_value={"issue_dor_enabled": issue_dor}), \
         patch("personas.tpm.issue_dor.run_issue_dor",
               return_value={"status": "ok", "reason": "advisory refreshed"}), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda iid, fn, **_: fn("tok")), \
         patch("chief_self_heal._list_recent_open_prs", return_value=prs), \
         patch("dispatcher.run_chief_recheck", recheck), \
         patch("dispatcher._recheck_chief_for_ticket",
               _real_recheck_chief_for_ticket):
        out = dispatch(event, payload)
    return out, recheck


def _child_linked_payload(child=42):
    return {
        "action": "parent_issue_added",
        "sub_issue": {"number": child, "body": "child body"},
        "parent_issue": {"number": 3, "body": "parent body"},
        "repository": {"id": 5, "name": "r", "owner": {"login": "o"}},
        "installation": {"id": 1},
    }


def test_sub_issues_rechecks_chief_on_the_pr_naming_the_ticket():
    prs = [_ticket_pr(7, "Refs #42", "a" * 40), _ticket_pr(8, "Refs #9", "b" * 40)]
    out, recheck = _ticket_recheck("sub_issues", _child_linked_payload(), prs=prs,
                                   issue_dor=True)
    recheck.assert_called_once()
    kwargs = recheck.call_args.kwargs
    assert kwargs["pr_number"] == 7 and kwargs["head_sha"] == "a" * 40
    assert kwargs["owner"] == "o" and kwargs["repo"] == "r"
    assert kwargs["pr_body"] == "Refs #42"
    # The advisory's own result is unchanged; the recheck rides alongside.
    assert out["status"] == "ok" and out["reason"] == "advisory refreshed"
    assert "rechecked 1" in out["chief_recheck"]


def test_sub_issues_parent_side_rechecks_prs_naming_the_new_epic():
    """`sub_issue_added` is delivered for the PARENT, which becomes an epic
    by gaining a child: a PR naming the parent now passes `which epic`."""
    payload = _child_linked_payload()
    payload["action"] = "sub_issue_added"
    prs = [_ticket_pr(7, "Refs #42", "a" * 40), _ticket_pr(8, "Part of #3", "b" * 40)]
    _, recheck = _ticket_recheck("sub_issues", payload, prs=prs)
    recheck.assert_called_once()
    assert recheck.call_args.kwargs["pr_number"] == 8


def test_sub_issues_rechecks_chief_even_with_issue_dor_off():
    """The issue-time advisory is off by default; Chief on the PR is not."""
    prs = [_ticket_pr(7, "Refs #42", "a" * 40)]
    out, recheck = _ticket_recheck("sub_issues", _child_linked_payload(), prs=prs,
                                   issue_dor=False)
    recheck.assert_called_once()
    assert out["status"] == "no_op" and "issue_dor_enabled off" in out["reason"]


def test_sub_issues_recheck_ignores_a_ticket_named_only_in_code():
    """Same extractor as the check: a `Refs #42` in a code span names nothing."""
    prs = [_ticket_pr(7, "see `Refs #42` in the docs", "a" * 40)]
    _, recheck = _ticket_recheck("sub_issues", _child_linked_payload(), prs=prs)
    recheck.assert_not_called()


def test_sub_issues_recheck_respects_tpm_off():
    prs = [_ticket_pr(7, "Refs #42", "a" * 40)]
    recheck = MagicMock()
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=False), \
         patch("dispatcher.get_repo_config", return_value={}), \
         patch("chief_self_heal._list_recent_open_prs", return_value=prs), \
         patch("dispatcher.run_chief_recheck", recheck), \
         patch("dispatcher._recheck_chief_for_ticket",
               _real_recheck_chief_for_ticket):
        out = dispatch("sub_issues", _child_linked_payload())
    recheck.assert_not_called()
    assert "tpm disabled" in out["chief_recheck"]


def test_sub_issues_recheck_caps_prs_and_survives_one_failure():
    prs = [_ticket_pr(n, "Refs #42", f"{n:040d}") for n in range(1, 9)]
    calls = []

    def _flaky(**kw):
        calls.append(kw["pr_number"])
        if kw["pr_number"] == 2:
            raise RuntimeError("github said no")
        return MagicMock(passed=False), {"persona": "tpm", "result": "posted"}

    recheck = MagicMock(side_effect=_flaky)
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={}), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda iid, fn, **_: fn("tok")), \
         patch("chief_self_heal._list_recent_open_prs", return_value=prs), \
         patch("dispatcher.run_chief_recheck", recheck), \
         patch("dispatcher._recheck_chief_for_ticket",
               _real_recheck_chief_for_ticket):
        out = dispatch("sub_issues", _child_linked_payload())
    assert calls == [1, 2, 3, 4, 5]
    assert "rechecked 4" in out["chief_recheck"] and "failed 1" in out["chief_recheck"]


def test_sub_issues_recheck_pr_list_failure_never_raises():
    def _boom(*a, **kw):
        raise httpx.ConnectError("down")

    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={}), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda iid, fn, **_: fn("tok")), \
         patch("chief_self_heal._list_recent_open_prs", side_effect=_boom), \
         patch("dispatcher._recheck_chief_for_ticket",
               _real_recheck_chief_for_ticket):
        out = dispatch("sub_issues", _child_linked_payload())
    assert out["chief_recheck"].startswith("skip")


def test_issues_body_edit_rechecks_chief_on_the_pr_naming_the_ticket():
    payload = _issue_payload(action="edited",
                             issue={"number": 42, "body": "Part of #3"},
                             changes={"body": {"from": "bare"}})
    prs = [_ticket_pr(7, "Refs #42", "a" * 40), _ticket_pr(8, "Refs #9", "b" * 40)]
    _, recheck = _ticket_recheck("issues", payload, prs=prs)
    recheck.assert_called_once()
    assert recheck.call_args.kwargs["pr_number"] == 7


def test_issues_edit_without_a_body_change_rechecks_nothing():
    payload = _issue_payload(action="edited",
                             issue={"number": 42, "body": "Part of #3"},
                             changes={"title": {"from": "old"}})
    prs = [_ticket_pr(7, "Refs #42", "a" * 40)]
    out, recheck = _ticket_recheck("issues", payload, prs=prs)
    recheck.assert_not_called()
    assert "chief_recheck" not in out


def test_issues_opened_rechecks_nothing():
    payload = _issue_payload(issue={"number": 42, "body": "Part of #3"})
    prs = [_ticket_pr(7, "Refs #42", "a" * 40)]
    _, recheck = _ticket_recheck("issues", payload, prs=prs)
    recheck.assert_not_called()


def test_sub_issues_other_actions_are_not_gated():
    out = dispatch("sub_issues", _sub_payload("transferred"))
    assert out["status"] == "no_op" and "not gated" in out["reason"]


def test_sub_issues_respects_the_repo_flag():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value={}):
        out = dispatch("sub_issues", _sub_payload("parent_issue_added"))
    assert out["status"] == "no_op" and "issue_dor_enabled off" in out["reason"]


# --- check_run / check_suite rerequested (grug#948) -------------------------
# GitHub's own "Re-run" button. check_run carries a single named check
# (re-dispatch only the persona that owns it); check_suite carries no name
# (re-dispatch everyone enabled, same as a fresh pull_request webhook).

def _check_run_payload(**over):
    p = {
        "action": "rerequested",
        "check_run": {
            "name": "Grug - Chief",
            "head_sha": "abc123",
            "pull_requests": [
                {"number": 42, "id": 1, "head": {"sha": "abc123"}, "base": {"sha": "basesha"}},
            ],
        },
        "repository": {"id": 7777, "name": "infra", "owner": {"login": "quadseven"},
                       "full_name": "quadseven/infra"},
        "installation": {"id": 999},
    }
    for k, v in over.items():
        if k in ("check_run", "repository") and isinstance(v, dict):
            p[k] = {**p[k], **v}
        else:
            p[k] = v
    return p


def _check_suite_payload(**over):
    p = {
        "action": "rerequested",
        "check_suite": {
            "pull_requests": [
                {"number": 42, "id": 1, "head": {"sha": "abc123"}, "base": {"sha": "basesha"}},
            ],
        },
        "repository": {"id": 7777, "name": "infra", "owner": {"login": "quadseven"},
                       "full_name": "quadseven/infra"},
        "installation": {"id": 999},
    }
    for k, v in over.items():
        if k in ("check_suite", "repository") and isinstance(v, dict):
            p[k] = {**p[k], **v}
        else:
            p[k] = v
    return p


def test_check_run_unhandled_action_no_ops():
    out = dispatch("check_run", _check_run_payload(action="completed"))
    assert out["status"] == "no_op" and "completed" in out["reason"]


def test_check_run_unknown_name_no_ops():
    """A check-run belonging to some other GitHub App entirely - must not
    match any persona and must not dispatch anything."""
    out = dispatch("check_run", _check_run_payload(check_run={"name": "Some Other App"}))
    assert out["status"] == "no_op" and "not ours" in out["reason"]


def test_check_run_incomplete_payload_skips():
    out = dispatch(
        "check_run",
        _check_run_payload(installation={}),
    )
    assert out["status"] == "skip" and out["reason"] == "incomplete_payload_or_no_linked_pr"


def test_check_run_no_linked_pr_skips():
    out = dispatch("check_run", _check_run_payload(check_run={"pull_requests": []}))
    assert out["status"] == "skip" and out["reason"] == "incomplete_payload_or_no_linked_pr"


def test_check_run_not_allowlisted_no_ops():
    with patch("dispatcher.is_install_allowlisted", return_value=False), \
         patch("dispatcher._dispatch_rerequest_for_pr") as mock_redispatch:
        out = dispatch("check_run", _check_run_payload())
    assert out["status"] == "no_op" and "not allowlisted" in out["reason"]
    mock_redispatch.assert_not_called()


def test_check_run_rerequest_skips_every_other_persona():
    """The whole point of #948's check_run handling: a rerun of just
    "Grug - Chief" must not also re-trigger Elder, Guard, etc."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._dispatch_rerequest_for_pr",
               return_value={"status": "ok"}) as mock_redispatch:
        out = dispatch("check_run", _check_run_payload())

    assert out == {
        "status": "dispatched", "trigger": "check_run_rerequested",
        "persona": "tpm", "results": [{"status": "ok"}],
    }
    mock_redispatch.assert_called_once()
    args = mock_redispatch.call_args.args
    assert args[0] == 999 and args[1] == "quadseven" and args[2] == "infra" and args[3] == 7777
    assert args[4] == {"number": 42, "id": 1, "head": {"sha": "abc123"}, "base": {"sha": "basesha"}}
    skip_personas = args[5]
    assert "tpm" not in skip_personas
    assert skip_personas == frozenset(
        spec.key for spec in persona_registry.REGISTRY if spec.key != "tpm"
    )


def test_check_run_dispatches_one_rerequest_per_linked_pr():
    payload = _check_run_payload(check_run={
        "pull_requests": [
            {"number": 42, "id": 1, "head": {"sha": "a"}, "base": {"sha": "b"}},
            {"number": 43, "id": 2, "head": {"sha": "c"}, "base": {"sha": "d"}},
        ],
    })
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._dispatch_rerequest_for_pr",
               return_value={"status": "ok"}) as mock_redispatch:
        out = dispatch("check_run", payload)
    assert len(out["results"]) == 2
    assert mock_redispatch.call_count == 2


def test_check_suite_unhandled_action_no_ops():
    out = dispatch("check_suite", _check_suite_payload(action="completed"))
    assert out["status"] == "no_op" and "completed" in out["reason"]


def test_check_suite_incomplete_payload_skips():
    out = dispatch("check_suite", _check_suite_payload(check_suite={"pull_requests": []}))
    assert out["status"] == "skip" and out["reason"] == "incomplete_payload_or_no_linked_pr"


def test_check_suite_not_allowlisted_no_ops():
    with patch("dispatcher.is_install_allowlisted", return_value=False), \
         patch("dispatcher._dispatch_rerequest_for_pr") as mock_redispatch:
        out = dispatch("check_suite", _check_suite_payload())
    assert out["status"] == "no_op" and "not allowlisted" in out["reason"]
    mock_redispatch.assert_not_called()


def test_check_suite_rerequest_skips_nobody():
    """A "re-run all checks" click - every enabled persona should run,
    same as a fresh pull_request webhook, unlike the single-check case."""
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._dispatch_rerequest_for_pr",
               return_value={"status": "ok"}) as mock_redispatch:
        out = dispatch("check_suite", _check_suite_payload())

    assert out == {
        "status": "dispatched", "trigger": "check_suite_rerequested",
        "results": [{"status": "ok"}],
    }
    mock_redispatch.assert_called_once()
    assert mock_redispatch.call_args.args[5] == frozenset()


def test_dispatch_rerequest_for_pr_no_number_skips():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._fetch_pr_for_rerequest") as mock_fetch:
        out = dispatch(
            "check_suite",
            _check_suite_payload(check_suite={"pull_requests": [{"head": {"sha": "x"}}]}),
        )
    assert out["results"][0] == {"status": "skip", "reason": "pull_requests entry has no number"}
    mock_fetch.assert_not_called()


def test_dispatch_rerequest_for_pr_fetch_failure_skips():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._fetch_pr_for_rerequest", return_value=None), \
         patch("dispatcher.dispatch") as mock_dispatch:
        out = dispatch("check_suite", _check_suite_payload())
    assert out["results"][0] == {"status": "skip", "reason": "pr_fetch_failed", "pr_number": 42}
    mock_dispatch.assert_not_called()


def test_dispatch_rerequest_for_pr_no_head_sha_skips():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._fetch_pr_for_rerequest", return_value={"number": 42, "head": {}}), \
         patch("dispatcher.dispatch") as mock_dispatch:
        out = dispatch("check_suite", _check_suite_payload())
    assert out["results"][0] == {"status": "skip", "reason": "pr_has_no_head_sha", "pr_number": 42}
    mock_dispatch.assert_not_called()


def test_dispatch_rerequest_for_pr_builds_synthetic_pull_request_event():
    """The re-fetched PR's real `body` must flow into the synthetic event -
    the raw check_run/check_suite payload only ever carries a minimal
    pull_requests entry with no body, and TPM's DoR check needs the real
    one."""
    pr_json = {
        "number": 42, "body": "## Why\nreal body\n", "head": {"sha": "freshsha"},
        "base": {"repo": {"private": True}},
    }
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._fetch_pr_for_rerequest", return_value=pr_json), \
         patch("dispatcher.dispatch") as mock_dispatch:
        mock_dispatch.return_value = {"status": "dispatched", "personas": []}
        dispatch("check_suite", _check_suite_payload())

    mock_dispatch.assert_called_once()
    event_name, synthetic = mock_dispatch.call_args.args
    assert event_name == "pull_request"
    assert mock_dispatch.call_args.kwargs["skip_personas"] == frozenset()
    assert synthetic["action"] == "synchronize"
    assert synthetic["pull_request"] == {
        "number": 42, "body": "## Why\nreal body\n", "head": {"sha": "freshsha"},
    }
    assert synthetic["repository"] == {
        "id": 7777, "name": "infra", "full_name": "quadseven/infra",
        "owner": {"login": "quadseven"},
        # grug#1269: the re-fetched PR's visibility rides along.
        "private": True,
    }
    assert synthetic["installation"] == {"id": 999}


def test_dispatch_rerequest_for_pr_missing_body_defaults_to_empty_string():
    pr_json = {"number": 42, "head": {"sha": "freshsha"}}  # no "body" key at all
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher._fetch_pr_for_rerequest", return_value=pr_json), \
         patch("dispatcher.dispatch") as mock_dispatch:
        mock_dispatch.return_value = {"status": "dispatched", "personas": []}
        dispatch("check_suite", _check_suite_payload())
    assert mock_dispatch.call_args.args[1]["pull_request"]["body"] == ""


def test_fetch_pr_for_rerequest_hits_correct_url_with_real_token_wiring():
    """End-to-end through the real `_fetch_pr_for_rerequest` + the real
    `with_install_token_retry` wiring (only `httpx.get` itself is mocked) -
    pins the URL shape and confirms the fetched body reaches the synthetic
    payload."""
    pr_resp = MagicMock(spec=httpx.Response)
    pr_resp.raise_for_status = MagicMock()
    pr_resp.json = MagicMock(return_value={
        "number": 42, "body": "fetched live", "head": {"sha": "livesha"},
    })
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: fn("tok")), \
         patch("httpx.get", return_value=pr_resp) as mock_get, \
         patch("dispatcher.dispatch") as mock_dispatch:
        mock_dispatch.return_value = {"status": "dispatched", "personas": []}
        dispatch("check_suite", _check_suite_payload())

    mock_get.assert_called_once()
    url = mock_get.call_args.args[0]
    assert url == "https://api.github.com/repos/quadseven/infra/pulls/42"
    headers = mock_get.call_args.kwargs["headers"]
    assert headers["Authorization"] == "token tok"
    synthetic = mock_dispatch.call_args.args[1]
    assert synthetic["pull_request"]["body"] == "fetched live"
    assert synthetic["pull_request"]["head"]["sha"] == "livesha"


def test_fetch_pr_for_rerequest_http_status_error_skips_that_pr():
    """A permanent 4xx/5xx on the re-fetch must skip just this PR, not
    crash the whole rerequest (other linked PRs, if any, still proceed)."""
    resp = MagicMock(status_code=404)
    err = httpx.HTTPStatusError("not found", request=MagicMock(), response=resp)
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=err), \
         patch("dispatcher.dispatch") as mock_dispatch:
        out = dispatch("check_suite", _check_suite_payload())
    assert out["results"][0] == {"status": "skip", "reason": "pr_fetch_failed", "pr_number": 42}
    mock_dispatch.assert_not_called()


def test_fetch_pr_for_rerequest_transport_error_skips_that_pr():
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=httpx.RequestError("github unreachable")), \
         patch("dispatcher.dispatch") as mock_dispatch:
        out = dispatch("check_suite", _check_suite_payload())
    assert out["results"][0] == {"status": "skip", "reason": "pr_fetch_failed", "pr_number": 42}
    mock_dispatch.assert_not_called()


# --- #822: /grug questions inside review threads ---------------------------

def test_review_thread_question_enqueues_thread_ask_not_learn():
    payload = _review_reply_payload(
        comment={"body": "/grug why did you flag this?"},
    )
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "admin"), \
         patch("rerun.enqueue_learn") as mock_learn, \
         patch("rerun.enqueue_ask") as mock_ask:
        out = dispatch("pull_request_review_comment", payload)
    assert out == {"status": "dispatched", "kind": "ask"}
    assert not mock_learn.called
    kw = mock_ask.call_args.kwargs
    assert kw["reply_to_comment_id"] == 4000  # the thread root
    assert kw["comment_id"] == 5001
    assert kw["question"] == "why did you flag this?"


def test_review_thread_root_question_enqueues_thread_ask():
    # A NEW inline comment (no in_reply_to_id) carrying a question: the
    # answer replies into the thread that comment starts.
    payload = _review_reply_payload()
    del payload["comment"]["in_reply_to_id"]
    payload["comment"]["body"] = "/grug ask what does this hunk do?"
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda iid, fn, **_: "admin"), \
         patch("rerun.enqueue_ask") as mock_ask:
        out = dispatch("pull_request_review_comment", payload)
    assert out == {"status": "dispatched", "kind": "ask"}
    assert mock_ask.call_args.kwargs["reply_to_comment_id"] == 5001


def test_review_thread_question_from_bot_is_ignored():
    payload = _review_reply_payload(
        comment={"body": "/grug why did you flag this?",
                 "user": {"login": "otherbot", "type": "Bot"}},
        sender={"login": "otherbot"},
    )
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("rerun.enqueue_ask") as mock_ask:
        out = dispatch("pull_request_review_comment", payload)
    assert out["status"] == "no_op"
    assert not mock_ask.called


# --- grug#1624: each /grug verb is gated on the persona it drives ---------


def _slash_payload(body: str, *, sender_type: str = "User") -> dict:
    return {
        "action": "created",
        "issue": {"number": 42, "user": {"login": "alice"},
                  "pull_request": {"url": "..."}},
        "comment": {"id": 77, "body": body},
        "repository": {"id": 100, "name": "myrepo",
                       "owner": {"login": "myorg"}, "full_name": "myorg/myrepo"},
        "installation": {"id": 1},
        "sender": {"login": "alice", "type": sender_type},
    }


def _run_slash(body: str, enabled: set[str], *, sender_type: str = "User"):
    """Dispatch one /grug comment with only `enabled` personas on. Returns
    (result, run_command mock, posted reply bodies)."""
    fake_pr = MagicMock()
    fake_pr.raise_for_status = lambda: None
    fake_pr.json.return_value = {"head": {"sha": "abc123"}, "body": ""}
    replies: list[str] = []
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled",
               side_effect=lambda *a: a[2] in enabled), \
         patch("dispatcher._actor_has_write", return_value=True), \
         patch("dispatcher._defer_if_budget_spent", return_value=None), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda _i, fn, **_: fn("tok")), \
         patch("httpx.get", return_value=fake_pr), \
         patch("interactive._post_reply",
               side_effect=lambda _t, _o, _r, _n, b: replies.append(b)), \
         patch("interactive.run_command",
               return_value={"status": "dispatched"}) as run_cmd:
        out = dispatch("issue_comment", _slash_payload(body, sender_type=sender_type))
    return out, run_cmd, replies


@pytest.mark.parametrize("body,verb", [
    ("/grug improve", "improve"),
    ("/grug ask why is this here?", "ask"),
])
def test_elder_verb_runs_with_chief_off_and_elder_on(body, verb):
    out, run_cmd, replies = _run_slash(body, {"code_reviewer"})
    assert out == {"status": "dispatched"}
    assert run_cmd.call_args.args[0] == verb
    assert replies == []


def test_recheck_still_needs_chief_and_says_so():
    out, run_cmd, replies = _run_slash("/grug recheck", {"code_reviewer"})
    assert out["status"] == "no_op" and "tpm disabled" in out["reason"]
    assert not run_cmd.called
    assert len(replies) == 1 and "Chief" in replies[0]


def test_elder_off_refuses_improve_with_a_reply():
    out, run_cmd, replies = _run_slash("/grug improve", {"tpm"})
    assert out["status"] == "no_op" and "code_reviewer disabled" in out["reason"]
    assert not run_cmd.called
    assert len(replies) == 1 and "Elder" in replies[0] and "/grug improve" in replies[0]


def test_persona_off_refusal_does_not_answer_a_bot():
    out, run_cmd, replies = _run_slash("/grug improve", {"tpm"}, sender_type="Bot")
    assert out["status"] == "no_op"
    assert not run_cmd.called
    assert replies == []


def test_allowed_app_recheck_runs_chief_and_reacts(monkeypatch):
    """#2297: an allowed App's recheck needs a run and acknowledgement."""
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "author-app[bot]")
    payload = _slash_payload("/grug recheck", sender_type="Bot")
    payload["sender"]["login"] = "author-app[bot]"
    fake_pr = MagicMock()
    fake_pr.json.return_value = {"head": {"sha": "abc123"}, "body": ""}
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.is_persona_enabled", return_value=True), \
         patch("dispatcher._actor_has_write") as permission, \
         patch("dispatcher._defer_if_budget_spent", return_value=None), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn, **_: fn("tok")), \
         patch("httpx.get", return_value=fake_pr), \
         patch("dispatcher.run_chief_recheck", return_value=(MagicMock(passed=True), {"result": "pass"})) as run, \
         patch("interactive._post_reaction") as reaction:
        out = dispatch("issue_comment", payload)
    assert out["status"] == "dispatched"
    permission.assert_not_called()
    run.assert_called_once()
    reaction.assert_called_once_with("tok", "myorg", "myrepo", 77, "+1")


def test_allowed_app_recheck_with_chief_disabled_gets_refusal(monkeypatch):
    """#2297: an allowed App gets a reason if Chief cannot run."""
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "alice")
    out, run_cmd, replies = _run_slash("/grug recheck", {"code_reviewer"}, sender_type="Bot")
    assert out["status"] == "no_op" and "tpm disabled" in out["reason"]
    run_cmd.assert_not_called()
    assert len(replies) == 1 and "Chief" in replies[0] and "turned off" in replies[0]


# --- Single-read repo config per webhook event (Refs #1915) -----------------


def test_is_persona_enabled_in_config_respects_defaults_and_overrides():
    """Pure helper matches _DEFAULT_PERSONA_CONFIG fallbacks and explicit flags."""
    from adapters.install_store import is_persona_enabled_in_config

    assert is_persona_enabled_in_config({}, "tpm") is True
    assert is_persona_enabled_in_config({}, "smasher") is False
    assert is_persona_enabled_in_config({}, "unknown_future_persona") is True
    assert is_persona_enabled_in_config({"tpm_enabled": False}, "tpm") is False
    assert is_persona_enabled_in_config({"smasher_enabled": True}, "smasher") is True


def test_pull_request_loads_repo_config_once():
    """One PR update event with all 5 update personas and enforcement active
    must call get_repo_config exactly once (down from up to 10 queries)."""
    cfg = _repo_cfg(
        *_ALL_PERSONA_KEYS,
        tpm_in_scope_blocking=True,
        code_reviewer_blocking=True,
        guard_blocking=True,
        force_disable_enforcement=False,
    )
    mock_cfg = MagicMock(return_value=cfg)

    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", mock_cfg), \
         patch("adapters.install_store.get_repo_config", mock_cfg), \
         patch("dispatcher._ensure_enforcement_on_pr", _real_ensure_enforcement_on_pr), \
         patch("github_app_auth.with_install_token_retry",
               side_effect=lambda _i, fn, **_: fn("tok")), \
         patch("enforcement.ensure_enforcement", return_value="grug_managed") as mock_enf, \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance", return_value={}), \
         patch("async_dispatch.enqueue_elder_review", return_value=True) as mock_elder, \
         patch("async_dispatch.enqueue_guard_review", return_value=True) as mock_guard, \
         patch("async_dispatch.enqueue_smasher_review", return_value=True), \
         patch("async_dispatch.enqueue_walkthrough_review", return_value=True):
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch("pull_request", _full_pr_payload(with_walkthrough_label=True))

    assert out["status"] == "dispatched"
    assert len(out["personas"]) == 5
    mock_cfg.assert_called_once_with(999, 7777)
    mock_enf.assert_called_once()
    assert "in-scope" not in mock_eval.call_args.kwargs["advisory_checks"]
    assert mock_elder.call_args.kwargs["blocking"] is True
    assert mock_guard.call_args.kwargs["blocking"] is True


def test_repository_ruleset_loads_repo_config_once():
    """One repository_ruleset deleted event must call get_repo_config once
    (checking both tpm enablement and force_disable_enforcement on that dict)."""
    mock_cfg = MagicMock(return_value={
        "tpm_enabled": True,
        "enforcement_ruleset_id": 42,
        "force_disable_enforcement": False,
    })
    with patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", mock_cfg), \
         patch("adapters.install_store.get_repo_config", mock_cfg), \
         patch("dispatcher._heal_enforcement_on_repo") as mock_heal:
        out = dispatch("repository_ruleset", _ruleset_deleted_payload())

    assert out["status"] == "healed"
    mock_cfg.assert_called_once_with(999, 7777)
    mock_heal.assert_called_once()


def test_mutating_persona_repo_config_cannot_corrupt_later_personas(monkeypatch):
    """Each persona receives a fresh shallow copy of repo_config so mutation
    in an earlier persona cannot leak into later personas or the source dict."""
    import sys
    import types
    from personas import registry as persona_registry

    seen_second: list[dict | None] = []

    mod_first = types.ModuleType("mutator_cfg_first")

    def _first(ctx):
        assert ctx.repo_config is not None
        ctx.repo_config["tpm_in_scope_blocking"] = False
        ctx.repo_config["injected"] = True
        return {"persona": "first", "result": "pass"}

    mod_first.dispatch_pull_request = _first

    mod_second = types.ModuleType("mutator_cfg_second")

    def _second(ctx):
        seen_second.append(ctx.repo_config)
        return {"persona": "second", "result": "pass"}

    mod_second.dispatch_pull_request = _second

    monkeypatch.setitem(sys.modules, "mutator_cfg_first", mod_first)
    monkeypatch.setitem(sys.modules, "mutator_cfg_second", mod_second)

    specs = (
        persona_registry.PersonaSpec(
            key="first", canonical="first", check_run_name="Grug - First",
            enabled_flag="first_enabled", enabled_default=True,
            blocking_flag=None, blocking_default=False,
            dispatch_style="inline", missing_repo_policy="enabled",
            events=("pull_request",), dispatch_module="mutator_cfg_first",
        ),
        persona_registry.PersonaSpec(
            key="second", canonical="second", check_run_name="Grug - Second",
            enabled_flag="second_enabled", enabled_default=True,
            blocking_flag=None, blocking_default=False,
            dispatch_style="inline", missing_repo_policy="enabled",
            events=("pull_request",), dispatch_module="mutator_cfg_second",
        ),
    )
    source_cfg = {
        "first_enabled": True,
        "second_enabled": True,
        "tpm_in_scope_blocking": True,
    }
    with patch.object(persona_registry, "REGISTRY", specs), \
         patch("dispatcher.is_install_allowlisted", return_value=True), \
         patch("dispatcher.get_repo_config", return_value=source_cfg):
        out = dispatch("pull_request", _full_pr_payload())

    assert out["status"] == "dispatched"
    assert seen_second == [source_cfg]
    assert seen_second[0] is not source_cfg
    assert "injected" not in source_cfg
    assert source_cfg["tpm_in_scope_blocking"] is True


@pytest.mark.parametrize(("stored", "advisory"), [({"tpm_in_scope_blocking": True}, False), ({}, True)])
def test_chief_reads_in_scope_blocking_from_a_stored_config(stored, advisory):
    """The config comes through the store's own decoder: a key it drops leaves
    `in-scope` advisory however the repository was set up."""
    from adapters.pg_install_store import _decode_repo_config
    from personas.registry import PullRequestContext
    from personas.tpm.webhook_dispatch import dispatch_pull_request

    ctx = PullRequestContext(
        installation_id=999, owner="quadseven", repo_name="infra", head_sha="abc123def456",
        pr_number=42, pr_body="body", payload=_full_pr_payload(), delivery_id="",
        blocking=False, repo_config=_decode_repo_config(stored),
    )
    with patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance", return_value={}):
        mock_eval.return_value = type("R", (), {"passed": True})()
        dispatch_pull_request(ctx)

    assert ("in-scope" in mock_eval.call_args.kwargs["advisory_checks"]) is advisory


def test_tpm_dispatch_falls_back_to_get_repo_config_when_ctx_repo_config_none():
    """Direct callers that construct PullRequestContext without repo_config
    still read tpm_in_scope_blocking via get_repo_config."""
    from personas.registry import PullRequestContext
    from personas.tpm.webhook_dispatch import dispatch_pull_request

    ctx = PullRequestContext(
        installation_id=999,
        owner="quadseven",
        repo_name="infra",
        head_sha="abc123def456",
        pr_number=42,
        pr_body="body",
        payload=_full_pr_payload(),
        delivery_id="",
        blocking=False,
        repo_config=None,
    )
    mock_cfg = MagicMock(return_value={"tpm_in_scope_blocking": True})
    with patch("adapters.install_store.get_repo_config", mock_cfg), \
         patch("personas.tpm.persona.evaluate_pull_request") as mock_eval, \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance", return_value={}):
        mock_eval.return_value = type("R", (), {"passed": True})()
        out = dispatch_pull_request(ctx)

    assert out == {"persona": "tpm", "result": "pass"}
    mock_cfg.assert_called_once_with(999, 7777)
    assert "in-scope" not in mock_eval.call_args.kwargs["advisory_checks"]
