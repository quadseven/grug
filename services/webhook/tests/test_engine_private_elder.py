"""Elder reviews an engine:private PR on the Spark arms only (box 3 of
quadseven/infra#7557, leak-guard-allow: the fleet tracker for this repo's work).

The proofs: a marked PR's review, judges and deep append record no cloud
call — even with the cloud chain configured and the Spark arms down; the
family rule's fallback for a marked PR is the Nemotron family; the marker
read is retried like the fleet side reads its labels and fails closed on
the third failure; and an unmarked PR keeps today's arm order.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Backend, BackendConfig, Hunk, judge_findings, review_diff
from personas.code_reviewer import criteria_judge
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import engine_private as ep
from personas.code_reviewer.criteria_coverage import LinkedCriterion
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.judge import _judge_evidence_packet
from personas.tpm.dor_checks import IssueFacts
from personas.tpm.issue_fetcher import issue_facts
from review_evidence import assemble_evidence

GATEWAY_URL = "http://gateway.test/private/v1/chat/completions"
CLOUD_URL = "http://cloud.test/v1/chat/completions"
CODER = "nemotron-3.5-super-vl"
REASONER = "qwen3.5:122b"
LAGUNA = "poolside/laguna-s-2.1"

_TICKET = "quadseven/infra#7557"  # leak-guard-allow: the fleet tracker ticket this box gates, in the owner-qualified shape its cross-repo reader parses


def _openai_json_response(findings_json: str) -> dict:
    return {
        "choices": [{"message": {"content": findings_json, "role": "assistant"}}],
        "model": "test-model-id",
    }


def _findings_answer() -> httpx.Response:
    body = json.dumps({"findings": [
        {"path": "src/x.py", "line": 1, "rule": "null-deref", "severity": "low", "message": "m"},
    ]})
    return httpx.Response(200, json=_openai_json_response(body))


def _hunk() -> Hunk:
    return Hunk(path="src/x.py", body="@@ -1 +1 @@\n-old\n+new")


def _tier(backend: Backend, model: str, url: str) -> BackendConfig:
    return BackendConfig(
        backend=backend, url=url, model=model, key_loader=lambda: "test-key",
        retry_attempts=1, transport_retry_attempts=1,
    )


def _cloud_tier() -> BackendConfig:
    return _tier(Backend.POOLSIDE, LAGUNA, CLOUD_URL)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(ep, "_sleep", lambda s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    # The whole cloud side is configured and would answer: a marked review
    # must never dial it anyway.
    monkeypatch.setattr(lc, "_cloud_chain_tiers", lambda: [_cloud_tier()])
    monkeypatch.setattr(lc, "_free_provider_fallback_configs", lambda: [_cloud_tier()])
    monkeypatch.setattr(lc, "_subscription_fallback_config", lambda *_: _cloud_tier())


def _marked_evidence(**extra) -> object:
    context = {
        "repo": "o/r", "pr_number": 1, "head_sha": "a" * 40,
        "body": f"Refs {_TICKET}", "repo_private": False,
    }
    context.update(extra)
    return assemble_evidence([_hunk()], pr_context=context)


# --- the no-cloud proofs: the review walk -----------------------------------


def test_marked_pr_review_calls_only_the_gateway(monkeypatch) -> None:
    """A marked PR's review never dials the cloud chain, even configured
    and healthy under a cloud-priority deployment."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", CODER)
    calls: list[tuple[str, str]] = []

    def post(url, **kwargs):
        calls.append((str(url), kwargs["json"]["model"]))
        return _findings_answer()

    with patch.object(httpx, "post", side_effect=post):
        out = review_diff(_marked_evidence(engine_private=True), installation_id=1)

    assert out.kind == "reviewed"
    assert calls == [(GATEWAY_URL, CODER)]


