"""Tests for #2 — `/grug recheck` slash command via issue_comment.

Covers:
- Trigger pattern matches case-insensitively + with surrounding whitespace
- Non-PR comments no_op
- Non-trigger comments no_op
- PR author always authorized
- Non-author with admin/maintain/write authorized
- Non-author with read/triage/none REJECTED
- Non-allowlisted install no_op
- Per-repo TPM disable no_op
- Successful path re-fetches PR + dispatches to TPM persona
- #782: recheck and the pull_request webhook reach the SAME verdict on a
  PR whose linked issue has an unchecked box (recheck used to skip the
  linked-issue check by never wiring a fetcher), and a genuine fetch
  failure still fails open - as a visibly `skipped` check, not a pass.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

import dispatcher as d
from grug_commands import parse_command
import personas.tpm.persona as tpm_persona


def _comment_payload(
    *,
    body: str,
    is_pr: bool = True,
    sender_login: str = "alice",
    pr_author: str = "alice",
    install_id: int = 1,
    repo_id: int = 100,
):
    return {
        "action": "created",
        "issue": {
            "number": 42,
            "user": {"login": pr_author},
            "pull_request": {"url": "..."} if is_pr else None,
        },
        "comment": {"body": body},
        "repository": {
            "id": repo_id, "name": "myrepo",
            "owner": {"login": "myorg"}, "full_name": "myorg/myrepo",
        },
        "installation": {"id": install_id},
        "sender": {"login": sender_login},
    }


@pytest.fixture
def _no_install_lookups(monkeypatch):
    """Skip allowlist + persona toggle DDB calls."""
    monkeypatch.setattr(d, "is_install_allowlisted", lambda _id: True)
    monkeypatch.setattr(d, "is_persona_enabled", lambda *_: True)
    monkeypatch.setattr(d, "get_repo_config", lambda *_: {})


def _is_recheck(body: str) -> bool:
    cmd = parse_command(body)
    return cmd is not None and cmd.verb == "recheck"


def test_recheck_pattern_matches_case_insensitive():
    assert _is_recheck("/grug recheck")
    assert _is_recheck("/Grug Recheck")
    assert _is_recheck("  /grug   recheck please  ")


def test_recheck_pattern_rejects_other_commands():
    assert not _is_recheck("/grug status")
    assert not _is_recheck("grug recheck")  # missing /
    assert not _is_recheck("nope")


def test_no_trigger_text_no_ops(_no_install_lookups):
    payload = _comment_payload(body="lgtm")
    out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "no /grug command trigger" in out["reason"]


def test_non_pr_issue_comment_no_ops(_no_install_lookups):
    payload = _comment_payload(body="/grug recheck", is_pr=False)
    out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "non-PR" in out["reason"]


def test_non_created_action_no_ops(_no_install_lookups):
    payload = _comment_payload(body="/grug recheck")
    payload["action"] = "edited"
    out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "issue_comment action=edited" in out["reason"]


def test_pr_author_authorized_path_dispatches(_no_install_lookups):
    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    fake_pr = {"head": {"sha": "abc123"}, "body": "## Why\nbecause closes #1\n## Acceptance criteria\n- [x] one\n- [x] two\n- [x] three\n## Out of scope\nnone\n\n**Size:** S"}

    class _Result:
        passed = True

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get") as get_mock, \
             patch("personas.tpm.persona.evaluate_pull_request", return_value=_Result()) as eval_mock, \
             patch("personas.tpm.persona.publish_tpm_evaluation") as _pub_mock:
            get_mock.return_value.raise_for_status = lambda: None
            get_mock.return_value.json.return_value = fake_pr
            out = d.dispatch("issue_comment", payload)

    assert out["status"] == "dispatched"
    assert out["trigger"] == "recheck"
    assert out["result"] == "pass"
    eval_mock.assert_called_once()
    # Pure evaluate now takes only pr_body; head_sha / pr_number flow
    # to publish_tpm_evaluation per spec 0002's pure/impure split.
    pub_kwargs = _pub_mock.call_args.kwargs
    assert pub_kwargs["head_sha"] == "abc123"
    assert pub_kwargs["pr_number"] == 42


def test_author_only_cannot_delete_learnings(_no_install_lookups, monkeypatch):
    payload = _comment_payload(body="/grug learnings delete abc123")
    payload["comment"]["id"] = 91
    monkeypatch.setattr(d, "_actor_permission", lambda *_: "read")
    deleted = []
    monkeypatch.setattr("interactive._wake_learnings_delete", lambda repo, digest: deleted.append(digest))
    replies = []
    monkeypatch.setattr("interactive._reply", lambda token_fn, owner, repo, number, body: replies.append(body))
    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get") as get_mock:
        get_mock.return_value.raise_for_status = lambda: None
        get_mock.return_value.json.return_value = {"head": {"sha": "abc123"}, "body": ""}
        out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "write access" in replies[0]
    assert deleted == []


def test_author_only_learnings_list_hides_author_login(_no_install_lookups, monkeypatch):
    payload = _comment_payload(body="/grug learnings list")
    payload["comment"]["id"] = 92
    monkeypatch.setattr(d, "_actor_permission", lambda *_: "read")
    monkeypatch.setattr("interactive._wake_learnings_list", lambda _repo: [
        {"text": "keep tests", "author": "teacher-login", "source_pr": 3, "usage_count": 0},
    ])
    replies = []
    monkeypatch.setattr("interactive._post_reply", lambda token, owner, repo, number, body: replies.append(body))
    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get") as get_mock:
        get_mock.return_value.raise_for_status = lambda: None
        get_mock.return_value.json.return_value = {"head": {"sha": "abc123"}, "body": ""}
        out = d.dispatch("issue_comment", payload)
    assert out["status"] == "dispatched"
    assert "teacher-login" not in replies[0]


def test_non_author_with_write_perm_authorized(_no_install_lookups):
    payload = _comment_payload(body="/grug recheck", sender_login="bob", pr_author="alice")
    fake_pr = {"head": {"sha": "def456"}, "body": ""}

    class _Result:
        passed = False

    perm_responses = [
        # First call: permission lookup
        {"raise_for_status": None, "json": {"permission": "write"}},
        # Second call: PR fetch
        {"raise_for_status": None, "json": fake_pr},
    ]
    call_idx = [0]

    def _httpx_get(*args, **kwargs):
        resp = perm_responses[call_idx[0]]
        call_idx[0] += 1

        class _R:
            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return resp["json"]
        return _R()

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get", side_effect=_httpx_get), \
             patch("personas.tpm.persona.evaluate_pull_request", return_value=_Result()), \
             patch("personas.tpm.persona.publish_tpm_evaluation"):
            out = d.dispatch("issue_comment", payload)

    assert out["status"] == "dispatched"
    assert out["result"] == "fail"


def test_non_author_with_read_perm_rejected(_no_install_lookups, monkeypatch):
    import interactive

    # The refusal is answered (grug#1722): keep that reply off the network.
    monkeypatch.setattr(interactive, "httpx", _InteractiveHttp())
    payload = _comment_payload(body="/grug recheck", sender_login="random", pr_author="alice")

    def _httpx_get(*args, **kwargs):
        class _R:
            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return {"permission": "read"}
        return _R()

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get", side_effect=_httpx_get):
            out = d.dispatch("issue_comment", payload)

    assert out["status"] == "no_op"
    assert "lacks write perm" in out["reason"]


def test_non_allowlisted_install_no_ops(monkeypatch):
    monkeypatch.setattr(d, "is_install_allowlisted", lambda _id: False)
    monkeypatch.setattr(d, "is_persona_enabled", lambda *_: True)
    payload = _comment_payload(body="/grug recheck")
    out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "not allowlisted" in out["reason"]


def test_tpm_disabled_per_repo_no_ops(monkeypatch):
    monkeypatch.setattr(d, "is_install_allowlisted", lambda _id: True)
    monkeypatch.setattr(d, "is_persona_enabled", lambda *_: False)
    payload = _comment_payload(body="/grug recheck")
    out = d.dispatch("issue_comment", payload)
    assert out["status"] == "no_op"
    assert "tpm disabled" in out["reason"]


@pytest.mark.parametrize(
    ("verb", "persona"), [("recheck", "Chief"), ("improve", "Elder"), ("fix", None)],
)
def test_perm_lookup_transport_error_answers_only_rerun_commands(
    verb, persona, _no_install_lookups, mock_transport_client, monkeypatch,
):
    """A real permission transport failure answers reruns without authorizing them."""
    import interactive

    replies = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", replies)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "allowed-app[bot]")
    payload = _recheck_payload(sender_login="unlisted-app[bot]", verb=verb)
    client = mock_transport_client(raise_exc=httpx.ConnectError("fixture transport failure"))

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=client.get) as lookup, \
         patch("personas.tpm.persona.evaluate_pull_request") as evaluate:
        out = d.dispatch("issue_comment", payload)

    assert out == {"status": "skip", "reason": "perm_lookup_transport_failed"}
    lookup.assert_called_once()
    assert "/collaborators/unlisted-app%5Bbot%5D/permission" in lookup.call_args.args[0]
    evaluate.assert_not_called()
    if persona is None:
        assert replies.posts == []
    else:
        assert len(replies.posts) == 1
        assert "permission lookup failed" in replies.posts[0]["body"]
        assert f"/grug {verb}" in replies.posts[0]["body"]
        assert persona in replies.posts[0]["body"]


def test_pr_fetch_transport_error_returns_skip(_no_install_lookups, mock_transport_client):
    """async-blocker-hunter F-01: transport error during PR re-fetch
    must return skip + log, not 500.

    Real-transport-backed (issue #105): ReadTimeout comes from
    httpx.MockTransport handler raising.
    """
    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    client = mock_transport_client(raise_exc=httpx.ReadTimeout("github.com slow"))

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
            out = d.dispatch("issue_comment", payload)

    assert out["status"] == "skip"
    assert "transport" in out["reason"]


def test_recheck_unexpected_raise_contained_not_500(_no_install_lookups):
    """FLINT on #575: main.py forwards dispatch() exceptions into a
    webhook 500 and GitHub does NOT auto-redeliver on 5xx — an
    unexpected raise from evaluate/publish must be contained by the
    recheck final guard (mirror of
    test_pull_request_publish_unexpected_raise_hits_final_guard)."""
    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    fake_pr = {"head": {"sha": "abc123"}, "body": "irrelevant"}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get") as get_mock, \
             patch("personas.tpm.persona.evaluate_pull_request",
                   side_effect=RuntimeError("evaluator regression")):
            get_mock.return_value.raise_for_status = lambda: None
            get_mock.return_value.json.return_value = fake_pr
            out = d.dispatch("issue_comment", payload)

    assert out == {"status": "skip", "trigger": "recheck", "reason": "unhandled_error"}


def test_recheck_publish_failed_sentinel_returns_skip(_no_install_lookups):
    """#550: publish no longer raises on a failed publish — the seam
    returns the sentinel. The recheck path must map it to the same
    skip/publish_failed shape it returned pre-migration (and the seam
    already recorded the honest errored Activity row)."""
    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    fake_pr = {"head": {"sha": "abc123"}, "body": "irrelevant"}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get") as get_mock, \
             patch("personas.tpm.persona.evaluate_pull_request") as eval_mock, \
             patch("personas.tpm.persona.publish_tpm_evaluation",
                   return_value={"persona": "tpm", "result": "publish_failed"}):
            eval_mock.return_value = type("R", (), {"passed": True})()
            get_mock.return_value.raise_for_status = lambda: None
            get_mock.return_value.json.return_value = fake_pr
            out = d.dispatch("issue_comment", payload)

    assert out == {"status": "skip", "trigger": "recheck", "reason": "publish_failed"}


def test_recheck_resultless_map_lands_in_guard_not_500(_no_install_lookups):
    """The result_map subscript sits INSIDE the recheck final guard on
    purpose: a seam regression returning a map without "result" must
    yield skip/unhandled_error, not a webhook 500 (GitHub does not
    redeliver on 5xx). A refactor hoisting the subscript above the try
    fails this test."""
    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    fake_pr = {"head": {"sha": "abc123"}, "body": "irrelevant"}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")):
        with patch("httpx.get") as get_mock, \
             patch("personas.tpm.persona.evaluate_pull_request") as eval_mock, \
             patch("personas.tpm.persona.publish_tpm_evaluation",
                   return_value={"persona": "tpm"}):
            eval_mock.return_value = type("R", (), {"passed": True})()
            get_mock.return_value.raise_for_status = lambda: None
            get_mock.return_value.json.return_value = fake_pr
            out = d.dispatch("issue_comment", payload)

    assert out == {"status": "skip", "trigger": "recheck", "reason": "unhandled_error"}


# --- #782: recheck must evaluate the same checks the webhook path does ---

# A Hunt Plan that passes every pure check and closes #7. The ONLY thing
# that can fail it is the linked issue's unchecked box - so a "pass" from
# either path below can only come from the linked-issue check not running.
_PR_BODY_CLOSES_7 = (
    "## Why\nbecause we need it badly\n"
    "## Acceptance criteria\n- a\n- b\n- c\n"
    "## Out of scope\nx\nSize: S\ncloses #7"
)
_ISSUE_7_ONE_BOX_OPEN = "## Acceptance criteria\n- [x] done\n- [ ] still open\n"


def _pull_request_payload(pr_extra=None):
    """The same PR as `_comment_payload` (myorg/myrepo #42, install 1),
    arriving as a `pull_request` webhook instead of a comment."""
    return {
        "action": "opened",
        "pull_request": {
            "number": 42,
            "body": _PR_BODY_CLOSES_7,
            "head": {"sha": "abc123"},
            "user": {"login": "alice"},
            **(pr_extra or {}),
        },
        "repository": {
            "id": 100, "name": "myrepo",
            "owner": {"login": "myorg"}, "full_name": "myorg/myrepo",
        },
        "installation": {"id": 1},
    }


def _fake_github(
    issue_7=_ISSUE_7_ONE_BOX_OPEN, *, issue_exc=None, parent_of_7=1, pr_extra=None,
):
    """One fake GitHub for BOTH paths: the PR re-fetch only recheck needs,
    and the linked-issue fetch both paths must make. Anything else is a
    call the test did not model and must not be silently absorbed."""
    def _get(url, **_kw):
        class _R:
            def __init__(self, body):
                self._body = body

            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return self._body

        if url.endswith("/repos/myorg/myrepo/pulls/42"):
            return _R({
                "head": {"sha": "abc123"}, "body": _PR_BODY_CLOSES_7,
                **(pr_extra or {}),
            })
        if url.endswith("/repos/myorg/myrepo/issues/7/parent"):
            # grug#1034's facts fetcher: 404 means "no parent", not a failure.
            if issue_exc is not None:
                raise issue_exc
            if parent_of_7 is None:
                r = _R({"message": "Not Found"})
                r.status_code = 404
                return r
            return _R({"number": parent_of_7})
        if url.endswith("/repos/myorg/myrepo/issues/7"):
            if issue_exc is not None:
                raise issue_exc
            return _R({"body": issue_7})
        raise AssertionError(f"unmodelled GitHub call: {url}")
    return _get


def _run_both_paths(_github_get, pr_extra=None):
    """Drive the pull_request webhook AND `/grug recheck` for the same PR
    through the REAL evaluator, capturing the TpmEvaluation each path
    hands to the publisher. Returns (webhook_out, webhook_eval,
    recheck_out, recheck_eval)."""
    captured: list[tpm_persona.TpmEvaluation] = []

    def _publish(evaluation, **_kw):
        captured.append(evaluation)
        return {"persona": "tpm", "result": "pass" if evaluation.passed else "fail"}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_github_get), \
         patch("personas.tpm.persona.publish_tpm_evaluation", side_effect=_publish), \
         patch("personas.tpm.ticket_compliance_run.run_ticket_compliance",
               return_value={"status": "ok"}):
        webhook_out = d.dispatch("pull_request", _pull_request_payload(pr_extra))
        recheck_out = d.dispatch(
            "issue_comment",
            _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice"),
        )
    assert len(captured) == 2, captured
    return webhook_out, captured[0], recheck_out, captured[1]


@pytest.fixture
def _tpm_only(monkeypatch):
    """Allowlisted install, Chief the only persona on - so the webhook
    path's `personas` list holds exactly the tpm result."""
    monkeypatch.setattr(d, "is_install_allowlisted", lambda _id: True)
    monkeypatch.setattr(d, "is_persona_enabled", lambda *a: a[2] == "tpm")
    monkeypatch.setattr(
        d,
        "get_repo_config",
        lambda *_a: {
            "tpm_enabled": True,
            "code_reviewer_enabled": False,
            "guard_enabled": False,
            "smasher_enabled": False,
            "walkthrough_enabled": False,
        },
    )


def test_recheck_and_webhook_agree_on_unchecked_linked_issue(_tpm_only):
    """#782 acceptance: recheck and the pull_request webhook must produce
    the SAME verdict for a PR whose linked issue has an unchecked box.

    Comparative on purpose. Asserting only "recheck now fails" would stay
    green if a later refactor made BOTH paths fail open; asserting only
    equality would stay green for the same reason. Both together pin the
    honest outcome: the two paths agree, AND what they agree on is the
    red the unchecked box earns."""
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(),
    )

    # Same per-check results, check for check - not just the same rollup.
    assert recheck_eval.results == webhook_eval.results
    assert recheck_eval.passed is webhook_eval.passed
    assert recheck_eval.conclusion == webhook_eval.conclusion

    # ...and that shared verdict is the honest one.
    assert webhook_out["personas"][0]["result"] == "fail"
    assert recheck_out["result"] == "fail"
    lic = {r.name: r for r in recheck_eval.results}["linked-issue-completeness"]
    assert lic.passed is False and lic.skipped is False
    assert "#7" in lic.detail and "still open" in lic.detail


def test_recheck_fetch_failure_still_fails_open_but_visibly_skipped(_tpm_only):
    """#782 criterion 4: a GitHub blip fetching the linked issue must NOT
    block the merge - and criterion 3: it must not render as a pass
    either. Both paths fall open identically, the check is `skipped`,
    and the title stops claiming all six ran."""
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(issue_exc=httpx.ConnectError("github.com unreachable")),
    )

    assert recheck_eval.results == webhook_eval.results
    assert webhook_out["personas"][0]["result"] == "pass"
    assert recheck_out["result"] == "pass"
    lic = {r.name: r for r in recheck_eval.results}["linked-issue-completeness"]
    assert lic.passed is True and lic.skipped is True

    title, summary = tpm_persona._summary(list(recheck_eval.results))
    assert "all 9 checks" not in title
    assert "8/13 checks" in title and "plan first, ticket done, which epic, box proof, in scope skipped" in title
    assert "| ticket done | skipped |" in summary
    assert "| in scope | skipped |" in summary


