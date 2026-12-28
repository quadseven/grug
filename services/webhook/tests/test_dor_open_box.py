"""The `open-box` plan check: a box in a pull request is something proven, so
an unticked one anywhere in the text fails. The cases are the ones the fleet's
merge gate holds, so both read the same text the same way."""

from __future__ import annotations

from pathlib import Path

import pytest
from personas.tpm.dor_checks import check_open_box, run_all
from personas.tpm.persona import _ADVISORY_CHECKS, _blocking_failures, advisory_checks_for


@pytest.mark.parametrize("line", [
    "- [ ] open", "* [ ] open", "+ [ ] open", "1. [ ] open", "2) [ ] open", "  - [ ] open",
    "\t- [ ] open", "> - [ ] open", "- [ ] ~~open~~", "- [\t] open", "- 1. [ ] open", "- [ ] open\r",
])
def test_a_box_in_any_form_fails(line):
    r = check_open_box(f"- [x] done\n{line}\n- [x] done")
    assert not r.passed and r.detail.startswith("1 unticked box(es)") and "open" in r.detail


@pytest.mark.parametrize("heading", [
    "## Out of scope", "## Ticket evidence", "## Test plan", "**Notes**", "## Operator steps before merge"])
def test_no_heading_takes_a_box_out_of_the_count(heading):
    assert not check_open_box(f"{heading}\n\n- [ ] later\n").passed


@pytest.mark.parametrize("body", [
    None, "", "Prose only.", "- [x] a\n- [X] b", "Write `- [ ] text` for a box.",
    "- [ ](https://example.com) a link", "- After the merge: The page answers: read it",
    "```\n- [ ] an example\n```", "~~~md\n- [ ] an example\n```\n- [ ] still it\n~~~",
    "````\n```\n- [ ] an example\n```\n````",
])
def test_a_text_without_an_open_box_passes(body):
    r = check_open_box(body)
    assert r.passed and not r.skipped


@pytest.mark.parametrize("body", [
    "```\nexample\n```\n- [ ] open", "``` a `b` ```\n- [ ] open",
    "```\nno end\n- [ ] open", "> ```\n> quote\n\n- [ ] open",
])
def test_a_box_after_an_example_or_in_a_fence_without_an_end_fails(body):
    assert not check_open_box(body).passed


def test_a_long_list_is_cut_and_the_count_stays_whole():
    r = check_open_box("\n".join(f"- [ ] box {n} {'x' * 300}" for n in range(30)))
    assert r.detail.startswith("30 unticked box(es)") and "and 25 more" in r.detail
    assert len(r.detail) < 1200


def _blocks(config, owner):
    return "open-box" in {r.name for r in _blocking_failures(run_all("- [ ] open"), advisory_checks_for(config, owner))}


def test_the_row_warns_unless_the_repository_or_the_deployment_makes_it_block(monkeypatch):
    monkeypatch.delenv("GRUG_OPEN_BOX_BLOCKING_OWNERS", raising=False)
    assert not _blocks({}, "o")
    assert not _blocks({"tpm_open_box_blocking": False, "tpm_in_scope_blocking": True}, "o")
    assert _blocks({"tpm_open_box_blocking": True}, "o")
    monkeypatch.setenv("GRUG_OPEN_BOX_BLOCKING_OWNERS", "Own, second")
    assert _blocks({}, "own") and _blocks({}, "SECOND")
    assert not _blocks({}, "own-other") and not _blocks({}, "ow") and not _blocks({}, "")
    assert advisory_checks_for({}, "own") == _ADVISORY_CHECKS - {"open-box"}


def test_a_text_without_an_open_box_passes_where_the_row_blocks():
    rows = _blocking_failures(run_all("- [x] done"), advisory_checks_for({"tpm_open_box_blocking": True}, "o"))
    assert "open-box" not in {r.name for r in rows}


@pytest.mark.parametrize("config", [{}, None], ids=["read", "settings-unreadable"])
def test_the_deployment_switch_reaches_the_pull_request_check(monkeypatch, config):
    """It holds even when the repository's own settings cannot be read."""
    import adapters.install_store as store
    from personas.registry import PullRequestContext
    from personas.tpm import persona
    from personas.tpm.webhook_dispatch import dispatch_pull_request

    def _down(*_a):
        raise ConnectionError("store down")

    seen = []
    monkeypatch.setenv("GRUG_OPEN_BOX_BLOCKING_OWNERS", "o")
    monkeypatch.setattr(store, "get_repo_config", _down)
    monkeypatch.setattr(persona, "evaluate_pull_request", lambda *_a, **kw: seen.append(kw["advisory_checks"]))
    monkeypatch.setattr(persona, "publish_tpm_evaluation", lambda *_a, **_kw: {"persona": "tpm", "result": "publish_failed"})
    dispatch_pull_request(PullRequestContext(
        installation_id=9, owner="o", repo_name="r", head_sha="abc", pr_number=4, pr_body="- [ ] open",
        payload={"repository": {"id": 7}}, delivery_id="", blocking=False, repo_config=config,
    ))
    assert len(seen) == 1 and "open-box" not in seen[0]


@pytest.mark.parametrize("manifest", ["consumer-deployment", "webhook-deployment", "poller-cronjob"])
def test_every_process_that_publishes_the_check_has_the_same_switch(manifest):
    """The webhook, the queue consumer and the self-heal pass each publish it."""
    text = (Path(__file__).resolve().parents[3] / "k8s" / f"{manifest}.yaml").read_text()
    assert text.count("- {name: GRUG_OPEN_BOX_BLOCKING_OWNERS, value: quadseven}") == 1


def test_every_run_holds_the_row_once():
    assert [r.name for r in run_all("")].count("open-box") == 1