def test_marked_pr_review_with_arms_down_calls_no_cloud_backend(monkeypatch) -> None:
    """The Spark arms down leaves a marked review degraded, not reviewed by
    a cloud model: every cloud rung after the arms is skipped."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", CODER)
    calls: list[str] = []

    def post(url, **kwargs):
        calls.append(str(url))
        raise httpx.ConnectError("spark arm down")

    with patch.object(httpx, "post", side_effect=post):
        out = review_diff(_marked_evidence(engine_private=True), installation_id=1)

    assert out.kind == "all_failed"
    assert calls and all(url == GATEWAY_URL for url in calls)


def test_unmarked_pr_keeps_the_configured_cloud_priority(monkeypatch) -> None:
    """Without the marker the review keeps today's arm order: the
    configured cloud chain answers first."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    calls: list[tuple[str, str]] = []

    def post(url, **kwargs):
        calls.append((str(url), kwargs["json"]["model"]))
        return _findings_answer()

    with patch.object(httpx, "post", side_effect=post):
        out = review_diff(_marked_evidence(engine_private=False), installation_id=1)

    assert out.kind == "reviewed"
    assert calls == [(CLOUD_URL, LAGUNA)]


def test_family_rule_falls_back_to_nemotron_not_a_cloud_family(monkeypatch) -> None:
    """The author's family is qwen, so the first walk gates the Spark coder
    out and nothing answers. The fallback walk is the Nemotron family: the
    coder answers, and no cloud family is ever asked."""
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", CODER)
    calls: list[tuple[str, str]] = []

    def post(url, **kwargs):
        calls.append((str(url), kwargs["json"]["model"]))
        return _findings_answer()

    with patch.object(httpx, "post", side_effect=post):
        out = review_diff(
            _marked_evidence(engine_private=True, author_family="qwen"),
            installation_id=1,
        )

    assert out.kind == "reviewed"
    assert calls == [(GATEWAY_URL, CODER)]


# --- the no-cloud proofs: the judges and the deep append --------------------


def _judge_verdict_answer() -> httpx.Response:
    body = json.dumps({"verdicts": [
        {"index": 0, "is_real_bug": True, "confidence": 0.9},
    ]})
    return httpx.Response(200, json=_openai_json_response(body))


def test_judge_without_a_config_takes_the_cave_never_the_saas_pick(monkeypatch) -> None:
    """A marked PR's judge with no explicit config rides the owned arm; the
    per-install SaaS pick is never asked."""
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    calls: list[str] = []

    def post(url, **kwargs):
        calls.append(str(url))
        return _judge_verdict_answer()

    def _forbidden(installation_id):
        raise AssertionError("select_backend must not be asked on a marked PR")

    with (
        patch.object(httpx, "post", side_effect=post),
        patch.object(lc, "select_backend", _forbidden),
    ):
        verdicts = judge_findings(
            [{"rule_name": "r", "file": "src/x.py", "line": 1, "message": "m"}],
            _marked_evidence(engine_private=True),
            installation_id=1,
        )

    assert verdicts and calls == [GATEWAY_URL]


def test_judge_with_no_gateway_makes_no_call_at_all(monkeypatch) -> None:
    """A marked PR's judge with the gateway unconfigured stays silent: the
    empty shape any judge outage takes, never a cloud call."""
    evidence = _marked_evidence(engine_private=True)

    def _forbidden(url, **kwargs):
        raise AssertionError("a marked PR's judge must call nothing here")

    with (
        patch.object(httpx, "post", side_effect=_forbidden),
        patch.object(lc, "select_backend", _forbidden),
    ):
        verdicts = judge_findings(
            [{"rule_name": "r", "file": "src/x.py", "line": 1, "message": "m"}],
            evidence,
            installation_id=1,
        )

    assert verdicts == ()


def test_evidence_packet_walks_no_cloud_judge_for_a_marked_pr(monkeypatch) -> None:
    """The packet's cloud judge list is empty for a marked PR even when the
    cloud judges are configured; the Cave answers, and when the Cave fails
    the packet returns nothing rather than falling to a cloud judge."""
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    import personas.code_reviewer.judge as judge_mod

    monkeypatch.setattr(judge_mod, "cloud_judge_configs", lambda: [_cloud_tier()])
    findings = [{"rule_name": "r", "file": "src/x.py", "line": 1, "message": "m"}]
    calls: list[str] = []

    def post(url, **kwargs):
        calls.append(str(url))
        return _judge_verdict_answer()

    with patch.object(httpx, "post", side_effect=post):
        verdicts = _judge_evidence_packet(
            findings, _marked_evidence(engine_private=True), 1,
        )
    assert verdicts and calls == [GATEWAY_URL]

    calls.clear()

    def down(url, **kwargs):
        calls.append(str(url))
        raise httpx.ConnectError("gateway down")

    with patch.object(httpx, "post", side_effect=down):
        verdicts = _judge_evidence_packet(
            findings, _marked_evidence(engine_private=True), 1,
        )
    assert verdicts == ()
    assert calls and all(url == GATEWAY_URL for url in calls)