def test_recheck_and_webhook_agree_that_an_orphan_ticket_blocks(_tpm_only):
    """grug#1034 through the REAL evaluator on both paths: #7's boxes are all
    ticked, so the only red is `which epic` - its native parent is missing
    (404) and its body names none."""
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(issue_7="## Acceptance criteria\n- [x] done\n", parent_of_7=None),
    )
    assert recheck_eval.results == webhook_eval.results
    assert webhook_out["personas"][0]["result"] == "fail"
    assert recheck_out["result"] == "fail"
    epic = {r.name: r for r in recheck_eval.results}["linked-issue-epic"]
    assert epic.passed is False and epic.skipped is False and "#7" in epic.detail


def test_recheck_and_webhook_pass_when_the_ticket_has_a_parent(_tpm_only):
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(issue_7="## Acceptance criteria\n- [x] done\n", parent_of_7=3),
    )
    assert recheck_eval.results == webhook_eval.results
    assert webhook_out["personas"][0]["result"] == "pass"
    assert recheck_out["result"] == "pass"
    epic = {r.name: r for r in recheck_eval.results}["linked-issue-epic"]
    assert epic.passed is True and epic.skipped is False


_AGENT_ATTRIBUTION = "\n<!-- grug:agent-authored -->\n"
_OPERATOR_FOOTER_NO_WHY = {
    # grug#1251: an operator session's PR - agent footer, no `## Why`.
    "body": _PR_BODY_CLOSES_7.replace("## Why\n", "## Context\n")
    + _AGENT_ATTRIBUTION,
    "user": {"login": "alice", "type": "User"},
    "author_association": "COLLABORATOR",
}


