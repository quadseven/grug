"""grug#2145: Chief checks quotes and Elder checks delivery claims.

A test-only slice that quotes an unticked box as not delivered by this PR
(Proof: for a post-deploy or live check, Deferred: when another slice owns
it) passes Chief. Elder does not raise intent-mismatch for that box. A box
the PR marks delivered and does not deliver is still flagged.
"""

from __future__ import annotations

import pytest
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.intent_filter import scope_intent_mismatch_to_claimed_boxes
from personas.code_reviewer.lane_work import criteria_in_scope, lane_work_findings
from personas.code_reviewer.persona import Finding
from personas.tpm.dor_checks import check_ticket_evidence

LIVE = "Live: after deploy the phone shows the new quest on the map"
CODE = "The parser keeps a box split across a quoted line"
_LANE = "Loom ticket widgets-4105, lane test."

_DIFF = """\
diff --git a/tests/test_phone.py b/tests/test_phone.py
new file mode 100644
--- /dev/null
+++ b/tests/test_phone.py
@@ -0,0 +1,2 @@
+def test_phone_shows_the_quest():
+    assert quest_visible()
"""


def _ticket(*boxes: str) -> str:
    lines = "\n".join(f"- [ ] {box}" for box in boxes)
    return f"## Acceptance criteria\n\n{lines}\n"


def _body(quotes: str, *, links: str = "Refs #4105") -> str:
    return (
        "## Why\n\nTest-only slice of the phone check.\n\n"
        "## Ticket evidence\n\n"
        f"{quotes}\n\n"
        f"## Dependencies\n\n{links}\n\n{_LANE}\n"
    )


def _fetch(ticket: str):
    def fetch(num: int) -> str:
        if num != 4105:
            raise RuntimeError("404")
        return ticket

    return fetch


def _findings(body: str, boxes: tuple[tuple[int, int, str, str], ...]) -> list[Finding]:
    findings = lane_work_findings(
        diff_text=_DIFF,
        hunks=parse_diff(_DIFF),
        file_contents={
            "tests/test_phone.py": "def test_phone_shows_the_quest():\n    assert quest_visible()\n",
        },
        base_line_counts={},
        boxes=boxes,
        pr_title="Test the phone quest pin",
        pr_body=body,
    )
    return [f for f in findings if f.rule_name == "intent-mismatch"]


def _mismatches(body: str, *boxes: str) -> list[Finding]:
    return _findings(
        body,
        tuple((4105, number, "open", text) for number, text in enumerate(boxes, 1)),
    )


def test_a_quoted_post_deploy_box_passes_chief_and_elder():
    """The #2145 test-only case: test-only diff, unticked live box, quoted with Proof."""
    body = _body(
        f"#4105\n- [ ] {LIVE}\n  Proof: open the phone after deploy and confirm the quest pin\n"
    )
    chief = check_ticket_evidence(body, fetch_issue=_fetch(_ticket(LIVE)))
    assert chief.passed and not chief.skipped, chief.detail
    mismatches = _mismatches(body, LIVE)
    assert not any(LIVE in f.message for f in mismatches), [f.message for f in mismatches]


def test_a_box_left_to_another_slice_uses_the_same_section():
    """Deferred: is the shared marker for a criterion this PR does not deliver."""
    body = _body(
        f"#4105\n- [ ] {CODE}\n  Deferred: the parser slice delivers this box\n"
    )
    chief = check_ticket_evidence(body, fetch_issue=_fetch(_ticket(CODE)))
    assert chief.passed and not chief.skipped, chief.detail
    mismatches = _mismatches(body, CODE)
    assert not any(CODE in f.message for f in mismatches), [f.message for f in mismatches]


def test_a_box_claimed_delivered_and_missing_is_still_flagged():
    # #2145 criterion 3: a checked claim cannot replace the absent parser change.
    body = _body(
        f"#4105\n- [x] {CODE}\n  Evidence: test_phone_shows_the_quest passed\n"
    )
    mismatches = _mismatches(body, CODE)
    assert any(CODE in f.message and f.severity == "high" for f in mismatches), [
        f.message for f in mismatches
    ]