def test_criteria_judge_stays_off_the_cloud_for_a_marked_pr(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    import personas.code_reviewer.criteria_judge as cj

    monkeypatch.setattr(cj, "cloud_judge_configs", lambda: [_cloud_tier()])
    criteria = (LinkedCriterion(7557, 1, "no cloud model reviews a marked PR"),)
    hunk = DiffHunk(
        file_path="src/x.py", new_start=1, new_lines=frozenset({2}),
        body="@@ -1 +1 @@\n-old\n+new",
    )
    calls: list[str] = []

    def post(url, **kwargs):
        calls.append(str(url))
        body = json.dumps({"criteria": [{"id": 1, "met": False, "path": "", "line": ""}]})
        return httpx.Response(200, json=_openai_json_response(body))

    with patch.object(httpx, "post", side_effect=post):
        verdicts = criteria_judge.judge_criteria(
            criteria, (hunk,), pr_context={"engine_private": True},
        )

    assert calls and all(url == GATEWAY_URL for url in calls)
    assert verdicts[(7557, 1)] is False


def test_deep_append_stays_off_the_cloud_chain_for_a_marked_pr(monkeypatch) -> None:
    """A marked PR's deep append runs the reasoner arm alone even under a
    cloud-priority deployment with a healthy cloud chain."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GRUG_CAVE_REASONER_MODEL", REASONER)
    calls: list[tuple[str, str]] = []

    def post(url, **kwargs):
        calls.append((str(url), kwargs["json"]["model"]))
        return _findings_answer()

    with patch.object(httpx, "post", side_effect=post):
        out = lc.review_reasoner_diff(
            _marked_evidence(engine_private=True), installation_id=1,
        )

    assert out.kind == "reviewed"
    assert out.backends_used == (Backend.CAVE_REASONER,)
    assert calls == [(GATEWAY_URL, REASONER)]


# --- the marker read --------------------------------------------------------


def _facts(
    number: int, labels=(), parent: int | None = None, parent_repo: str = "quadseven/infra",
) -> IssueFacts:
    return IssueFacts(
        number=number, title="t", body="b", labels=tuple(labels),
        sub_issue_count=0, parent_number=parent, is_pull_request=False,
        parent_repo=parent_repo if parent else "",
    )


def test_label_on_the_ticket_marks_the_pr() -> None:
    seen: list[tuple[str, str, int]] = []

    def fetch(owner, repo, number):
        seen.append((owner, repo, number))
        return _facts(number, labels=("engine:private",))

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )
    assert seen == [("quadseven", "infra", 7557)]


def test_label_on_the_parent_epic_alone_marks_the_pr() -> None:
    def fetch(owner, repo, number):
        if number == 7557:
            return _facts(7557, labels=("security",), parent=7000)
        return _facts(number, labels=("engine:private",))

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )


def test_unmarked_chain_does_not_mark_the_pr() -> None:
    def fetch(owner, repo, number):
        return _facts(number, labels=("security",), parent=7000)

    assert not ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )


def test_no_linked_ticket_does_not_mark_the_pr() -> None:
    def fetch(owner, repo, number):
        raise AssertionError("no ticket, no read")

    assert not ep.pr_is_engine_private(
        "just a body", fetch_facts=fetch, owner="quadseven", repo="grug",
    )


# --- the marker on the PR itself --------------------------------------------


def test_the_pr_own_label_marks_it_without_any_read() -> None:
    """The label on the PR itself is the marker too, and it answers before
    any GitHub read: even a body with ticket refs stays unread when the own
    label already marked the PR."""
    def fetch(owner, repo, number):
        raise AssertionError("the PR's own label needs no ticket read")

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
        pr_labels=("engine:private",),
    )


def test_the_pr_own_label_marks_a_pr_that_links_no_ticket() -> None:
    def fetch(owner, repo, number):
        raise AssertionError("no ticket, no read")

    assert ep.pr_is_engine_private(
        "just a body", fetch_facts=fetch, owner="quadseven", repo="grug",
        pr_labels=("engine:private", "security"),
    )


def test_other_pr_labels_do_not_mark_the_pr() -> None:
    def fetch(owner, repo, number):
        raise AssertionError("no ticket, no read")

    assert not ep.pr_is_engine_private(
        "just a body", fetch_facts=fetch, owner="quadseven", repo="grug",
        pr_labels=("security", "class:docs"),
    )


def test_the_note_passes_the_pr_labels_through() -> None:
    context: dict = {"repo": "quadseven/grug", "pr_number": 1, "body": "no refs here"}
    cr_dispatch._note_engine_private(
        context, installation_id=1, owner="quadseven", repo_name="grug",
        pr_labels=("engine:private",),
    )
    assert context["engine_private"] is True


def test_the_note_keeps_an_earlier_mark_when_labels_cannot_be_reread() -> None:
    """The lane-work pass re-notes the marker after a PR read; labels it
    could not fetch must not demote the mark the payload's labels already
    made on this context."""
    context: dict = {
        "repo": "quadseven/grug", "pr_number": 1, "body": "no refs here",
        "engine_private": True,
    }
    cr_dispatch._note_engine_private(
        context, installation_id=1, owner="quadseven", repo_name="grug",
        pr_labels=None,
    )
    assert context["engine_private"] is True


def test_an_unmarked_pr_stays_unmarked_through_the_note() -> None:
    context: dict = {"repo": "quadseven/grug", "pr_number": 1, "body": "no refs here"}
    cr_dispatch._note_engine_private(
        context, installation_id=1, owner="quadseven", repo_name="grug",
        pr_labels=("security",),
    )
    assert context["engine_private"] is False


def test_a_label_marked_pr_walks_only_the_gateway(monkeypatch) -> None:
    """End to end from the marker source this slice adds: the PR's own
    label marks the context, and the review walk dials the gateway and
    nothing else, under a cloud-priority deployment."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", CODER)
    context = {
        "repo": "o/r", "pr_number": 1, "head_sha": "a" * 40,
        "body": "no ticket refs",
    }
    cr_dispatch._note_engine_private(
        context, installation_id=1, owner="o", repo_name="r",
        pr_labels=("engine:private",),
    )
    calls: list[tuple[str, str]] = []

    def post(url, **kwargs):
        calls.append((str(url), kwargs["json"]["model"]))
        return _findings_answer()

    with patch.object(httpx, "post", side_effect=post):
        out = review_diff(
            assemble_evidence([_hunk()], pr_context=context), installation_id=1,
        )

    assert out.kind == "reviewed"
    assert calls == [(GATEWAY_URL, CODER)]