def test_recheck_and_webhook_both_check_an_operator_agent_pr(_tpm_only):
    """grug#1251 through the REAL evaluator on both paths: the operator's
    agent footer no longer switches Chief off, so the missing `## Why`
    fails on the webhook AND on `/grug recheck`."""
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(
            issue_7="## Acceptance criteria\n- [x] done\n",
            pr_extra=_OPERATOR_FOOTER_NO_WHY,
        ),
        pr_extra=_OPERATOR_FOOTER_NO_WHY,
    )
    assert recheck_eval.results == webhook_eval.results
    assert webhook_eval.conclusion == recheck_eval.conclusion == "failure"
    assert webhook_eval.rule == recheck_eval.rule == tpm_persona.RULE_OPERATOR_CHECKED
    assert [r.name for r in recheck_eval.results if not r.passed] == ["why"]
    assert webhook_out["personas"][0]["result"] == "fail"
    assert recheck_out["result"] == "fail"


def test_recheck_and_webhook_enforce_the_plan_for_an_app_author(_tpm_only):
    extra = {
        **_OPERATOR_FOOTER_NO_WHY,
        "user": {"login": "lane[bot]", "type": "Bot"},
        "author_association": "NONE",
    }
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(issue_7="## Acceptance criteria\n- [x] done\n", pr_extra=extra),
        pr_extra=extra,
    )
    # The Chief enforcement ticket requires both entry points to reject a missing Why on App PRs.
    assert webhook_eval.conclusion == recheck_eval.conclusion == "failure"
    assert webhook_eval.results == recheck_eval.results
    assert [r.name for r in recheck_eval.results if not r.passed] == ["why"]
    assert webhook_out["personas"][0]["result"] == recheck_out["result"] == "fail"


