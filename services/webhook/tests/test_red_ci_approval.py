"""An Elder approval never stands over a red required check (grug#2075).

Replays the shape seen on a pull request in this repo: Elder approved a head
while its required unit-test check was still running, and the check failed
four minutes later on that same head. Names here are invented.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from dispatcher import dispatch
from llm_client import Backend, LlmReviewResponse
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.red_ci import (
    is_grug_check,
    red_ci_note,
    red_required_checks,
    required_check_names,
    withdrawal_message,
)

_HEAD = "abcd1234efgh"
_REQUIRED = frozenset({"unit tests", "Grug - Elder", "Grug - Chief"})
_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
"""


def _run(name, conclusion="failure", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


# --- the pure test of "red" ------------------------------------------------


def test_only_red_required_non_grug_checks_count():
    runs = [
        _run("unit tests"),
        _run("report only"),  # red, but not required
        _run("Grug - Elder"),  # Grug's own check never counts
        _run("lint", conclusion="success"),
        _run("slow suite", conclusion=None, status="in_progress"),
    ]
    assert red_required_checks(runs, _REQUIRED | {"lint", "slow suite"}) == ("unit tests",)


def test_unreadable_rules_count_every_red_non_grug_check():
    runs = [_run("unit tests"), _run("report only", "timed_out"), _run("Grug - Chief")]
    assert red_required_checks(runs, None) == ("unit tests", "report only")


def test_a_red_run_a_later_run_superseded_does_not_count():
    # A closed and reopened pull request: the old suite's red run of the
    # required check stays listed under filter=latest beside the new
    # suite's green run of the same check on the same head.
    old = {**_run("unit tests"), "id": 10, "started_at": "2026-01-01T04:12:49Z", "app": {"id": 1}}
    new = {**_run("unit tests", "success"), "id": 20, "started_at": "2026-01-01T04:39:40Z", "app": {"id": 1}}
    assert red_required_checks([new, old], _REQUIRED) == ()
    assert red_required_checks([old, new], None) == ()


def test_a_newer_red_run_still_counts_over_an_older_green_one():
    old = {**_run("unit tests", "success"), "id": 10, "started_at": "2026-01-01T04:00:00Z"}
    new = {**_run("unit tests"), "id": 20, "started_at": "2026-01-01T04:30:00Z"}
    assert red_required_checks([old, new], _REQUIRED) == ("unit tests",)
    queued = {**_run("unit tests", None, "queued"), "id": 30, "started_at": None}
    assert red_required_checks([new, queued], _REQUIRED) == ()


def test_same_name_from_another_app_is_judged_on_its_own():
    ours = {**_run("unit tests", "success"), "id": 20, "started_at": "2026-01-01T04:39:40Z", "app": {"id": 1}}
    theirs = {**_run("unit tests"), "id": 10, "started_at": "2026-01-01T04:00:00Z", "app": {"id": 2}}
    assert red_required_checks([ours, theirs], _REQUIRED) == ("unit tests",)


def test_a_branch_that_requires_nothing_never_blocks_an_approval():
    assert red_required_checks([_run("unit tests")], frozenset()) == ()


def test_grug_checks_are_recognised_by_prefix():
    assert is_grug_check("Grug - Elder") and not is_grug_check("grug python tests")


def test_required_names_come_from_the_branch_rules():
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value=[
        {"type": "pull_request", "parameters": {}},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "unit tests"}, {"context": "Grug - Elder", "integration_id": 1},
        ]}},
    ])
    with patch("httpx.get", return_value=resp) as get:
        names = required_check_names("tok", "acme", "widgets", "main")
    assert names == frozenset({"unit tests", "Grug - Elder"})
    assert get.call_args.args[0].endswith("/repos/acme/widgets/rules/branches/main")


def _page(rules):
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value=rules)
    return resp


def test_required_names_read_every_page_of_rules():
    filler = [{"type": "pull_request", "parameters": {}}] * 100
    second = [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "unit tests"}],
    }}]
    with patch("httpx.get", side_effect=[_page(filler), _page(second)]) as get:
        names = required_check_names("tok", "acme", "widgets", "main")
    assert names == frozenset({"unit tests"})
    assert [c.kwargs["params"]["page"] for c in get.call_args_list] == [1, 2]


def test_rules_past_the_page_cap_raise_rather_than_return_a_partial_set():
    filler = [{"type": "pull_request", "parameters": {}}] * 100
    with patch("httpx.get", side_effect=[_page(filler) for _ in range(10)]), \
            pytest.raises(ValueError):
        required_check_names("tok", "acme", "widgets", "main")


def test_notes_name_the_check_and_the_way_out():
    assert "`unit tests`" in red_ci_note(("unit tests",))
    assert "/grug improve" in red_ci_note(("unit tests",))
    assert red_ci_note(()) == ""
    message = withdrawal_message("unit tests", _HEAD)
    assert "`unit tests`" in message and _HEAD[:7] in message