def test_same_repo_ref_is_read_from_this_repo() -> None:
    seen: list[tuple[str, str, int]] = []

    def fetch(owner, repo, number):
        seen.append((owner, repo, number))
        return _facts(number)

    assert not ep.pr_is_engine_private(
        "Closes #9", fetch_facts=fetch, owner="quadseven", repo="grug",
    )
    assert seen == [("quadseven", "grug", 9)]


def test_a_ref_in_code_spans_is_not_a_linked_ticket() -> None:
    def fetch(owner, repo, number):
        raise AssertionError("a quoted ref is not a link")

    assert not ep.pr_is_engine_private(
        f"see `{_TICKET}` for the epic", fetch_facts=fetch,
        owner="quadseven", repo="grug",
    )


def test_overflow_fails_closed() -> None:
    """A cap on reads cannot cap the label's reach: more linked tickets
    than the read bound is unread work, and unread work is not proven
    unmarked — the PR is marked without any read."""
    body = " ".join(f"Refs quadseven/infra#{n}" for n in (1, 2, 3, 4, 5))  # leak-guard-allow: the cross-repo ref shape

    def fetch(owner, repo, number):
        raise AssertionError("over the read bound the chain is unread")

    assert ep.pr_is_engine_private(
        body, fetch_facts=fetch, owner="quadseven", repo="grug",
    )