@pytest.mark.parametrize(("parent", "conclusion", "published_result"), [
    (3, "success", "pass"),
    (None, "failure", "fail"),
], ids=["epic-linked", "orphan"])
def test_recheck_and_webhook_enforce_epic_membership_for_an_app_author(
    _tpm_only, parent, conclusion, published_result,
):
    """The Chief enforcement ticket requires success for a complete, epic-linked App plan."""
    body = _PR_BODY_CLOSES_7.replace("## Acceptance criteria", "## Test plan")
    body = body.replace("Size: S\ncloses #7", "## Size\nS\n\nRefs #7")
    extra = {
        **_OPERATOR_FOOTER_NO_WHY,
        "body": body + _AGENT_ATTRIBUTION,
        "user": {"login": "lane[bot]", "type": "Bot"},
        "author_association": "NONE",
    }
    webhook_out, webhook_eval, recheck_out, recheck_eval = _run_both_paths(
        _fake_github(issue_7="## Acceptance criteria\n- [x] done\n",
                     parent_of_7=parent, pr_extra=extra),
        pr_extra=extra,
    )
    assert webhook_eval.conclusion == recheck_eval.conclusion == conclusion
    assert webhook_eval.results == recheck_eval.results
    epic = next(r for r in recheck_eval.results if r.name == "linked-issue-epic")
    assert epic.passed == (parent is not None) and not epic.skipped
    assert webhook_out["personas"][0]["result"] == recheck_out["result"] == published_result


def test_recheck_and_webhook_check_an_outside_human_with_a_marker(_tpm_only):
    """grug#1629: a fork contributor pastes a session link; both paths run
    the full Hunt Plan and the missing `## Why` fails."""
    extra = {**_OPERATOR_FOOTER_NO_WHY, "author_association": "CONTRIBUTOR"}
    _, webhook_eval, _, recheck_eval = _run_both_paths(
        _fake_github(
            issue_7="## Acceptance criteria\n- [x] done\n", pr_extra=extra,
        ),
        pr_extra=extra,
    )
    assert webhook_eval.conclusion == recheck_eval.conclusion == "failure"
    assert webhook_eval.rule == recheck_eval.rule == tpm_persona.RULE_CHECKED


def test_recheck_reads_the_repository_settings_like_the_webhook(_tpm_only, monkeypatch):
    """A row the repository made blocking is red on both paths."""
    from personas.tpm.dor_checks import CheckResult

    stored = d.get_repo_config()
    seen = []
    monkeypatch.setattr(
        tpm_persona, "evaluate_pull_request",
        lambda *_a, advisory_checks, **_kw: seen.append(advisory_checks) or tpm_persona.TpmEvaluation(
            passed="in-scope" in advisory_checks,
            conclusion="success" if "in-scope" in advisory_checks else "failure",
            results=(CheckResult(name="in-scope", passed=False, detail="other files"),),
            rule=tpm_persona.RULE_CHECKED,
        ),
    )
    github = _fake_github(issue_7="## Acceptance criteria\n- [x] done\n")
    for blocking in (True, False):
        monkeypatch.setattr(d, "get_repo_config", lambda *_a, on=blocking: {**stored, "tpm_in_scope_blocking": on})
        _, webhook_eval, recheck_out, recheck_eval = _run_both_paths(github)
        assert webhook_eval.conclusion == recheck_eval.conclusion == ("failure" if blocking else "success")
        assert recheck_out["result"] == ("fail" if blocking else "pass")
    assert ["in-scope" in checks for checks in seen] == [False, False, True, True]