def test_a_model_intent_mismatch_on_a_deferred_box_is_dropped():
    body = _body(
        f"#4105\n- [ ] {LIVE}\n  Proof: open the phone after deploy and confirm the quest pin\n"
    )
    finding = Finding(
        file="tests/test_phone.py",
        line=1,
        severity="high",
        rule_name="intent-mismatch",
        message=f'The diff never shows "{LIVE}".',
        suggestion=None,
    )
    kept, dropped, _lowered = scope_intent_mismatch_to_claimed_boxes(
        (finding,),
        boxes=((4105, 1, "open", LIVE),),
        closed_issues=(),
        pr_body=body,
    )
    assert dropped == 1 and kept == ()

    claimed = _body(
        f"#4105\n- [x] {LIVE}\n  Evidence: the phone showed the quest pin\n"
    )
    kept_claimed, dropped_claimed, _ = scope_intent_mismatch_to_claimed_boxes(
        (finding,),
        boxes=((4105, 1, "open", LIVE),),
        closed_issues=(),
        pr_body=claimed,
    )
    assert dropped_claimed == 0 and len(kept_claimed) == 1
    assert kept_claimed[0].severity == "high" and LIVE in kept_claimed[0].message


def test_a_proof_line_on_a_code_box_stays_in_the_check():
    """#2145 criterion 3: a Proof quote alone cannot excuse a claimed code change."""
    code = "the parser rejects an empty name"
    body = _body(f"#4105\n- [ ] {code}\n  Proof: echo ok\n")
    chief = check_ticket_evidence(body, fetch_issue=_fetch(_ticket(code)))
    assert chief.passed and not chief.skipped, chief.detail
    mismatches = _mismatches(body, code)
    assert any(code in f.message and f.severity == "high" for f in mismatches), [
        f.message for f in mismatches
    ]


def test_a_proof_on_one_ticket_does_not_defer_the_same_words_on_another():
    """A Proof: quote defers that ticket's box only.

    Two tickets can share the words "phone check after deploy". A Proof: line
    on the first must not drop Elder's finding for the second.
    """
    shared = "phone check after deploy"
    body = _body(
        f"#4105\n- [ ] {shared}\n  Proof: open the phone after deploy\n"
        f"#4106\n- [ ] {shared}\n",
        links="Refs #4105\nRefs #4106",
    )
    mismatches = _findings(
        body,
        ((4105, 1, "open", shared), (4106, 1, "open", shared)),
    )
    named = [f.message for f in mismatches]
    assert any("#4106" in message and shared in message for message in named), named
    assert not any("#4105" in message for message in named), named

def test_closing_a_ticket_still_claims_a_deferred_code_box():
    # A closing link claims the entire ticket (#2302), even on a lane PR.
    body = _body(f"#4105\n- [ ] {CODE}\n  Deferred: follow-up slice\n", links="Closes #4105")
    assert not check_ticket_evidence(body, fetch_issue=_fetch(_ticket(CODE))).passed
    assert any(CODE in f.message for f in _mismatches(body, CODE))


def test_a_test_about_deployed_code_can_be_delivered_before_deploy():
    # #2145 defers observations. The regression test itself is deliverable now.
    text = "A test checks the parser after deploy"
    body = _body(f"#4105\n- [ ] {text}\n  Proof: read the test\n")
    # #2302 lets Chief accept the quote. Elder still scopes the test as current work.
    assert check_ticket_evidence(body, fetch_issue=_fetch(_ticket(text))).passed
    scoped = criteria_in_scope(((4105, 1, "open", text),), body)
    assert [criterion.text for criterion in scoped] == [text]