def test_at_the_read_bound_every_ticket_is_still_read() -> None:
    body = " ".join(f"Refs quadseven/infra#{n}" for n in (1, 2, 3))  # leak-guard-allow: the cross-repo ref shape
    seen: list[int] = []

    def fetch(owner, repo, number):
        seen.append(number)
        return _facts(number)

    assert not ep.pr_is_engine_private(
        body, fetch_facts=fetch, owner="quadseven", repo="grug",
    )
    assert sorted(seen) == [1, 2, 3]


def test_unreadable_ticket_fails_closed_after_three_tries() -> None:
    attempts: list[int] = []

    def fetch(owner, repo, number):
        attempts.append(number)
        raise httpx.ConnectError("github down")

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )
    assert len(attempts) == len(ep._READ_BACKOFFS_S)


def test_transient_failure_then_success_does_not_mark_the_pr() -> None:
    attempts: list[int] = []

    def fetch(owner, repo, number):
        attempts.append(number)
        if len(attempts) == 1:
            raise httpx.ConnectError("blip")
        return _facts(number)

    assert not ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )
    assert len(attempts) == 2


def test_unreadable_parent_fails_closed() -> None:
    def fetch(owner, repo, number):
        if number == 7000:
            raise httpx.ConnectError("github down")
        return _facts(number, parent=7000)

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )


def _child_with_parent_elsewhere(monkeypatch, *, epic_labels=(), same_number_here=None):
    """GitHub with issue 5 of example/child, whose native parent is
    issue 70 of example/tracker. `same_number_here` is issue 70 of the child, if
    anything. Returns the paths that were read."""
    api = "https://api.github.com/repos"
    answers = {
        "example/child/issues/5": {"number": 5, "title": "t", "labels": []},
        "example/child/issues/5/parent": {
            "number": 70, "repository_url": f"{api}/example/tracker",
        },
        "example/tracker/issues/70": {
            "number": 70, "title": "Epic: t",
            "labels": [{"name": name} for name in epic_labels],
        },
    }
    if same_number_here is not None:
        answers["example/child/issues/70"] = same_number_here
    read: list[str] = []

    def get(url, **_kwargs):
        path = str(url).removeprefix(f"{api}/")
        read.append(path)
        found = answers.get(path)
        return httpx.Response(
            200 if found else 404, json=found or {}, request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", get)
    return read


def _read_live(owner, repo, number):
    return issue_facts("token", owner, repo, number)


def test_an_unmarked_parent_in_another_repository_does_not_mark_the_pr(monkeypatch) -> None:
    read = _child_with_parent_elsewhere(monkeypatch)

    assert not ep.pr_is_engine_private(
        "Refs #5", fetch_facts=_read_live, owner="example", repo="child",
    )
    assert "example/tracker/issues/70" in read
    assert "example/child/issues/70" not in read


def test_the_label_counts_on_the_real_parent_not_on_its_number_here(monkeypatch) -> None:
    _child_with_parent_elsewhere(
        monkeypatch, epic_labels=("engine:private",),
        same_number_here={"number": 70, "title": "other work", "labels": []},
    )

    assert ep.pr_is_engine_private(
        "Refs #5", fetch_facts=_read_live, owner="example", repo="child",
    )


@pytest.mark.parametrize("repository_url", [
    None, "", "https://api.github.com/repos/example", "https://api.github.com/repos/a/b/c",
])
def test_a_parent_whose_repository_is_unknown_fails_closed(monkeypatch, repository_url) -> None:
    def get(url, **_kwargs):
        body = {"number": 70, "title": "t", "labels": [], "repository_url": repository_url}
        if str(url).endswith("/issues/70/parent"):
            return httpx.Response(404, request=httpx.Request("GET", url))
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    # Chief still learns that there is a parent; only the mark stays unproven.
    assert _read_live("example", "child", 5).parent_number == 70
    assert ep.pr_is_engine_private(
        "Refs #5", fetch_facts=_read_live, owner="example", repo="child",
    )


def test_ticket_404_counts_as_unreadable() -> None:
    import httpx as _httpx

    def fetch(owner, repo, number):
        raise _httpx.HTTPStatusError(
            "404", request=_httpx.Request("GET", "https://api.github.com/invalid"),
            response=_httpx.Response(404),
        )

    assert ep.pr_is_engine_private(
        f"Refs {_TICKET}", fetch_facts=fetch, owner="quadseven", repo="grug",
    )
