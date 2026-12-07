"""Chief holds unticked operator step boxes and explicit do-not-merge boxes."""

from __future__ import annotations

import pytest
from personas.tpm.dor_checks import check_operator_hold, run_all

LOOM_BODY = """## Why
Narrow the apiserver allowlist to the operator and node addresses.

## Operator steps before merge
Add the public egress /32 of the home WAN and every off-VCN node to api_allowed_cidrs; only one address is listed now.

---
Loom ticket quadseven.infra-6548-r5, lane claude, model claude-sonnet-5-5.
"""


def test_declared_operator_steps_hold_the_merge():
    body = LOOM_BODY.replace("Add the public egress", "- [ ] Add the public egress")
    r = check_operator_hold(body)
    assert r.name == "operator-hold"
    assert not r.passed
    assert "home WAN" in r.detail


def test_plain_prose_in_operator_section_is_not_a_step():
    assert check_operator_hold(LOOM_BODY).passed


def test_steps_all_ticked_release_the_hold():
    body = LOOM_BODY.replace(
        "Add the public egress", "- [x] Add the public egress"
    )
    assert check_operator_hold(body).passed


def test_one_unticked_step_still_holds():
    body = "## Operator steps before merge\n- [x] Add the home WAN\n- [ ] Add the IAD worker egress\n"
    r = check_operator_hold(body)
    assert not r.passed
    assert "IAD worker" in r.detail


def test_empty_unticked_checkbox_is_still_a_step():
    assert not check_operator_hold("## Operator steps before merge\n- [ ]\n").passed


@pytest.mark.parametrize("checked", [True, False])
def test_final_operator_section_ignores_refs_and_link(checked):
    mark = "x" if checked else " "
    body = (
        "## Operator steps before merge\n"
        "- [x] First step\n"
        f"- [{mark}] Second step\n\n"
        "Refs quadseven/grug#2008\n\n"
        "https://example.com/session\n"
    )
    result = check_operator_hold(body)
    assert result.passed is checked
    if not checked:
        assert "Second step" in result.detail
        assert "Refs" not in result.detail


def test_empty_operator_steps_section_does_not_hold():
    assert check_operator_hold("## Operator steps before merge\n\n## Size\nS\n").passed


def test_unticked_do_not_merge_box_holds():
    r = check_operator_hold("## Acceptance\n- [ ] Do not merge until the realm restart window\n")
    assert not r.passed


def test_ticked_do_not_merge_box_does_not_hold():
    assert check_operator_hold("## Acceptance\n- [x] Do not merge until the realm restart window\n").passed


def test_hold_wording_quoted_in_code_is_an_example():
    body = "## Why\nChief now fails on `- [ ] do not merge` boxes and on a `## Operator steps before merge` section.\n"
    assert check_operator_hold(body).passed


@pytest.mark.parametrize("example", [
    "`do not merge`",
    "``do not merge``",
    "`do not merge\nuntil checks pass`",
    "<!-- do not merge -->",
])
def test_quoted_hold_wording_does_not_turn_a_box_into_a_hold(example):
    body = f"## Acceptance criteria\n- [ ] Document {example}\n"
    assert check_operator_hold(body).passed


def test_hold_inside_html_comment_is_template_guidance():
    body = "<!--\n## Operator steps before merge\nList anything a person must do first.\n-->\n## Why\nok\n"
    assert check_operator_hold(body).passed


def test_body_without_holds_passes():
    assert check_operator_hold("## Why\nA plain change with nothing for a person to do.\n").passed


def test_run_all_includes_the_hold_and_it_blocks():
    body = "## Operator steps before merge\n- [ ] Complete the operator step\n"
    names = {r.name: r for r in run_all(body)}
    assert not names["operator-hold"].passed


def test_none_means_no_operator_steps():
    # Loom writes "none" in the section when a PR needs nothing from a person.
    for word in ("none", "None.", "- none", "N/A", "n/a", "none stated"):
        body = f"## Operator steps before merge\n{word}\n\n---\nLoom ticket x\n"
        assert check_operator_hold(body).passed, word


def test_none_beside_a_real_step_still_holds():
    body = "## Operator steps before merge\nnone\n- [ ] Add the home WAN\n"
    assert not check_operator_hold(body).passed