def test_recheck_publishes_nothing_when_the_settings_cannot_be_read(monkeypatch):
    """The check it would replace may be red for a row the repository made blocking."""
    def _down(*_a):
        raise ConnectionError("store down")

    published = MagicMock()
    monkeypatch.setattr(d, "get_repo_config", _down)
    monkeypatch.setattr(tpm_persona, "publish_tpm_evaluation", published)
    with pytest.raises(ConnectionError):
        d.run_chief_recheck(
            installation_id=5, repo_id=7, owner="o", repo="r", head_sha="abc", pr_number=9, pr_body="B",
        )
    published.assert_not_called()


def test_run_chief_recheck_evaluates_then_publishes(monkeypatch):
    """The shared function behind `/grug recheck` and the poller's Chief
    self-heal: evaluate with the PR body, publish at the given head."""
    import personas.tpm.issue_fetcher as fetchers

    seen = {}
    monkeypatch.setattr(fetchers, "build_issue_fetcher", lambda **kw: "F")
    monkeypatch.setattr(fetchers, "build_issue_facts_fetcher", lambda **kw: "FF")
    monkeypatch.setattr(fetchers, "build_merged_siblings_fetcher", lambda **kw: "S")

    def _eval(body, fetch_issue=None, fetch_issue_facts=None, author_trusted=False,
              fetch_changed_files=None, advisory_checks=None, fetch_siblings=None):
        seen["eval"] = (body, fetch_issue, fetch_issue_facts, fetch_changed_files,
                        advisory_checks)
        seen["siblings"] = fetch_siblings
        seen["trusted"] = author_trusted
        return "EVAL"

    def _publish(evaluation, **kw):
        seen["publish"] = (evaluation, kw)
        return {"persona": "tpm", "result": "pass"}

    monkeypatch.setattr(tpm_persona, "evaluate_pull_request", _eval)
    monkeypatch.setattr(tpm_persona, "publish_tpm_evaluation", _publish)
    monkeypatch.setattr(d, "get_repo_config", lambda *_a: {})
    evaluation, result_map = d.run_chief_recheck(
        installation_id=5, repo_id=7, owner="o", repo="r", head_sha="abc", pr_number=9, pr_body="B",
    )
    assert evaluation == "EVAL" and result_map["result"] == "pass"
    body, fi, ff, fcf, ac = seen["eval"]
    assert body == "B" and fi == "F" and ff == "FF" and seen["siblings"] == "S"
    assert callable(fcf)  # the shared changed-files fetcher is wired through
    assert "in-scope" in ac  # advisory set passed through
    assert seen["trusted"] is False  # No operator attribution without author metadata.
    assert seen["publish"][1] == {
        "installation_id": 5, "owner": "o", "repo": "r", "head_sha": "abc",
        "pr_number": 9, "advisory_checks": ac,
    }


# --- grug#1270: a rate-limited command is KEPT, never dropped --------------


class _InteractiveHttp:
    """Answers the command's reply post without touching the network."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.urls: list[str] = []

    def post(self, url: str, **kw: object):
        self.posts.append(kw.get("json") or {})
        self.urls.append(url)
        return _Ok()

    def get(self, url: str, **kw: object):
        return _Ok()


class _Ok:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {}


def _rate_limited_get(*_a: object, **_kw: object):
    request = httpx.Request("GET", "https://api.github.com/repos/myorg/myrepo/pulls/42")
    response = httpx.Response(
        403,
        headers={
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": "1791218759",
            "x-ratelimit-resource": "core",
        },
        request=request,
    )
    raise httpx.HTTPStatusError("rate limited", request=request, response=response)


def test_grug_improve_rate_limited_is_kept_not_dropped(_no_install_lookups, monkeypatch):
    """grug#1270 AC3: the installation's hourly GitHub budget was exhausted,
    so the PR fetch is refused with a 403. The command must be KEPT - deferred
    to the budget's reset - and never dropped with no reply and no retry,
    which is what made the 2026-10-18 burst look like it worked."""
    import interactive

    payload = _comment_payload(body="/grug improve", sender_login="alice", pr_author="alice")
    enqueued: list[dict] = []
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_rate_limited_get), \
         patch("rerun.enqueue_rerun", side_effect=lambda **kw: enqueued.append(kw)):
        out = d.dispatch("issue_comment", payload)

    assert out["status"] == "deferred"
    assert out["reason"] == "github_rate_limited"
    assert enqueued, "the command must be kept on the queue, not dropped"
    assert enqueued[0]["not_before"] == 1791218759.0
    assert enqueued[0]["persona"] == "code_reviewer"
    assert http.posts and "budget" in str(http.posts[0].get("body", ""))


def test_grug_improve_that_is_not_rate_limited_still_runs(_no_install_lookups, monkeypatch):
    """A plain permission 403 is NOT a budget problem: it must not be
    answered by waiting for the window to reset."""
    import interactive

    payload = _comment_payload(body="/grug improve", sender_login="alice", pr_author="alice")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)

    def _forbidden(*_a: object, **_kw: object):
        request = httpx.Request("GET", "https://api.github.com/repos/myorg/myrepo/pulls/42")
        response = httpx.Response(403, request=request)
        raise httpx.HTTPStatusError("forbidden", request=request, response=response)

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_forbidden), \
         patch("rerun.enqueue_rerun") as enq:
        out = d.dispatch("issue_comment", payload)

    assert out["status"] == "skip" and out["reason"] == "pr_fetch_failed"
    enq.assert_not_called()


def _forbidden_get(*_a: object, **_kw: object):
    request = httpx.Request("GET", "https://api.github.com/repos/myorg/myrepo/pulls/42")
    response = httpx.Response(403, request=request)
    raise httpx.HTTPStatusError("forbidden", request=request, response=response)


def _timeout_get(*_a: object, **_kw: object):
    raise httpx.ReadTimeout("github.com slow")


@pytest.mark.parametrize("verb", ["improve", "resume", "review"])
@pytest.mark.parametrize("fetch,reason", [
    (_forbidden_get, "pr_fetch_failed"),
    (_timeout_get, "pr_fetch_transport_failed"),
])
def test_an_elder_command_whose_pr_fetch_fails_is_answered(
    _no_install_lookups, monkeypatch, verb, fetch, reason,
):
    """grug#1430: a PR fetch that fails leaves no head to queue against, so
    the command is ANSWERED ("comment again") instead of skipped in silence."""
    import interactive

    payload = _comment_payload(body=f"/grug {verb}", sender_login="alice", pr_author="alice")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr(d, "_actor_permission", lambda *a: "write")  # `review` asks for it

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=fetch), \
         patch("rerun.enqueue_rerun") as enq:
        out = d.dispatch("issue_comment", payload)

    assert out["status"] == "skip" and out["reason"] == reason
    enq.assert_not_called()
    bodies = [str(p.get("body", "")) for p in http.posts]
    assert len(bodies) == 1
    assert "could not read this PR" in bodies[0]
    assert f"/grug {verb}` again" in bodies[0]


def test_a_recheck_whose_pr_fetch_fails_is_answered(
    _no_install_lookups, monkeypatch,
):
    """#2297: a failed Chief PR fetch gets the same answer as an Elder rerun."""
    import interactive

    payload = _comment_payload(body="/grug recheck", sender_login="alice", pr_author="alice")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_forbidden_get):
        out = d.dispatch("issue_comment", payload)

    assert out["status"] == "skip"
    assert len(http.posts) == 1
    assert "could not read this PR" in http.posts[0]["body"]
    assert "/grug recheck` again" in http.posts[0]["body"]