# --- before the approval: a red required check turns it into a COMMENT ----


@pytest.fixture
def _token(monkeypatch):
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(review_publish, "with_install_token_retry", lambda i, fn: fn("tok"))


def _payload() -> dict:
    return {
        "action": "opened",
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "widgets", "owner": {"login": "acme"}},
        "pull_request": {
            "number": 7, "head": {"sha": _HEAD}, "base": {"sha": "base5678ijkl"},
            "title": "Tidy", "body": "Tidy the module.", "user": {"login": "alice"},
        },
    }


def _diff_response():
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = _DIFF
    return r


def _review_clean_head(monkeypatch, checks_on_head):
    posted_reviews: list = []
    posted_checks: list = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **k: LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE, model_name="m",
    ))
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, external_id=None: posted_checks.append(result) or {"id": 1},
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, result, **k: posted_reviews.append(result) or {"id": 2},
    )
    monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *a, **k: checks_on_head)
    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", lambda *a, **k: _REQUIRED)
    # Tier-1 approves itself: no deep pass is scheduled on this head.
    monkeypatch.setattr(cr_dispatch, "_async_deep_decision", lambda **k: None)
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    return posted_reviews, posted_checks


def test_clean_head_with_a_red_required_check_is_not_approved(monkeypatch, _token):
    reviews, checks = _review_clean_head(monkeypatch, [_run("unit tests")])
    assert [r.event for r in reviews] == ["COMMENT"]
    assert "`unit tests`" in reviews[0].body
    assert "<!-- grug:review persona=elder -->" in reviews[0].body
    assert "`unit tests`" in checks[0].summary


def test_clean_head_with_green_or_unrequired_checks_is_approved(monkeypatch, _token):
    reviews, _ = _review_clean_head(
        monkeypatch, [_run("unit tests", "success"), _run("report only")],
    )
    assert [r.event for r in reviews] == ["APPROVE"]


def test_a_deferred_approval_stands_down_over_a_red_required_check(monkeypatch):
    posted: list = []
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
    monkeypatch.setattr(cr_dispatch, "_newer_run_started", lambda **k: False)
    monkeypatch.setattr(cr_dispatch, "_newer_elder_verdict_review", lambda **k: False)
    monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *a, **k: [_run("unit tests")])
    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", lambda *a, **k: _REQUIRED)
    monkeypatch.setattr(
        cr_dispatch, "post_review", lambda *a, result, **k: posted.append(result) or {},
    )
    from datetime import datetime, timezone
    cr_dispatch._post_deferred_approval(
        installation_id=11, owner="acme", repo_name="widgets", pull_number=7,
        head_sha=_HEAD, run_started_at=datetime.now(timezone.utc),
        own_check_ids=frozenset(), vouched=True,
    )
    assert [r.event for r in posted] == ["COMMENT"]
    assert "`unit tests`" in posted[0].body


# --- the race: red lands between the pre-approval read and the post --------


def _reads(*answers):
    """Each check-run listing returns the next answer, then the last again."""
    calls = iter(answers)
    last = [answers[-1]]

    def _list(*a, **k):
        last[0] = next(calls, last[0])
        return last[0]

    return _list


def test_red_between_read_and_post_withdraws_the_tier1_approval(monkeypatch, _token):
    """The handler for the red completion ran before the approval existed and
    found nothing to dismiss, so the run itself re-reads after posting."""
    reviews_on_pr: list = []
    dismissed: list = []
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **k: reviews_on_pr)
    monkeypatch.setattr(
        cr_dispatch, "dismiss_review",
        lambda *a, **k: dismissed.append(k["review_id"]) or {},
    )
    posted: list = []

    def _post(*a, result, **k):
        posted.append(result)
        reviews_on_pr.append(_review(900 + len(posted), state={
            "APPROVE": "APPROVED", "COMMENT": "COMMENTED",
        }.get(result.event, result.event)))
        return {"id": 900 + len(posted)}

    green, red = [_run("unit tests", None, "in_progress")], [_run("unit tests")]
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **k: LlmReviewResponse(
        kind="reviewed", findings=(), backend_used=Backend.POOLSIDE, model_name="m",
    ))
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **k: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", _post)
    # Every read before the approval is posted sees the check running.
    monkeypatch.setattr(
        cr_dispatch, "list_check_runs_for_ref", lambda *a, **k: red if posted else green,
    )
    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", lambda *a, **k: _REQUIRED)
    monkeypatch.setattr(cr_dispatch, "_async_deep_decision", lambda **k: None)
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=False)
    assert [r.event for r in posted] == ["APPROVE"]
    assert dismissed == [901]


