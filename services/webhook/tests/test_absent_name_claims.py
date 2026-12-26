"""A finding that says a name is still in its file blocks only when it is.

Regression from a review of a private pull request on 2026-12-26 (#2348): a
high finding said two names "stay in `resourceNames`". The head file held
neither: they stood in the removed line of the diff. The message keeps the
posted wording; the names are made up.
"""

from __future__ import annotations

import pytest
from personas.code_reviewer import carry_forward, dispatch
from personas.code_reviewer.absent_names import downgrade_absent_names
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

PATH = "deploy/sync/rbac.yaml"
LINE = "    resourceNames: [app-one-key, app-two-key, app-three-key]"
HEAD = f"""kind: Role
rules:
  - apiGroups: [""]
    resources: [secrets]
{LINE}
    verbs: [get, patch]
"""
CLAIM = (
    "Grug see two secrets left named in the RBAC gate that no manifest now declares. "
    "`old-free-tailnet-key` and `old-plan-tailnet-key` stay in `resourceNames` for [get, patch] on "
    "secrets, yet their Secret documents are struck from `secrets.yaml` and their sync entries "
    "pulled from `secrets.json`. Strike both names from the `resourceNames` list."
)


def _finding(message: str = CLAIM, **fields) -> Finding:
    values = {
        "file": PATH, "line": 5, "severity": "high", "rule_name": "caller-not-updated",
        "message": message, "suggestion": None, "category": "security",
    }
    return Finding(**{**values, **fields})


def _judge(finding: Finding, head: str = HEAD) -> Finding:
    (out,), _ = downgrade_absent_names((finding,), {PATH: head})
    return out


def test_the_live_finding_becomes_a_note() -> None:
    out = _judge(_finding())
    assert out.severity == "low"
    assert out.message.startswith(CLAIM)
    assert "`old-free-tailnet-key`, `old-plan-tailnet-key`" in out.message[len(CLAIM):]


@pytest.mark.parametrize("message", [
    "`old-free-key` remains in `resourceNames`.",
    "`old-free-key` is still listed in `rbac.yaml`.",
    "`old-free-key` is still in this file.",
    "`old-free-key`, `old-plan-key`, and `old-pro-key` still appear in `deploy/sync/rbac.yaml`.",
])
def test_other_wordings_of_the_same_claim_become_a_note(message) -> None:
    assert _judge(_finding(message)).severity == "low"


@pytest.mark.parametrize("held", [
    LINE.replace("app-two-key", "old-plan-tailnet-key"),
    f"{LINE}\n    verbs: [get]\n  - resourceNames: [old-plan-tailnet-key]",
    f"# keep old-plan-tailnet-key until the next release\n{LINE}",
    LINE.replace("app-two-key", "old-plan-tailnet-key-v2"),
    LINE.replace("app-two-key", "OLD_PLAN_TAILNET_KEY"),
    LINE.replace("app-two-key", '"old-{{ plan }}-tailnet-key"'),
], ids=["anchored-line", "another-line", "comment", "longer-name", "other-spelling", "built-from-parts"])
def test_a_name_that_is_there_still_blocks(held) -> None:
    """One of the two names is in the file, so the claim holds in part."""
    finding = _finding()
    assert _judge(finding, HEAD.replace(LINE, held)) is finding


def test_a_name_with_a_short_last_part_that_is_there_still_blocks() -> None:
    finding = _finding("`old-host:443` stays in `resourceNames`.")
    assert _judge(finding, HEAD.replace("app-two-key", "old-host:443")) is finding


@pytest.mark.parametrize("message", [
    "`old-free-key` stays in `deploy/other.yaml`, which nobody updated.",
    "In `consumer.py`, `old-free-key` stays in `resourceNames`.",
    "`old-free-key` stays in `resourceNames`, in deploy/other.yaml.",
    "`old-free-key` stays in `resourceNames` of the other role.",
    "`old-free-key` stays in `SECRET_NAMES`.",
    "`old-free-key` is still read by the caller.",
    "`old-free-key` was removed, but its caller still needs it.",
    "If `old-free-key` stays in `resourceNames`, the grant is too wide.",
    "`read(key)` stays in `resourceNames`.",
    "`old-free-key` stays in `resourceNames`. `resources: [secrets]` grants every secret.",
], ids=[
    "other-file", "other-file-first", "other-file-last", "other-role", "unknown-list", "caller",
    "removed", "condition", "not-a-name", "second-defect",
])
def test_a_claim_the_file_cannot_disprove_still_blocks(message) -> None:
    finding = _finding(message)
    assert _judge(finding) is finding


def test_a_file_that_was_not_read_still_blocks() -> None:
    finding = _finding()
    other = {"deploy/other.yaml": HEAD}
    assert downgrade_absent_names((finding,), other) == ((finding,), ())


def test_a_note_is_left_alone() -> None:
    finding = _finding(severity="medium")
    assert _judge(finding) is finding


def test_dispatch_wiring_turns_the_block_into_a_pass() -> None:
    evaluation = CodeReviewEvaluation(findings=(_finding(),), conclusion="failure")
    out = dispatch._apply_bound_name_downgrade(
        evaluation, {PATH: HEAD}, installation_id=1, owner="o", repo_name="r",
        pull_number=1, arm="tier1",
    )
    assert out.conclusion != "failure"
    assert [f.severity for f in out.findings] == ["low"]


def test_a_critical_finding_softens_on_the_same_proof_only() -> None:
    """A model's word never softens it: a fix that is the current line proves
    nothing about the claim, and leaves the finding to the refute gate."""
    assert _judge(_finding(severity="critical")).severity == "low"
    finding = _finding("The grant is too wide.", severity="critical", suggestion=LINE)
    assert _judge(finding) is finding


def test_an_earlier_open_finding_stops_blocking_when_it_is_carried() -> None:
    """The names may stand in another head file, such as a list of retired
    names: the claim is about this one."""
    carried = carry_forward.CarriedFinding(PATH, 5, "caller-not-updated", "high", "", message=CLAIM)
    head = {PATH: HEAD, "tests/test_retired.py": "RETIRED = ['old-free-tailnet-key', 'old-plan-tailnet-key']"}
    (out,) = carry_forward.reverify_carried((carried,), head, {}, {})
    assert not out.blocking
    assert out.reverified == ("old-free-tailnet-key", "old-plan-tailnet-key")
    held = {PATH: HEAD.replace("app-two-key", "old-free-tailnet-key")}
    assert carry_forward.reverify_carried((carried,), held, {}, {}) == (carried,)