def test_budget_reset_epoch_defers_when_the_budget_is_low(monkeypatch):
    """grug#1270: below the floor of the installation's hourly budget, a
    re-run waits for the reset instead of spending what is left."""
    import github_app_auth

    monkeypatch.setattr(
        github_app_auth, "core_rate_limit", lambda token: (10, 5000, 1791218759),
    )
    monkeypatch.setattr(
        github_app_auth, "with_install_token_retry", lambda iid, fn: fn("tok"),
    )
    assert d._budget_reset_epoch(1) == 1791218759.0


def test_budget_reset_epoch_is_zero_while_there_is_budget(monkeypatch):
    import github_app_auth

    monkeypatch.setattr(
        github_app_auth, "core_rate_limit", lambda token: (4000, 5000, 1791218759),
    )
    monkeypatch.setattr(
        github_app_auth, "with_install_token_retry", lambda iid, fn: fn("tok"),
    )
    assert d._budget_reset_epoch(1) == 0.0


def test_budget_reset_epoch_is_zero_when_the_budget_cannot_be_read(monkeypatch):
    """An unreadable budget must never block a command."""
    import github_app_auth

    monkeypatch.setattr(github_app_auth, "core_rate_limit", lambda token: None)
    monkeypatch.setattr(
        github_app_auth, "with_install_token_retry", lambda iid, fn: fn("tok"),
    )
    assert d._budget_reset_epoch(1) == 0.0


# --- grug#1445: an allowed App Bot runs Elder re-runs like a collaborator ---

_ALLOWED_BOTS = {"loom-brain[bot]", "loom-station[bot]"}


def _improve_payload(
    *,
    sender_login: str = "loom-brain[bot]",
    sender_type: str = "Bot",
    pr_author: str = "alice",
    install_id: int = 1,
    repo_id: int = 100,
    comment_id: int = 777,
) -> dict:
    return {
        "action": "created",
        "issue": {
            "number": 42,
            "user": {"login": pr_author},
            "pull_request": {"url": "..."},
        },
        "comment": {"body": "/grug improve", "id": comment_id},
        "repository": {
            "id": repo_id, "name": "myrepo",
            "owner": {"login": "myorg"}, "full_name": "myorg/myrepo",
        },
        "installation": {"id": install_id},
        "sender": {"login": sender_login, "type": sender_type},
    }


def _pr_response(sha: str = "abc123"):
    class _R:
        def raise_for_status(self_inner):
            pass

        def json(self_inner):
            return {"head": {"sha": sha}, "body": ""}

    return _R()


def test_allowed_app_bot_queues_improve_with_no_collaborator_record(
    _no_install_lookups, monkeypatch,
):
    """An allowed App Bot (not the PR author, no collaborator record) queues
    an Elder re-run on the head."""
    import interactive
    import review_label

    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot], loom-station[bot]")
    monkeypatch.setattr(d, "_budget_reset_epoch", lambda _id: 0.0)
    # No review is in flight on this head.
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "absent")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)

    enqueued: list[dict] = []

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", return_value=_pr_response()), \
         patch("rerun.enqueue_rerun", side_effect=lambda **kw: enqueued.append(kw)):
        out = d.dispatch("issue_comment", _improve_payload())

    assert out["status"] == "dispatched"
    assert out["persona"] == "code_reviewer"
    assert enqueued, "the allowed bot's improve must queue an Elder re-run"
    assert enqueued[0]["persona"] == "code_reviewer"
    assert enqueued[0]["repo"] == "myorg/myrepo"
    # Only the PR fetch is made - the collaborator lookup is short circuited.
    # The command is an `issue_comment`, so the reaction goes to issues/comments
    # and is the only post: no reply comment (grug#1433).
    assert http.urls == [
        "https://api.github.com/repos/myorg/myrepo/issues/comments/777/reactions",
    ]
    assert http.posts == [{"content": "eyes"}]


def test_unknown_app_bot_is_refused_with_a_reply(
    _no_install_lookups, monkeypatch, mock_transport_client,
):
    """A Bot outside the allowed list is refused with a reply naming why,
    and no Elder re-run is queued."""
    import interactive

    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot], loom-station[bot]")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)

    client = mock_transport_client(status_codes=[404], json_bodies=[{}])
    enqueued: list[dict] = []

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)), \
         patch("rerun.enqueue_rerun", side_effect=lambda **kw: enqueued.append(kw)):
        out = d.dispatch(
            "issue_comment",
            _improve_payload(sender_login="random-bot[bot]", sender_type="Bot"),
        )

    assert out["status"] == "skip"
    assert out["reason"] == "perm_lookup_failed"
    assert not enqueued, "an unknown bot must not queue an Elder re-run"
    assert len(http.posts) == 1
    body = str(http.posts[0].get("body", ""))
    assert "refused" in body and "/grug improve" in body


# --- grug#1722: recheck is answered, and an allowed App bot may run it ------


def _recheck_payload(*, sender_login: str, sender_type: str = "Bot", verb: str = "recheck") -> dict:
    payload = _improve_payload(sender_login=sender_login, sender_type=sender_type)
    payload["comment"] = {"body": f"/grug {verb}", "id": 778}
    return payload