def test_green_after_the_post_leaves_the_approval(monkeypatch, _token):
    reviews, _ = _review_clean_head(monkeypatch, [_run("unit tests", "success")])
    assert [r.event for r in reviews] == ["APPROVE"]


def test_red_between_read_and_post_withdraws_the_deferred_approval(monkeypatch):
    dismissed: list = []
    reviews_on_pr: list = []
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
    monkeypatch.setattr(cr_dispatch, "_newer_run_started", lambda **k: False)
    monkeypatch.setattr(cr_dispatch, "_newer_elder_verdict_review", lambda **k: False)
    monkeypatch.setattr(
        cr_dispatch, "list_check_runs_for_ref",
        _reads([_run("unit tests", None, "queued")], [_run("unit tests")]),
    )
    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", lambda *a, **k: _REQUIRED)
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, result, **k: reviews_on_pr.append(_review(950)) or {"id": 950},
    )
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **k: reviews_on_pr)
    monkeypatch.setattr(
        cr_dispatch, "dismiss_review",
        lambda *a, **k: dismissed.append(k["review_id"]) or {},
    )
    superseded: list = []
    monkeypatch.setattr(
        cr_dispatch, "_dismiss_superseded_reviews", lambda *a, **k: superseded.append(k),
    )
    from datetime import datetime, timezone
    cr_dispatch._post_deferred_approval(
        installation_id=11, owner="acme", repo_name="widgets", pull_number=7,
        head_sha=_HEAD, run_started_at=datetime.now(timezone.utc),
        own_check_ids=frozenset(), vouched=True,
    )
    assert dismissed == [950]
    # A withdrawn approval does not clear Elder's older blocks.
    assert superseded == []


# --- after the approval: the red result withdraws it ----------------------


def _completed(name="unit tests", conclusion="failure", head=_HEAD):
    return {
        "action": "completed",
        "check_run": {
            "name": name, "head_sha": head, "status": "completed", "conclusion": conclusion,
            "pull_requests": [{"number": 7, "head": {"sha": head}, "base": {"ref": "main"}}],
        },
        "repository": {"id": 22, "name": "widgets", "owner": {"login": "acme"},
                       "full_name": "acme/widgets"},
        "installation": {"id": 11},
    }


def _review(rid, state="APPROVED", commit=_HEAD, login="grug-tribe[bot]"):
    return {"id": rid, "state": state, "commit_id": commit, "user": {"login": login},
            "body": "<!-- grug:review persona=elder -->"}


def _withdraw(monkeypatch, payload, reviews, required=_REQUIRED):
    dismissed: list = []
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", lambda *a, **k: required)
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **k: reviews)
    monkeypatch.setattr(
        cr_dispatch, "dismiss_review",
        lambda *a, **k: dismissed.append((k["review_id"], k["message"])) or {},
    )
    with patch("dispatcher.is_install_allowlisted", return_value=True):
        out = dispatch("check_run", payload)
    return out, dismissed


def test_a_required_check_failing_after_approval_withdraws_it(monkeypatch):
    reviews = [
        _review(1),  # Elder's approval of this head: withdrawn
        _review(2, commit="0ld0000"),  # another head: not this check's to judge
        _review(3, login="alice"),  # a person's approval: never touched
        _review(4, state="COMMENTED"),
    ]
    out, dismissed = _withdraw(monkeypatch, _completed(), reviews)
    assert [rid for rid, _ in dismissed] == [1]
    assert "`unit tests`" in dismissed[0][1] and "/grug improve" in dismissed[0][1]
    assert out["status"] == "handled"


def test_unreadable_rules_still_withdraw_the_approval(monkeypatch):
    _, dismissed = _withdraw(monkeypatch, _completed(), [_review(1)], required=None)
    assert [rid for rid, _ in dismissed] == [1]


@pytest.mark.parametrize("payload", [
    _completed(conclusion="success"),
    _completed(conclusion="neutral"),
    _completed(name="Grug - Elder"),
    _completed(name="report only"),  # red but not required
], ids=["green", "neutral", "grug-own", "not-required"])
def test_other_completions_withdraw_nothing(monkeypatch, payload):
    _, dismissed = _withdraw(monkeypatch, payload, [_review(1)])
    assert dismissed == []


def test_green_or_grug_completion_makes_no_api_call(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("no GitHub call for a completion that cannot be red")

    monkeypatch.setattr(cr_dispatch, "_required_checks_for_pr", _boom)
    monkeypatch.setattr(cr_dispatch, "list_reviews", _boom)
    with patch("dispatcher.is_install_allowlisted", side_effect=_boom):
        out = dispatch("check_run", _completed(conclusion="success"))
        again = dispatch("check_run", _completed(name="Grug - Chief"))
    assert out["status"] == "no_op" and again["status"] == "no_op"