def test_a_deferred_quote_does_not_turn_an_unrelated_finding_into_a_block():
    # The sole quoted box is deferred under #2145. The unmatched finding
    # follows the normal no-claim rule for a partial delivery (#1218).
    body = _body(f"#4105\n- [ ] {LIVE}\n  Proof: check the map after deploy\n")
    finding = Finding(
        file="tests/test_phone.py", line=1, severity="high", rule_name="intent-mismatch",
        message="The implementation lacks the required runtime change.", suggestion=None,
    )
    kept, dropped, lowered = scope_intent_mismatch_to_claimed_boxes(
        (finding,), boxes=((4105, 1, "open", LIVE),), closed_issues=(), pr_body=body,
    )
    assert dropped == 0 and lowered == 1
    assert kept[0].severity == "medium"


def test_a_delivery_claim_outside_the_quote_overrides_a_deferral():
    # #2145 criterion 3: the summary claims the parser work, even when
    # the evidence section assigns it to someone else. Both readers must flag it.
    body = _body(f"#4105\n- [ ] {CODE}\n  Deferred: parser follow-up\n")
    claimed = f"## Summary\n\n{CODE}.\n\n" + body
    assert any(CODE in f.message and f.severity == "high" for f in _mismatches(claimed, CODE))

    finding = Finding(
        file="tests/test_phone.py", line=1, severity="high", rule_name="intent-mismatch",
        message=f'The diff never shows "{CODE}".', suggestion=None,
    )
    kept, dropped, lowered = scope_intent_mismatch_to_claimed_boxes(
        (finding,), boxes=((4105, 1, "open", CODE),), closed_issues=(), pr_body=claimed,
    )
    assert dropped == lowered == 0
    assert len(kept) == 1 and kept[0].severity == "high"


# The same three answers when the later box stands in plain words, with no
# checkbox: Elder reads it as Chief does.
@pytest.mark.parametrize(("line", "box"), [
    (f"- After the merge: {LIVE}: open the map, good is the pin", LIVE),
    (f"- Deferred: {CODE}: the parser slice delivers it", CODE),
], ids=["after-the-merge", "another-slice"])
def test_a_later_box_in_plain_words_passes_chief_and_elder(line, box):
    body = _body(f"#4105\n{line}\n")
    assert check_ticket_evidence(body, fetch_issue=_fetch(_ticket(box))).passed
    assert not any(box in f.message for f in _mismatches(body, box))
    finding = Finding(
        file="tests/test_phone.py", line=1, severity="high", rule_name="intent-mismatch",
        message=f'The diff never shows "{box}".', suggestion=None,
    )
    kept, dropped, _ = scope_intent_mismatch_to_claimed_boxes(
        (finding,), boxes=((4105, 1, "open", box),), closed_issues=(), pr_body=body,
    )
    assert dropped == 1 and kept == ()


def test_code_named_as_after_the_merge_stays_in_the_check():
    """A plain line cannot excuse code this diff can deliver, as a Proof quote could not."""
    code = "the parser rejects an empty name"
    body = _body(f"#4105\n- After the merge: {code}: read it\n")
    assert any(code in f.message and f.severity == "high" for f in _mismatches(body, code))


def test_a_claim_beside_the_plain_line_stays_in_the_check():
    body = _body(f"#4105\n- Deferred: {CODE}: the parser slice delivers it\n")
    claimed = f"## Summary\n\n{CODE}.\n\n" + body
    assert any(CODE in f.message and f.severity == "high" for f in _mismatches(claimed, CODE))


def test_a_plain_line_defers_the_box_of_its_own_ticket_only():
    shared = "phone check after deploy"
    body = _body(
        f"#4105\n- After the merge: {shared}: open the phone, good is the pin\n#4106\n",
        links="Refs #4105\nRefs #4106",
    )
    named = [f.message for f in _findings(body, ((4105, 1, "open", shared), (4106, 1, "open", shared)))]
    assert not any("#4105" in message for message in named), named
    assert {(c.issue, c.number) for c in criteria_in_scope(
        ((4105, 1, "open", shared), (4106, 1, "open", shared)), body)} == {(4106, 1)}