class _FakeResult:
    passed = True


def test_allowed_app_bot_recheck_runs_chief_with_no_collaborator_lookup(
    _no_install_lookups, monkeypatch,
):
    """#1722: an allowed App bot (not the PR author, no collaborator record)
    starts a Chief run with /grug recheck, like it does an Elder re-run."""
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot], loom-station[bot]")
    urls: list[str] = []

    def _get(url, **_kw):
        urls.append(url)
        return _pr_response()

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_get), \
         patch("personas.tpm.persona.evaluate_pull_request", return_value=_FakeResult()) as ev, \
         patch("personas.tpm.persona.publish_tpm_evaluation"), \
         patch("interactive._post_reaction") as reaction:
        out = d.dispatch("issue_comment", _recheck_payload(sender_login="loom-brain[bot]"))

    assert out["status"] == "dispatched"
    assert out["trigger"] == "recheck"
    ev.assert_called_once()
    reaction.assert_called_once_with("tok", "myorg", "myrepo", 778, "+1")
    assert not any("/collaborators/" in u for u in urls), urls


def test_unlisted_app_bot_recheck_is_refused_with_a_reply(
    _no_install_lookups, monkeypatch, mock_transport_client,
):
    """#1722: a bot off the allowed list is still refused, and the refusal is
    answered on the pull request instead of dropped."""
    import interactive

    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot]")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)
    client = mock_transport_client(status_codes=[404], json_bodies=[{}])

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)), \
         patch("personas.tpm.persona.evaluate_pull_request") as ev:
        out = d.dispatch("issue_comment", _recheck_payload(sender_login="random-bot[bot]"))

    assert out["status"] == "skip"
    assert out["reason"] == "perm_lookup_failed"
    ev.assert_not_called()
    assert len(http.posts) == 1
    body = str(http.posts[0].get("body", ""))
    assert "refused" in body and "/grug recheck" in body
    assert "the permission lookup failed" in body
    assert "Chief" in body and "re-run Elder" not in body


def test_recheck_from_a_user_without_write_is_refused_with_a_reply(
    _no_install_lookups, monkeypatch,
):
    """#1722: a human who is neither the author nor a write collaborator is
    told why, once, as the Elder re-run verbs already are."""
    import interactive

    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", lambda key: True)

    class _Perm:
        def raise_for_status(self):
            return None

        def json(self):
            return {"permission": "read"}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", return_value=_Perm()):
        out = d.dispatch(
            "issue_comment",
            _recheck_payload(sender_login="random", sender_type="User"),
        )

    assert out["status"] == "no_op"
    assert "lacks write perm" in out["reason"]
    assert len(http.posts) == 1
    body = str(http.posts[0].get("body", ""))
    assert "refused" in body and "/grug recheck" in body
    assert "no write role" in body


def test_allowed_app_bot_keeps_the_strict_gate_for_other_verbs(
    _no_install_lookups, monkeypatch, mock_transport_client,
):
    """#1722: the bot shortcut opens `recheck` and the Elder re-run verbs and
    nothing else. `fix` commits to the PR branch, so it still takes the
    author-or-write gate: the lookup runs, fails for an App, and it skips."""
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot]")
    client = mock_transport_client(status_codes=[404], json_bodies=[{}])
    urls: list[str] = []

    def _get(url, *a, **kw):
        urls.append(url)
        return client.get(url, *a, **kw)

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_get):
        out = d.dispatch(
            "issue_comment", _recheck_payload(sender_login="loom-brain[bot]", verb="fix"),
        )

    assert out["status"] == "skip"
    assert out["reason"] == "perm_lookup_failed"
    assert any("/collaborators/" in u for u in urls), urls


# --- #2268: `/grug review` needs a write role or a listed App ----------------


@pytest.fixture
def review_world(_no_install_lookups, monkeypatch):
    """The command path down to the queue: GitHub's role lookup, the claim
    store and the reply are stand-ins; everything between them runs."""
    import interactive
    import review_label

    world = {"role": "read", "claims": {}, "queued": [], "lookups": [], "reply_error": None, "now": 0}
    monkeypatch.setenv("GRUG_ALLOWED_APP_BOT_LOGINS", "loom-brain[bot]")
    monkeypatch.setattr(d, "_budget_reset_epoch", lambda _id: 0.0)
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "absent")
    http = _InteractiveHttp()
    monkeypatch.setattr(interactive, "httpx", http)
    monkeypatch.setattr(interactive, "_pause_after_wake", lambda *a: ("false", "Elder is reviewing this PR."))
    monkeypatch.setattr(interactive, "_mark_reviewing", lambda **k: None)
    monkeypatch.setattr(interactive, "_already_reviewed_answer", lambda **k: None)
    replies = []

    def _post_reply(_token, _owner, _repo, pr_number, body):
        if world["reply_error"]:
            raise world["reply_error"]
        replies.append((pr_number, body))

    monkeypatch.setattr(interactive, "_post_reply", _post_reply)
    world["replies"] = replies

    def _claim(key, *, ttl_seconds=86400):
        if world["claims"] is None:
            raise RuntimeError("db down")
        if world["claims"].get(key, 0) > world["now"]:
            return False
        world["claims"][key] = world["now"] + ttl_seconds
        return True

    monkeypatch.setattr("adapters.pg_install_store.claim_delivery", _claim)
    monkeypatch.setattr(
        "adapters.pg_install_store.release_delivery", lambda key: world["claims"].pop(key))
    monkeypatch.setattr("github_app_auth.with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr("rerun.enqueue_rerun", lambda **kw: world["queued"].append(kw))

    def _get(url, **_kw):
        if "/collaborators/" not in url:
            return _pr_response()
        world["lookups"].append(url)
        if isinstance(world["role"], Exception):
            raise world["role"]
        status = 200 if world["role"] else 404
        return httpx.Response(
            status, json={"permission": world["role"]}, request=httpx.Request("GET", url))

    monkeypatch.setattr("httpx.get", _get)
    return world


def _command(verb, *, sender="contributor", sender_type="User", author="contributor",
             comment_id=901, number=42, repo="myrepo", install_id=1):
    payload = _comment_payload(
        body=f"/grug {verb}", sender_login=sender, pr_author=author, install_id=install_id)
    payload["repository"]["name"] = repo
    payload["sender"]["type"] = sender_type
    payload["comment"]["id"] = comment_id
    payload["issue"]["number"] = number
    return d.dispatch("issue_comment", payload)


_NEEDS_ROLE = "`/grug review` needs a write role on this repo or an allowed App."


@pytest.mark.parametrize("role", ["read", "triage", "none"])
@pytest.mark.parametrize("sender", ["contributor", "someone-else"])
def test_review_needs_a_write_role(review_world, role, sender):
    review_world["role"] = role
    out = _command("review", sender=sender)
    assert out == {"status": "no_op", "reason": "sender lacks write perm"}
    assert review_world["queued"] == []
    assert review_world["replies"] == [(42, _NEEDS_ROLE)]


@pytest.mark.parametrize("role", ["write", "maintain", "admin"])
@pytest.mark.parametrize("sender", ["contributor", "someone-else"])
def test_review_runs_for_a_write_role(review_world, role, sender):
    review_world["role"] = role
    assert _command("review", sender=sender)["status"] == "dispatched"
    assert [job["persona"] for job in review_world["queued"]] == ["code_reviewer"]


def test_review_runs_for_a_listed_app_on_any_pull_request(review_world):
    out = _command("review", sender="loom-brain[bot]", sender_type="Bot")
    assert out["status"] == "dispatched" and len(review_world["queued"]) == 1
    assert review_world["lookups"] == []


def test_an_app_that_is_not_listed_is_told_the_same_without_a_lookup(review_world):
    out = _command("review", sender="other[bot]", sender_type="Bot", author="other[bot]")
    assert out["status"] == "no_op" and review_world["queued"] == []
    assert review_world["replies"] == [(42, _NEEDS_ROLE)]
    assert review_world["lookups"] == []


@pytest.mark.parametrize("verb", ["improve", "resume"])
def test_the_author_runs_the_other_elder_commands_without_a_lookup(review_world, verb):
    review_world["role"] = "read"
    assert _command(verb)["status"] == "dispatched"
    assert len(review_world["queued"]) == 1 and review_world["lookups"] == []


def test_the_author_runs_recheck_without_a_lookup(review_world, monkeypatch):
    monkeypatch.setattr("personas.tpm.persona.evaluate_pull_request", lambda *a, **k: _FakeResult())
    monkeypatch.setattr("personas.tpm.persona.publish_tpm_evaluation", MagicMock())
    assert _command("recheck")["status"] == "dispatched"
    assert review_world["lookups"] == []


def test_the_need_for_a_role_is_said_once_per_pull_request(review_world):
    for n, sender in enumerate(["contributor", "contributor", "someone-else"]):
        assert _command("review", sender=sender, comment_id=900 + n)["status"] == "no_op"
    assert review_world["replies"] == [(42, _NEEDS_ROLE)]
    _command("review", number=43)
    assert review_world["replies"] == [(42, _NEEDS_ROLE), (43, _NEEDS_ROLE)]
    review_world["now"] = 300 * 86400
    _command("review")
    assert len(review_world["replies"]) == 2 and review_world["queued"] == []


def test_the_same_number_in_another_repo_or_installation_has_its_own_answer(review_world):
    for where in ({}, {"repo": "other"}, {"install_id": 2}, {}):
        _command("review", **where)
    assert review_world["replies"] == [(42, _NEEDS_ROLE)] * 3


@pytest.mark.parametrize("role", ["", httpx.ConnectError("down")], ids=["http-error", "transport"])
def test_a_role_that_cannot_be_read_is_answered_again_after_ten_minutes(review_world, role):
    review_world["role"] = role
    said = []
    for now, sender in ((0, "someone-else"), (599, "contributor"), (600, "contributor")):
        review_world["now"] = now
        assert _command("review", sender=sender)["status"] == "skip"
        said.append(len(review_world["replies"]))
    assert said == [1, 1, 2]
    for _, body in review_world["replies"]:
        assert "could not read your role" in body and "`/grug review` again" in body
    assert review_world["queued"] == []
    # It does not use up the other answer.
    review_world["role"] = "read"
    _command("review")
    assert review_world["replies"][2:] == [(42, _NEEDS_ROLE)]


def test_an_unreadable_claim_says_nothing(review_world, caplog):
    review_world["claims"] = None
    with caplog.at_level("WARNING"):
        assert _command("review")["status"] == "no_op"
    assert review_world["replies"] == [] and review_world["queued"] == []
    assert "write_role_answer_claim_failed" in caplog.text


def _refused_by_github():
    request = httpx.Request("POST", "https://api.github.com/x")
    return httpx.HTTPStatusError("no", request=request, response=httpx.Response(403, request=request))


@pytest.mark.parametrize("error, answered_next", [
    (_refused_by_github(), True),
    (httpx.ConnectError("down"), True),
    (httpx.ConnectTimeout("slow"), True),
    (RuntimeError("no token"), True),
    (httpx.ReadTimeout("slow"), False),   # the comment may stand
    (httpx.RemoteProtocolError("cut"), False),
], ids=["refused", "no-connection", "connect-timeout", "no-token", "read-timeout", "cut-off"])
def test_only_an_answer_that_surely_did_not_land_is_given_again(review_world, error, answered_next):
    review_world["reply_error"] = error
    assert _command("review")["status"] == "no_op"
    review_world["reply_error"] = None
    _command("review", comment_id=902)
    assert review_world["replies"] == ([(42, _NEEDS_ROLE)] if answered_next else [])


def test_no_label_starts_a_review_by_that_command(review_world):
    out = d._handle_grug_command_label(
        {"label": {"name": "grug:review"}}, delivery_id="d-1")
    assert out["status"] == "no_op" and review_world["queued"] == []


@pytest.mark.parametrize("budget_reset", [0.0, 1791218759.0], ids=["now", "budget-spent"])
def test_a_forced_review_counts_as_queued_when_its_comment_was_written(
    review_world, monkeypatch, budget_reset,
):
    review_world["role"] = "write"
    monkeypatch.setattr(d, "_budget_reset_epoch", lambda _id: budget_reset)
    for verb in ("review", "improve"):
        payload = _comment_payload(body=f"/grug {verb}")
        payload["comment"].update(id=901 if verb == "review" else 902, created_at="2026-01-02T03:04:05Z")
        d.dispatch("issue_comment", payload)
    review, improve = review_world["queued"]
    assert review["forced"] is True and review["queued_at"] == 1767323045.0
    assert "forced" not in improve and "queued_at" not in improve
