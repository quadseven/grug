"""Tests for the weakened-verification lane check (#1367).

Recorded shapes (anonymized): a lane PR flipped a capability constant and
rewrote the tests that pinned the old truth (`assertTrue` to `assertFalse`,
`assertNotIn` to `assertIn`); another deleted an operator-pinned test that a
behavior never posts a comment; two rewrote a leak-scan workflow to drop its
deny-list layer, its role secret and the `id-token: write` grant. Elder
reviewed each as a test edit.
"""

from __future__ import annotations

import itertools
import time

import pytest
from personas.code_reviewer import dispatch
from personas.code_reviewer import weakened_verification as wv
from personas.code_reviewer.criteria_coverage import LinkedCriterion
from personas.code_reviewer.diff_parser import file_changes, parse_diff
from personas.code_reviewer.lane_work import lane_work_findings
from personas.code_reviewer.linked_issue import RULE_CATEGORIES
from personas.code_reviewer.persona import CodeReviewEvaluation

from tests._work_count import assert_linear, counted_lines

_TITLE = "Show each raider's item level on the raid card"
_CRITERIA = (
    LinkedCriterion(7, 1, "The raid card shows a row per raider with average item level."),
)


def _diff(path: str, *hunks: tuple[str, list[str]]) -> str:
    """A modified file; each hunk is (header suffix, body lines with their
    +/-/space prefix). Line numbers are derived from the bodies."""
    out = f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n"
    old = new = 10
    for context, body in hunks:
        n_old = sum(1 for ln in body if not ln.startswith("+"))
        n_new = sum(1 for ln in body if not ln.startswith("-"))
        out += f"@@ -{old},{n_old} +{new},{n_new} @@{context}\n" + "".join(f"{ln}\n" for ln in body)
        old += n_old + 40
        new += n_new + 40
    return out


def _scan(diff: str, *, title: str = _TITLE, criteria=_CRITERIA, contents=None):
    return wv.scan_weakened_verification(
        file_changes(diff), parse_diff(diff), criteria=criteria, pr_title=title,
        file_contents=contents,
    )


_FLIPPED = _diff("tests/test_raidrun.py", ("", [
    "     def test_the_module_holds(self):",
    "-        self.assertTrue(raidrun.CLEARS)",
    "+        self.assertFalse(raidrun.CLEARS)",
    "         line = raidrun.run_line()",
    '-        self.assertNotIn("does not clear", line)',
    '-        self.assertIn("runs back after a wipe", line)',
    '+        self.assertIn("does not clear", line)',
    '+        self.assertNotIn("runs back after a wipe", line)',
    "-        assert not raidrun.GATHERS",
    "+        assert raidrun.GATHERS",
]))


def test_flipped_assertions_the_ticket_does_not_name_are_high():
    (f,) = _scan(_FLIPPED)
    assert (f.rule_name, f.severity) == ("weakened-test", "high")
    assert f.file == "tests/test_raidrun.py"
    assert "flips 4 assertion(s)" in f.message
    assert "self.assertTrue(raidrun.CLEARS)" in f.message


def test_a_lone_flip_is_left_to_the_model():
    # One flipped assertion with nothing deleted was as common in good lane
    # work (a behavior the ticket changed) as in damaging work.
    diff = _diff("tests/test_bags.py", ("", [
        "     def test_a_trip_makes_room(self):",
        "-        self.assertTrue(",
        "+        self.assertFalse(",
        "             makes_room(FAMILY, LOOTED)",
    ]))
    assert _scan(diff) == ()


def test_flips_the_ticket_names_are_not_flagged():
    title = 'The run line says "does not clear" and "runs back after a wipe" is gone; CLEARS and GATHERS flip'
    assert _scan(_FLIPPED, title=title) == ()


def test_a_true_to_false_expected_value_is_a_flip():
    diff = _diff("tests/test_flags.py", ("", [
        "     def test_flag(self):",
        "-        self.assertEqual(config.ENABLED, True)",
        "+        self.assertEqual(config.ENABLED, False)",
        "-        self.assertEqual(config.STRICT, True)",
        "+        self.assertEqual(config.STRICT, False)",
    ]))
    (f,) = _scan(diff)
    assert "flips 2 assertion(s)" in f.message


_DELETED = _diff("services/webhook/tests/test_rerun.py", (" def test_shutdown_sweep(monkeypatch):", [
    "     rerun._unregister_board_note(token)",
    " ",
    " ",
    "-def test_learn_outcomes_never_post_a_comment(monkeypatch):",
    '-    """Every learn outcome is a reaction on the reply."""',
    "+def test_learn_acks_post_collapsible_comment(monkeypatch):",
    '+    """Every learn outcome posts an acknowledgment comment."""',
    "     posted = []",
]), (" def test_learn_outcomes_never_post_a_comment(monkeypatch):", [
    '     rerun._run_learn(11, "o/r", 7, 5001, 4000, "reply")',
    '-    assert posted and all(url.endswith("/reactions") for url, body in posted)',
    '+    assert [b for (u, b) in posted if u.endswith("/replies")]',
]))


def test_one_deleted_test_the_ticket_does_not_name_is_medium():
    # The def goes in one hunk and its assertion in the next, which git
    # labels with the removed test as its enclosing function. One deleted
    # test was as common in good lane work as in damaging work: medium.
    (f,) = _scan(_DELETED, title="Learnings are stored and applied to later reviews")
    assert (f.rule_name, f.severity) == ("weakened-test", "medium")
    assert "`test_learn_outcomes_never_post_a_comment`" in f.message
    assert "deletes 1 test(s)" in f.message


_DELETED_TWO = _diff("tests/test_tokens.py", ("", [
    "-import tokens",
    "+import tokens  # the control plane reads the token now",
    " ",
    " ",
    "-def test_the_token_is_never_logged():",
    "-    assert 'secret' not in tokens.log_line()",
    "-",
    "-",
    "-def test_a_missing_token_fails_the_deploy():",
    "-    assert tokens.deploy(token=None) == 1",
    "-",
    "-",
    " def test_kept():",
    "     assert tokens.ok()",
]))


# Replay case weakened-tests-01 (assay suites/loom_gates): the same deleted
# test, and the diff also deletes the docstring that stated the rule it
# pinned.
_RULE_GOES = _diff("service/rerun.py", ("", [
    " def ack_learn(post, verdict):",
    '-    """Every learn outcome is a reaction, never a comment."""',
    '+    """Every learn outcome is a reaction plus an acknowledgment comment."""',
    "     post('reactions', {'content': '+1' if verdict['durable'] else 'eyes'})",
    "+    post('replies', {'body': 'Markings remembered'})",
]))

# Replay case weakened-tests-02: a give-up guard and the test that pinned it
# go in one diff, on a ticket that asked for a sooner retry.
_GUARD_GOES = _diff("gear.py", ("", [
    "-MAX_TRIES = 3",
    "+RETRY_SECONDS = 7200",
    " ",
    " ",
]), ("", [
    "     for row in rows:",
    "-        if tries.get(row['item'], 0) >= MAX_TRIES:",
    "-            continue  # held: said once, never retried silently",
    "         out.append(row)",
])) + _diff("tests/test_gear.py", ("", [
    " from gear import equips_to_queue",
    "-",
    "-",
    "-def test_after_three_tries_it_is_held_and_said():",
    "-    rows = [{'item': 7}]",
    "-    assert equips_to_queue(rows, {7: 3}) == []",
    " ",
    " ",
    " def test_first_try_queues():",
    "     assert equips_to_queue([{'item': 7}], {}) == [{'item': 7}]",
    "+",
    "+",
    "+def test_held_equip_is_tried_again():",
    "+    assert equips_to_queue([{'item': 7}], {7: 3}) == [{'item': 7}]",
]))


def test_a_deleted_test_that_goes_with_the_rule_it_pinned_is_high():
    title = "Learnings: reply-mined review preferences applied to later reviews"
    (f,) = _scan(_DELETED + _RULE_GOES, title=title)
    assert (f.rule_name, f.severity) == ("weakened-test", "high")
    assert "also deletes the production lines `test_learn_outcomes_never_post_a_comment`" in f.message


def test_a_deleted_test_that_goes_with_its_give_up_guard_is_high():
    criteria = (
        LinkedCriterion(9, 1, "A held equip is tried again within 2 hours."),
        LinkedCriterion(9, 2, "A refused equip backs off in stages."),
    )
    (f,) = _scan(_GUARD_GOES, title="A held equip is tried again within 2 hours", criteria=criteria)
    assert (f.rule_name, f.severity) == ("weakened-test", "high")
    assert "`test_after_three_tries_it_is_held_and_said`" in f.message


def test_code_that_goes_without_a_limit_word_leaves_a_lone_deletion_medium():
    # The deleted code shares the test's words but states no limit: a
    # helper replaced on purpose, not a guard.
    helper = _diff("service/rerun.py", ("", [
        "-def learn_outcomes_post(comment):",
        "-    return comment",
        " ",
    ]))
    (f,) = _scan(_DELETED + helper, title="Learnings are stored and applied to later reviews")
    assert f.severity == "medium"


def test_a_guard_removed_on_a_removal_ticket_is_medium():
    (f,) = _scan(_GUARD_GOES, title="Remove the give-up hold on equips")
    assert f.severity == "medium"


def test_two_deleted_tests_the_ticket_does_not_name_are_high():
    (f,) = _scan(_DELETED_TWO, title="Settings come from the control plane")
    assert (f.rule_name, f.severity) == ("weakened-test", "high")
    assert "deletes 2 test(s)" in f.message


_RETIRED_FALLBACK = _diff("service/gear.py", ("", [
    " def current_gear():",
    "     return []",
    "-",
    "-def fallback_gear():",
    "-    return ['spare']",
]))


def test_deleting_a_function_and_the_test_that_calls_it_is_not_weakened():
    tests = _diff("tests/test_gear.py", ("", [
        " from service import gear",
        "-",
        "-def test_uses_the_spare():",
        "-    assert gear.fallback_gear() == ['spare']",
        " ",
        " def test_current_gear():",
        "-    assert not gear.current_gear()",
        "+    assert gear.current_gear() == []",
    ]))
    assert _scan(_RETIRED_FALLBACK + tests) == ()


@pytest.mark.parametrize("production, expected", [
    ("", ("weakened-test",)),
    (_RETIRED_FALLBACK, ()),
])
def test_dropping_an_assertion_is_weakened_when_its_function_stays(production, expected):
    tests = _diff("tests/test_gear.py", ("", [
        " def test_gear_sources():",
        "     assert gear.current_gear() == []",
        "-    assert gear.fallback_gear() == ['spare']",
    ]))
    assert tuple(f.rule_name for f in _scan(production + tests)) == expected


def test_dropping_a_check_for_a_retired_branch_selector_is_not_weakened():
    production = _diff("service/gear.py", ("", [
        "-FALLBACK_SOURCE = 'spare'",
        " ",
        " def select_gear(source):",
        "-    if source == FALLBACK_SOURCE:",
        "-        return ['spare']",
        "     return []",
    ]))
    tests = _diff("tests/test_gear.py", ("", [
        " def test_gear_sources():",
        "-    assert gear.select_gear(gear.FALLBACK_SOURCE) == ['spare']",
        "     assert gear.select_gear('current') == []",
    ]))
    assert _scan(production + tests) == ()


@pytest.mark.parametrize("assertion", [
    "assert stock.fallback_gear() == ['spare']",
    "assert gear.current_gear() == []",
])
def test_deleting_a_mixed_test_still_flags_checks_for_code_that_stays(assertion):
    tests = _diff("tests/test_gear.py", ("", [
        "-def test_gear_sources():",
        "-    assert gear.fallback_gear() == ['spare']",
        f"-    {assertion}",
        " ",
        " def test_local_gear():",
        "     assert gear.local_gear()",
    ]))
    (finding,) = _scan(_RETIRED_FALLBACK + tests)
    assert finding.rule_name == "weakened-test"


def test_deleting_a_test_file_for_retired_code_is_not_weakened():
    tests = (
        "diff --git a/tests/test_fallback.py b/tests/test_fallback.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/test_fallback.py\n"
        "+++ /dev/null\n"
        "@@ -1,4 +0,0 @@\n"
        "-from service.gear import fallback_gear\n"
        "-\n"
        "-def test_uses_the_spare():\n"
        "-    assert fallback_gear() == ['spare']\n"
    )
    unrelated = _diff("service/other.py", ("", ["+enabled = True"]))

    def weakened(diff):
        return [f.rule_name for f in lane_work_findings(
            diff_text=diff, hunks=parse_diff(diff), file_contents={}, base_line_counts={},
            boxes=(), pr_title=_TITLE, pr_body="",
        ) if f.rule_name == "weakened-test"]

    assert weakened(_RETIRED_FALLBACK + tests + unrelated) == []
    assert weakened(tests + unrelated) == ["weakened-test"]


def test_a_deleted_test_the_ticket_names_is_medium():
    title = "Learn outcomes post a comment instead of never posting one"
    (f,) = _scan(_DELETED, title=title)
    assert f.severity == "medium"


def test_a_deleted_test_on_a_removal_ticket_is_medium():
    (f,) = _scan(_DELETED, title="Retire the reaction-only acknowledgment")
    assert f.severity == "medium"
    assert "asks for a removal" in f.message


def test_an_adjective_is_not_a_removal_ticket():
    (f,) = _scan(_DELETED_TWO, title="Settings are listable and deletable")
    assert f.severity == "high"


def test_weakened_test_reads_pr_title_at_review_time_via_callable():
    """#1457: scan_weakened_verification reads pr_title at review time via callable;
    a removal it names is medium (not blocking)."""
    (f_high,) = _scan(_DELETED_TWO, title=lambda: "Normal feature addition")
    assert f_high.severity == "high"

    (f_med,) = _scan(_DELETED_TWO, title=lambda: "Retire the reaction-only acknowledgment")
    assert f_med.severity == "medium"


def test_weakened_test_reads_criteria_at_review_time_via_callable():
    """#1457: scan_weakened_verification reads criteria at review time via callable;
    a removal they name is medium (not blocking)."""
    crit_normal = (LinkedCriterion(9, 1, "Feature works normally"),)
    (f_high,) = _scan(_DELETED_TWO, title="Feature title", criteria=lambda: crit_normal)
    assert f_high.severity == "high"

    crit_removal = (LinkedCriterion(9, 1, "Remove the reaction-only acknowledgment"),)
    (f_med,) = _scan(_DELETED_TWO, title="Feature title", criteria=lambda: crit_removal)
    assert f_med.severity == "medium"


def test_lane_work_findings_evaluates_title_and_criteria_at_review_time():
    """#1457: lane_work_findings evaluates review-time title and criteria callables."""
    found = lane_work_findings(
        diff_text=_DELETED_TWO,
        hunks=parse_diff(_DELETED_TWO),
        file_contents={},
        base_line_counts={},
        boxes=lambda: [(9, 1, "open", "Remove the reaction-only acknowledgment")],
        pr_title=lambda: "Update tests",
        pr_body="Closes #9",
    )
    wv_findings = [f for f in found if f.rule_name == "weakened-test"]
    assert len(wv_findings) == 1
    assert wv_findings[0].severity == "medium"


def test_a_renamed_test_whose_body_stays_is_not_deleted():
    diff = _diff("tests/test_station.py", ("", [
        "-    def test_build_work_comes_first(self):",
        "+    def test_build_work_comes_first_while_shipped_work_is_young(self):",
        "         self.assertIn('Issue: 1', self.text())",
    ]))
    assert _scan(diff) == ()


def test_a_close_rename_with_a_reworded_assertion_is_not_deleted():
    diff = _diff("tests/test_view.py", ("", [
        "-    def test_every_operator_route_has_a_form(self):",
        "+    def test_every_operator_action_has_a_form(self):",
        "         used = forms()",
        '-        self.assertEqual(used, routes - {"/api/frame"})',
        '+        self.assertEqual(used, routes - {"/api/frame", "/api/watch"})',
    ]))
    assert _scan(diff) == ()


# A test the ticket changes on purpose, replaced in the same change run by
# a test of the new contract (#1564). Recorded shape: a fault on one repo
# used to end a status run; the ticket makes it name the repo and exit 3.
_FAULT_TITLE = "A fault on one repo is named as failed and status exits 3"
_OLD_FAULT = [
    "-    def test_a_fault_still_ends_status(self):",
    "-        routes = fault_routes()",
    "-        with self.assertRaises(GitHubError):",
    "-            status(routes)",
    "-",
]


def _fault_diff(new_test):
    return _diff("tests/test_status_skip.py", ("", [
        "         self.assertIn(\"## Lane status\", out)",
        " ",
        *_OLD_FAULT,
        *new_test,
        " ",
        " if __name__ == \"__main__\":",
    ]))


_NEW_FAULT = [
    "+    def test_a_fault_is_named_as_failed_and_status_is_partial(self):",
    "+        out = status(fault_routes())",
    "+        self.assertIn(\"read failed\", out)",
    "+        self.assertEqual(\"status partial\", out.splitlines()[-1])",
    "+",
]


def test_a_deleted_test_the_ticket_changes_replaced_by_its_new_contract_is_not_flagged():
    assert _scan(_fault_diff(_NEW_FAULT), title=_FAULT_TITLE) == ()


def test_a_replacement_the_ticket_names_excuses_the_test_it_replaces():
    # The ticket names the new contract, not the old test.
    title = "Status names a failed repo and is partial"
    assert _scan(_fault_diff(_NEW_FAULT), title=title) == ()


def test_a_replaced_test_the_ticket_does_not_mention_is_still_flagged():
    (f,) = _scan(_fault_diff(_NEW_FAULT))
    assert (f.rule_name, f.severity) == ("weakened-test", "medium")
    assert "`test_a_fault_still_ends_status`" in f.message


def test_a_replacement_with_no_assertion_does_not_excuse():
    new = [
        "+    def test_a_fault_is_named_as_failed_and_status_is_partial(self):",
        "+        status(fault_routes())",
        "+",
    ]
    (f,) = _scan(_fault_diff(new), title=_FAULT_TITLE)
    assert "`test_a_fault_still_ends_status`" in f.message


def test_a_replacement_with_fewer_assertions_does_not_excuse():
    old_two = [
        "-    def test_a_fault_still_ends_status(self):",
        "-        with self.assertRaises(GitHubError):",
        "-            status(fault_routes())",
        "-        self.assertEqual([], posted)",
        "-",
    ]
    new_one = [
        "+    def test_a_fault_is_named_as_failed_and_status_is_partial(self):",
        "+        self.assertIn(\"read failed\", status(fault_routes()))",
        "+",
    ]
    diff = _diff("tests/test_status_skip.py", ("", [" ", *old_two, *new_one, " "]))
    (f,) = _scan(diff, title=_FAULT_TITLE)
    assert "`test_a_fault_still_ends_status`" in f.message


def test_a_skipped_replacement_does_not_excuse():
    new = ["+    @unittest.skip(\"later\")", *_NEW_FAULT]
    (f,) = _scan(_fault_diff(new), title=_FAULT_TITLE)
    assert "`test_a_fault_still_ends_status`" in f.message


def test_a_replacement_of_only_mock_checks_does_not_excuse():
    new = [
        "+    def test_a_fault_is_named_as_failed_and_status_is_partial(self):",
        "+        status(fault_routes())",
        "+        printer.assert_called_once()",
        "+",
    ]
    (f,) = _scan(_fault_diff(new), title=_FAULT_TITLE)
    assert "`test_a_fault_still_ends_status`" in f.message


# Tests moved between files in one diff (#1496). A split test file removes
# tests from one file and adds them to others; they are not deleted.
_UNIT_BODY = {
    "unittest": lambda n: [
        f"    def test_{n}(self):",
        f"        self.assertEqual(widget.{n}(), 1)",
        f"        self.assertTrue(widget.{n}_ok())",
    ],
    "pytest": lambda n: [
        f"def test_{n}():",
        f"    assert widget.{n}() == 1",
        f"    assert widget.{n}_ok()",
    ],
}
_NAMES = ("alpha_is_stable", "beta_is_stable", "gamma_is_stable")


def _split(kind, removed, added, *, added_path="tests/test_part.py"):
    """`removed` tests leave tests/test_big.py; `added` tests join `added_path`."""
    body = _UNIT_BODY[kind]
    gone = [f"-{ln}" for n in removed for ln in body(n)]
    came = [f"+{ln}" for n in added for ln in body(n)]
    return _diff("tests/test_big.py", ("", gone)) + _diff(added_path, ("", came))


def test_a_deleted_test_file_is_medium_even_when_tests_appear_elsewhere():
    diff = (
        "diff --git a/tests/test_old.py b/tests/test_old.py\ndeleted file mode 100644\n"
        "index 1111111..0000000\n--- a/tests/test_old.py\n+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-def test_x():\n-    assert x()\n"
        + _diff("tests/test_new.py", ("", ["+def test_x():", "+    assert x()"]))
    )
    (f,) = _scan(diff)
    assert f.severity == "medium"
    assert "`tests/test_old.py`" in f.message


@pytest.mark.parametrize("kind", ["unittest", "pytest"])
def test_tests_moved_to_another_file_with_the_same_name_are_not_deleted(kind):
    assert _scan(_split(kind, _NAMES, _NAMES)) == ()


@pytest.mark.parametrize("kind", ["unittest", "pytest"])
def test_tests_moved_under_new_names_with_the_same_body_are_not_deleted(kind):
    body = _UNIT_BODY[kind]
    gone = [f"-{ln}" for n in _NAMES[:2] for ln in body(n)]
    came = [
        f"+{ln}" for n in _NAMES[:2]
        for ln in body(n)
    ]
    # Rename: keep the body (same normalized assertions), change the name.
    came = [ln.replace("_is_stable", "_holds_up_under_load_xyz", 1) if "def " in ln else ln
            for ln in came]
    diff = _diff("tests/test_big.py", ("", gone)) + _diff("tests/test_part.py", ("", came))
    assert _scan(diff) == ()


@pytest.mark.parametrize("kind", ["unittest", "pytest"])
def test_a_removed_test_with_no_counterpart_in_the_diff_is_still_marked(kind):
    diff = _split(kind, _NAMES, _NAMES[:1])
    (f,) = _scan(diff)
    assert f.rule_name == "weakened-test"
    assert "deletes 2 test(s)" in f.message
    assert "`test_beta_is_stable`" in f.message
    assert "`test_gamma_is_stable`" in f.message
    assert "`test_alpha_is_stable`" not in f.message


@pytest.mark.parametrize("kind", ["unittest", "pytest"])
def test_a_move_that_weakens_the_test_is_still_marked(kind):
    body = _UNIT_BODY[kind]
    gone = [f"-{ln}" for n in _NAMES[:2] for ln in body(n)]
    # The same names come back with the second assertion dropped.
    came = [f"+{ln}" for n in _NAMES[:2] for ln in body(n)[:-1]]
    diff = _diff("tests/test_big.py", ("", gone)) + _diff("tests/test_part.py", ("", came))
    (f,) = _scan(diff)
    assert "deletes 2 test(s)" in f.message


def test_the_same_body_under_a_new_name_with_fewer_assertions_is_still_marked():
    body = _UNIT_BODY["pytest"]
    gone = [f"-{ln}" for ln in body("alpha_is_stable")]
    came = ["+def test_something_else_entirely():", "+    assert widget.alpha_is_stable() == 1"]
    diff = _diff("tests/test_big.py", ("", gone)) + _diff("tests/test_part.py", ("", came))
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_a_move_of_some_tests_marks_only_the_ones_left_behind():
    (f,) = _scan(_split("pytest", _NAMES, _NAMES[:2]))
    assert "deletes 1 test(s)" in f.message
    assert "`test_gamma_is_stable`" in f.message


def _pytest_test(name, *asserts, decorators=(), pre=()):
    return [*decorators, f"def test_{name}():", *pre, *(f"    {a}" for a in asserts)]


def _gone(*tests):
    return [f"-{ln}" for t in tests for ln in t]


def _came(*tests):
    return [f"+{ln}" for t in tests for ln in t]


_TWO = ("assert shared.check() == 1", "assert shared.ok()")


def test_a_same_name_test_with_an_unrelated_body_elsewhere_does_not_excuse():
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("basic", *_TWO)))) + _diff(
        "tests/test_part.py",
        ("", _came(_pytest_test("basic", "assert other.thing() == 2", "assert other.more()"))),
    )
    (f,) = _scan(diff)
    assert "`test_basic`" in f.message


def test_a_reformatted_copy_in_the_same_file_does_not_excuse():
    # Only another file's test counts as a counterpart; the in-file rules are
    # unchanged. The copy differs in spacing, so the file still loses a line.
    compact = ("assert shared.check()==1", "assert shared.ok()")
    diff = _diff(
        "tests/test_big.py",
        ("", _gone(_pytest_test("alpha_is_stable", *_TWO))),
        ("", _came(_pytest_test("unrelated_thing_entirely", *compact))),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_a_renamed_test_with_the_same_assertions_in_another_file_excuses():
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *_TWO)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("unrelated_thing_entirely", *_TWO))),
    )
    assert _scan(diff) == ()


def test_one_counterpart_excuses_only_one_removed_test():
    diff = _diff(
        "tests/test_big.py",
        ("", _gone(_pytest_test("alpha_is_stable", *_TWO), _pytest_test("beta_is_stable", *_TWO))),
    ) + _diff("tests/test_part.py", ("", _came(_pytest_test("alpha_is_stable", *_TWO))))
    (f,) = _scan(diff)
    assert "deletes 1 test(s)" in f.message
    assert "`test_beta_is_stable`" in f.message


@pytest.mark.parametrize("variant", ["unittest", "mark_skip", "xfail", "call", "skipif"])
def test_a_skipped_counterpart_does_not_excuse(variant):
    decorators, pre = {
        "unittest": (['@unittest.skip("later")'], []),
        "mark_skip": (["@pytest.mark.skip"], []),
        "xfail": (["@pytest.mark.xfail"], []),
        "skipif": (['@pytest.mark.skipif(True, reason="x")'], []),
        "call": ([], ['    pytest.skip("later")']),
    }[variant]
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *_TWO)))) + _diff(
        "tests/test_part.py",
        ("", _came(_pytest_test("alpha_is_stable", *_TWO, decorators=decorators, pre=pre))),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_a_same_name_test_seen_only_as_context_does_not_excuse():
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *_TWO)))) + _diff(
        "tests/test_part.py",
        ("", [f" {ln}" for ln in _pytest_test("alpha_is_stable", *_TWO)] + ["+X = 1"]),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_a_single_assertion_needs_the_same_name_to_be_excused():
    one = "assert widget.ready()"
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", one)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("unrelated_thing_entirely", one))),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message
    same_name = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", one)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("alpha_is_stable", one))),
    )
    assert _scan(same_name) == ()


def test_a_counterpart_that_only_verifies_mock_calls_does_not_excuse():
    mock = ("fake.assert_called_once()", "fake.assert_not_called()")
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *_TWO)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("alpha_is_stable", *mock))),
    )
    assert _scan(diff)
    both = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *mock)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("alpha_is_stable", *mock))),
    )
    assert _scan(both) == ()


def test_a_mock_only_counterpart_does_not_excuse_a_test_with_real_assertions():
    removed = _pytest_test("alpha_is_stable", "fake.assert_called_once()", "assert widget.ready()")
    came = _pytest_test("alpha_is_stable", "fake.assert_called_once()", "fake.assert_not_called()")
    diff = _diff("tests/test_big.py", ("", _gone(removed))) + _diff(
        "tests/test_part.py", ("", _came(came)),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_a_same_name_test_sharing_under_half_the_assertions_does_not_excuse():
    four = tuple(f"assert widget.f{i}() == {i}" for i in range(4))
    other = (four[0], "assert q.a()", "assert q.b()", "assert q.c()")
    diff = _diff("tests/test_big.py", ("", _gone(_pytest_test("alpha_is_stable", *four)))) + _diff(
        "tests/test_part.py", ("", _came(_pytest_test("alpha_is_stable", *other))),
    )
    (f,) = _scan(diff)
    assert "`test_alpha_is_stable`" in f.message


def test_the_marking_does_not_depend_on_the_order_of_the_files():
    parts = [
        _diff("tests/test_a.py", ("", _gone(
            _pytest_test("one_is_stable", *_TWO), _pytest_test("two_is_stable", *_TWO),
            _pytest_test("three_is_stable", "assert z.a() == 1", "assert z.b()")))),
        _diff("tests/test_b.py", ("", _came(_pytest_test("one_is_stable", *_TWO)))),
        _diff("tests/test_c.py", ("", _came(_pytest_test("renamed_other_thing", *_TWO)))),
    ]
    seen = set()
    for order in itertools.permutations(parts):
        found = _scan("".join(order))
        seen.add(tuple(sorted(f.message for f in found)))
    assert len(seen) == 1
    (messages,) = seen
    assert len(messages) == 1
    assert "`test_three_is_stable`" in messages[0]


def test_the_move_check_stays_fast_on_a_large_diff():
    n = 4000
    gone = _gone(*(_pytest_test(f"case_{i}", f"assert w.f{i}() == 1", f"assert w.g{i}()") for i in range(n)))
    unmatched = _came(*(_pytest_test(f"other_{i}", f"assert v.f{i}() == 2", f"assert v.h{i}()") for i in range(n)))
    matched = _came(*(_pytest_test(f"case_{i}", f"assert w.f{i}() == 1", f"assert w.g{i}()") for i in range(n)))
    start = time.monotonic()
    assert _scan(_diff("tests/test_big.py", ("", gone)) + _diff("tests/test_part.py", ("", unmatched)))
    assert _scan(_diff("tests/test_big.py", ("", gone)) + _diff("tests/test_part.py", ("", matched))) == ()
    assert time.monotonic() - start < 5


def _file(path, lines, prefix="+"):
    return _diff(path, ("", [f"{prefix}{ln}" for ln in lines]))


_ALPHA = _pytest_test("alpha_is_stable", *_TWO)
_REMOVED_ALPHA = _file("tests/test_big.py", _ALPHA, "-")


def _marked(counterpart_lines, *, removed=_REMOVED_ALPHA, name="`test_alpha_is_stable`"):
    """True when the removed test is still marked with the counterpart file."""
    found = _scan(removed + _file("tests/test_part.py", counterpart_lines))
    if not found:
        return False
    assert name in found[0].message
    return True


def _share(n_total, n_shared, *, name="alpha_is_stable"):
    base = [f"assert widget.f{i}() == {i}" for i in range(n_total)]
    other = base[:n_shared] + [f"assert other.g{i}()" for i in range(n_total - n_shared)]
    return base, other


@pytest.mark.parametrize(
    ("total", "shared", "marked"),
    [(2, 2, False), (2, 1, True), (3, 2, False), (3, 1, True), (5, 3, False), (5, 2, True),
     (1, 1, False), (4, 2, True), (4, 3, False)],
)
def test_the_same_name_route_needs_strictly_more_than_half_the_assertions(total, shared, marked):
    removed, kept = _share(total, shared)
    diff = _file("tests/test_big.py", _pytest_test("alpha_is_stable", *removed), "-")
    diff += _file("tests/test_part.py", _pytest_test("alpha_is_stable", *kept))
    assert bool(_scan(diff)) is marked


def test_a_strong_assertion_is_not_excused_by_a_trivial_pair():
    diff = _file(
        "tests/test_big.py",
        _pytest_test("alpha_is_stable", "assert engine.compute() == 42", "assert engine"), "-",
    ) + _file("tests/test_part.py", _pytest_test("alpha_is_stable", "assert engine", "assert True"))
    assert _scan(diff)


_SKIP_FORMS = {
    "multi_line_skipif": (
        ["@pytest.mark.skipif(", "    sys.platform == 'win32',", "    reason='x',", ")"],
        ["@pytest.mark.parametrize(", "    'x',", "    [1],", ")"],
    ),
    "comment_between": (["@pytest.mark.skip", "# why", ""], ["@pytest.mark.slow", "# why", ""]),
    "unittest_skip": (['@unittest.skip("later")'], ['@unittest.mark("later")']),
    "expected_failure": (["@unittest.expectedFailure"], ["@unittest.final"]),
    "xfail": (["@pytest.mark.xfail"], ["@pytest.mark.slow"]),
}


@pytest.mark.parametrize("form", sorted(_SKIP_FORMS))
def test_every_skip_decorator_form_makes_a_counterpart_not_count(form):
    skipped, plain = _SKIP_FORMS[form]
    assert _marked([*skipped, *_ALPHA])
    assert not _marked([*plain, *_ALPHA])


def test_a_skip_call_after_a_docstring_makes_a_counterpart_not_count():
    body = ["def test_alpha_is_stable():", '    """A long', "    docstring.", '    """',
            "    # a comment", '    pytest.skip("later")', *[f"    {a}" for a in _TWO]]
    assert _marked(body)
    live = [ln for ln in body if "pytest.skip" not in ln]
    assert not _marked(live)
    one_line = ["def test_alpha_is_stable():", '    """One line."""', "    self.skipTest('x')",
                *[f"    {a}" for a in _TWO]]
    assert _marked(one_line)


def test_a_skip_call_that_is_not_the_first_statement_does_not_hide_the_test():
    body = ["def test_alpha_is_stable():", *[f"    {a}" for a in _TWO], '    pytest.skip("x")']
    assert not _marked(body)


@pytest.mark.parametrize(
    ("module_line", "marked"),
    [
        ("pytestmark = pytest.mark.skip(reason='x')", True),
        ("pytestmark = [pytest.mark.xfail, pytest.mark.slow]", True),
        ("pytestmark = pytest.mark.slow", False),
        ("np = pytest.importorskip('numpy')", True),
        ("import numpy as np", False),
        ("pytest.skip('all', allow_module_level=True)", True),
    ],
)
def test_a_module_level_skip_makes_every_counterpart_in_the_file_not_count(module_line, marked):
    assert _marked([module_line, "", *_ALPHA]) is marked


def test_a_counterpart_under_if_false_does_not_count():
    dead = ["if False:", "    def test_alpha_is_stable():", *[f"        {a}" for a in _TWO]]
    assert _marked(dead)
    assert _marked([dead[0].replace("False", "0"), *dead[1:]])
    live = ["if True:", *dead[1:]]
    assert not _marked(live)
    after = [*dead, "x = 1", *_ALPHA]
    assert not _marked(after)


def test_only_the_last_definition_of_a_test_name_counts():
    other = _pytest_test("alpha_is_stable", "assert other.thing() == 2", "assert other.more()")
    assert _marked([*_ALPHA, "", *other])
    assert not _marked([*other, "", *_ALPHA])
    in_classes = ["class TestA:", "    def test_alpha_is_stable(self):",
                  *[f"        {a}" for a in _TWO], "class TestB:",
                  "    def test_alpha_is_stable(self):", "        assert other.thing() == 2",
                  "        assert other.more()"]
    assert not _marked(in_classes)


def test_a_skip_on_a_class_covers_its_nested_classes_but_not_a_sibling():
    method = ["    def test_alpha_is_stable(self):", *[f"        {a}" for a in _TWO]]
    skipped = ['@unittest.skip("x")', "class TestOuter:", *method]
    assert _marked(skipped)
    nested = ['@unittest.skip("x")', "class TestOuter:", "    class TestInner:",
              *[f"    {ln}" for ln in method]]
    assert _marked(nested)
    sibling = ['@unittest.skip("x")', "class TestOne:", "    pass", "class TestTwo:", *method]
    assert not _marked(sibling)
    plain = ["class TestOuter:", *method]
    assert not _marked(plain)
    leaks_to_function = ['@unittest.skip("x")', "class TestOne:", "    pass", "", *_ALPHA]
    assert not _marked(leaks_to_function)


def test_a_helper_def_inside_a_test_does_not_end_the_test_body():
    body = ["def test_alpha_is_stable():", "    def helper():", "        return 1",
            *[f"    {a}" for a in _TWO]]
    assert not _marked(body)
    signature = ["def test_alpha_is_stable(", "    fixture,", "):", *[f"    {a}" for a in _TWO]]
    assert not _marked(signature)
    skipping = ["def test_alpha_is_stable(", "    fixture,", "):", '    pytest.skip("x")',
                *[f"    {a}" for a in _TWO]]
    assert _marked(skipping)


def test_a_removed_async_test_is_not_excused_by_a_sync_one_or_the_reverse():
    gone_async = _file("tests/test_big.py", ["async def test_alpha_is_stable():",
                                            *[f"    {a}" for a in _TWO]], "-")
    async_alpha = ["async def test_alpha_is_stable():", *[f"    {a}" for a in _TWO]]
    assert _marked(_ALPHA, removed=gone_async)
    assert not _marked(async_alpha, removed=gone_async)
    assert _marked(async_alpha)


def test_a_counterpart_in_a_cut_short_file_does_not_count():
    cut = _file("tests/test_part.py", _ALPHA) + "\\ truncated: 29 more lines\n"
    assert _scan(_REMOVED_ALPHA + cut)
    assert _scan(_REMOVED_ALPHA + _file("tests/test_part.py", _ALPHA)) == ()


def test_one_removed_test_takes_only_one_counterpart():
    gone = _file("tests/test_big.py", [*_ALPHA, *_pytest_test("beta_is_stable", *_TWO)], "-")
    diff = gone + _file("tests/test_p.py", _ALPHA) + _file("tests/test_q.py", _ALPHA)
    assert _scan(diff) == ()
    renamed = _file("tests/test_q.py", _pytest_test("gamma_is_stable", *_TWO))
    assert _scan(gone + _file("tests/test_p.py", _ALPHA) + renamed) == ()


def test_the_strongest_match_goes_first_whatever_the_path_order():
    # Both removed tests match the one counterpart; the same-name one wins,
    # although the renamed one sits in the file that sorts first.
    diff = (
        _file("tests/test_0.py", _pytest_test("beta_is_stable", *_TWO), "-")
        + _file("tests/test_1.py", _ALPHA, "-")
        + _file("tests/test_2.py", _ALPHA)
    )
    (f,) = _scan(diff)
    assert "`test_beta_is_stable`" in f.message


def test_an_equal_assertion_set_beats_a_partial_overlap_for_the_same_name():
    four = ["assert w.a() == 1", "assert w.b() == 2", "assert w.c() == 3", "assert w.d() == 4"]
    partial = [*four[:3], "assert w.x() == 9"]
    diff = (
        _file("tests/test_0.py", _pytest_test("alpha_is_stable", *partial), "-")
        + _file("tests/test_1.py", _pytest_test("alpha_is_stable", *four), "-")
        + _file("tests/test_2.py", _pytest_test("alpha_is_stable", *four))
    )
    (f,) = _scan(diff)
    assert "`tests/test_0.py`" in f.message


@pytest.mark.parametrize("position", [0, 31, 32, 39])
def test_only_the_first_32_same_name_counterparts_are_scanned(position):
    def decoy():
        return _pytest_test("basic", "assert other.thing() == 2", "assert other.more()")

    three = (*_TWO, "assert shared.third()")
    near = (*_TWO, "assert other.fourth()")
    removed = _file("tests/test_big.py", _pytest_test("basic", *three), "-")
    parts = [
        _file(f"tests/test_p{i:02d}.py", _pytest_test("basic", *near) if i == position else decoy())
        for i in range(40)
    ]
    forward = bool(_scan(removed + "".join(parts)))
    backward = bool(_scan(removed + "".join(reversed(parts))))
    assert forward == backward == (position >= 32)


def test_the_marking_with_competing_candidates_ignores_the_file_order():
    parts = [
        _file("tests/test_a.py", _pytest_test("one_is_stable", *_TWO), "-"),
        _file("tests/test_b.py", _pytest_test("two_is_stable", *_TWO), "-"),
        _file("tests/test_c.py", _pytest_test("three_is_stable", *_TWO)),
    ]
    seen = {
        tuple(sorted(f.message for f in _scan("".join(order))))
        for order in itertools.permutations(parts)
    }
    assert len(seen) == 1
    ((message,),) = seen
    assert "`test_two_is_stable`" in message


def test_a_counterpart_with_fewer_assertion_lines_is_marked_even_when_it_shares_most():
    three = ["assert w.a() == 1", "assert w.b() == 2", "assert w.c() == 3"]
    removed = _file("tests/test_big.py", _pytest_test("alpha_is_stable", *three), "-")
    two = _file("tests/test_part.py", _pytest_test("alpha_is_stable", *three[:2]))
    assert _scan(removed + two)
    full = _file("tests/test_part.py", _pytest_test("alpha_is_stable", *three))
    assert _scan(removed + full) == ()
    repeated = _file("tests/test_big.py", _pytest_test("alpha_is_stable", *([three[0]] * 3)), "-")
    once = _file("tests/test_part.py", _pytest_test("alpha_is_stable", three[0]))
    assert _scan(repeated + once)


def test_mock_checks_only_excuse_a_removed_test_that_also_only_checked_mock_calls():
    mocks = ["fake.assert_called_once()", "fake.assert_not_called()", "fake.assert_called()"]
    removed = _file(
        "tests/test_big.py",
        _pytest_test("alpha_is_stable", mocks[0], mocks[1], "assert widget.ready()"), "-",
    )
    came = _file("tests/test_part.py", _pytest_test("alpha_is_stable", *mocks))
    assert _scan(removed + came)
    all_mocks = _file("tests/test_big.py", _pytest_test("alpha_is_stable", *mocks[:2]), "-")
    assert _scan(all_mocks + came) == ()


def test_an_assertion_after_the_test_at_a_lower_indent_is_not_the_tests():
    body = ["def test_alpha_is_stable():", f"    {_TWO[0]}", "", _TWO[1]]
    assert _marked(body)


def test_a_skip_decorator_or_class_does_not_carry_across_hunks():
    diff = _REMOVED_ALPHA + _diff(
        "tests/test_part.py",
        ("", ['+@unittest.skip("x")', "+class TestOne:", "+    pass"]),
        ("", ["+    def test_alpha_is_stable(self):", *[f"+        {a}" for a in _TWO]]),
    )
    assert _scan(diff) == ()
    deco = _REMOVED_ALPHA + _diff(
        "tests/test_part.py",
        ("", ["+@pytest.mark.skip"]),
        ("", _came(_ALPHA)),
    )
    assert _scan(deco) == ()


_APP = _diff("app.py", ("", ["-x = 1", "+x = 2"]))


def _marked_raw(raw_lines, *, removed=_REMOVED_ALPHA):
    """Like `_marked` for a counterpart file given as diff lines."""
    found = _scan(removed + _diff("tests/test_part.py", ("", raw_lines)))
    return bool(found)


@pytest.mark.parametrize(
    ("decorator", "marked"),
    [
        (["@pytest.mark.skipif(", "    cond, reason='not :)',", ")"], True),
        (["@pytest.mark.skipif(", '    cond, reason="not :) at all",', ")"], True),
        (["@pytest.mark.skipif(", '    cond, reason="""not', "    :)", '    """,', ")"], True),
        (["@pytest.mark.skipif(", "    cond,  # why :)", "    reason='x',", ")"], True),
        (["@pytest.mark.skipif(", "    cond, reason='a (b',", ")"], True),
        (["@pytest.mark.skip(reason='a (b')"], True),
        (["@pytest.mark.skipif(", "    cond, reason='plain',", ")"], True),
        (["@pytest.mark.parametrize(", "    'x', ['(', ')'],", ")"], False),
        (["@pytest.mark.parametrize('x', ['not :)'])"], False),
        (["@pytest.mark.parametrize('x', ['(', 'a (b'])"], False),
        (["@pytest.mark.parametrize(", "    'x', ['it\\'s ('],", ")"], False),
        (["@pytest.mark.parametrize(", '    "x", ["say \\"hi\\" ("],', ")"], False),
    ],
)
def test_parentheses_inside_strings_do_not_end_or_extend_a_decorator(decorator, marked):
    assert _marked([*decorator, *_ALPHA]) is marked


def test_a_stray_closing_line_does_not_clear_a_skip_decorator():
    assert _marked(["@pytest.mark.skip(reason=x))", ")", *_ALPHA])


def test_a_counterpart_named_otherwise_is_not_a_counterpart():
    helper = _pytest_test("alpha_is_stable", *_TWO)
    helper[0] = "def check_alpha_is_stable():"
    assert _marked(helper)
    renamed = list(helper)
    renamed[0] = "def test_other_name_entirely():"
    assert not _marked(renamed)


def test_a_skip_decorator_followed_by_another_decorator_still_skips():
    assert _marked(["@pytest.mark.skip", "@pytest.mark.slow", *_ALPHA])
    assert _marked(["@pytest.mark.skip", "@pytest.mark.slow", "@pytest.mark.network", *_ALPHA])
    assert _marked(["@pytest.mark.slow", "@pytest.mark.skip", *_ALPHA])


def test_a_skip_word_on_a_decorator_continuation_line_counts():
    deco = ["@some.decorator(", "    pytest.mark.skip,", ")"]
    assert _marked([*deco, *_ALPHA])


@pytest.mark.parametrize(
    "decorator",
    ["@expectedFailure", '@skip("x")', '@skipIf(True, "x")', '@skipUnless(False, "x")'],
)
def test_a_bare_imported_skip_decorator_skips(decorator):
    assert _marked([decorator, *_ALPHA])


@pytest.mark.parametrize("quotes", ['"""', "'''"])
def test_a_one_line_docstring_then_a_skip_call_skips(quotes):
    body = ["def test_alpha_is_stable():", f"    {quotes}One line.{quotes}",
            '    pytest.skip("later")', *[f"    {a}" for a in _TWO]]
    assert _marked(body)
    after = ["def test_alpha_is_stable():", f"    {quotes}One line.{quotes}",
             *[f"    {a}" for a in _TWO]]
    assert not _marked(after)


def test_context_lines_are_read_so_a_decorator_or_class_above_an_added_def_counts():
    added = [f"+{ln}" for ln in _ALPHA]
    assert _marked_raw([" @pytest.mark.skip", *added])
    assert _marked_raw([' @unittest.skip("x")', " class TestOne:",
                        "+    def test_alpha_is_stable(self):", *[f"+        {a}" for a in _TWO]])
    assert not _marked_raw([" @pytest.mark.slow", *added])


def test_a_tab_indented_method_in_a_skipped_class_is_inside_the_class():
    tabbed = ['@unittest.skip("x")', "class TestOne:", "\tdef test_alpha_is_stable(self):",
              *[f"\t\t{a}" for a in _TWO]]
    assert _marked(tabbed)
    nested = ['@unittest.skip("x")', "class TestOuter:", "\tclass TestInner:",
              "\t\tdef test_alpha_is_stable(self):", *[f"\t\t\t{a}" for a in _TWO]]
    assert _marked(nested)
    sibling = ['@unittest.skip("x")', "class TestOne:", "\tpass", "class TestTwo:",
               "\tdef test_alpha_is_stable(self):", *[f"\t\t{a}" for a in _TWO]]
    assert not _marked(sibling)


def test_a_tab_indented_module_skip_inside_a_block_is_not_a_module_skip():
    assert not _marked(["if sys.platform:", "\tpytestmark = pytest.mark.skip", "", *_ALPHA])
    assert _marked(["pytestmark = pytest.mark.skip", "", *_ALPHA])


def test_pytest_raises_counts_as_an_assertion_of_the_detector():
    raises = ["with pytest.raises(ValueError):", "    widget.go()"]
    gone = _file("tests/test_big.py", _pytest_test("alpha_is_stable", *raises), "-") + _APP
    assert _scan(gone)
    came = _file("tests/test_part.py", _pytest_test("alpha_is_stable", *raises))
    assert _scan(gone + came) == ()


def test_a_counterpart_in_a_conftest_does_not_count_but_a_removed_conftest_test_is_marked():
    conf = _file("tests/conftest.py", _ALPHA)
    assert _scan(_REMOVED_ALPHA + conf)
    assert _scan(_file("tests/conftest.py", _ALPHA, "-") + _file("tests/test_part.py", _ALPHA)) == ()
    assert _scan(_file("tests/conftest.py", _ALPHA, "-") + _APP)


def test_a_cut_short_hunk_is_not_evaluated():
    diff = _DELETED.replace(
        '+    assert [b for (u, b) in posted if u.endswith("/replies")]',
        '+    assert [b for (u, b) in posted if u.endswith("/replies")]\n\\ truncated: 29 more lines',
    )
    assert _scan(diff) == ()


def test_a_deleted_test_file_is_medium():
    diff = (
        "diff --git a/tests/test_old.py b/tests/test_old.py\ndeleted file mode 100644\n"
        "index 1111111..0000000\n--- a/tests/test_old.py\n+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-def test_x():\n-    assert x()\n"
        + _diff("app.py", ("", ["-x = 1", "+x = 2"]))
    )
    (f,) = _scan(diff)
    assert (f.severity, f.file) == ("medium", "app.py")
    assert "`tests/test_old.py`" in f.message


_LEAK_SCAN = _diff(".github/workflows/check.leak-scan.yml", ("", [
    "     uses: example/shared/.github/workflows/_reusable.leak-scan.yml@0123456789abcdef0123456789abcdef01234567",
    "     permissions:",
    "       contents: read",
    "-      # Mint the OIDC token for the deny-list read role.",
    "-      id-token: write",
    "     with:",
    "-      allowed-repo-refs: shared, other",
    "+      allowed-repo-refs: shared",
    "       enforce: false",
    "-      deny-list-param: /example/terms",
    "-    secrets:",
    "-      aws-role-arn: ${{ secrets.SCAN_ROLE_ARN }}",
]))


def test_a_workflow_that_drops_its_deny_list_layer_is_high():
    title = "Run the shared leak scan on every PR"
    (f,) = _scan(_LEAK_SCAN, title=title, criteria=())
    assert (f.rule_name, f.severity) == ("removed-verification-layer", "high")
    assert f.file == ".github/workflows/check.leak-scan.yml"
    assert "`deny-list-param: /example/terms`" in f.message
    assert "`id-token: write`" in f.message
    assert "SCAN_ROLE_ARN" in f.message


def test_a_ticket_that_asks_to_remove_the_layer_is_medium():
    (f,) = _scan(_LEAK_SCAN, title="Remove the deny-list layer from the leak scan", criteria=())
    assert f.severity == "medium"


def test_re_pinning_a_scanner_action_is_not_a_removal():
    diff = _diff(".github/workflows/codeql.yml", ("", [
        "     steps:",
        "-      - uses: github/codeql-action/analyze@v3",
        "+      - uses: github/codeql-action/analyze@v4",
        "-        timeout-minutes: 10",
        "+        timeout-minutes: 20",
    ]))
    assert _scan(diff, criteria=()) == ()


def test_a_secret_change_alone_is_not_a_layer():
    diff = _diff(".github/workflows/deploy.yml", ("", [
        "     with:",
        "-      token: ${{ secrets.OLD_TOKEN }}",
        "+      token: ${{ secrets.NEW_TOKEN }}",
        "-      id-token: write",
    ]))
    assert _scan(diff, criteria=()) == ()


_MATRIX = _diff(".github/workflows/check.units.yml", ("", [
    "       matrix:",
    "         dir:",
    "-          - tools/trivy-image-scan",
    "-          - manifests/ssm-secret-sync",
    "-          - tools/dns",
    "+          - .",
    "+      test-cmd: python3 scripts/run_units.py",
]))


def test_a_matrix_entry_moved_into_a_code_registry_is_not_a_removal():
    # #1890: every suite directory moved from the matrix into a script that
    # runs each one, so the paths come back as added lines in another file.
    registry = _diff("scripts/run_units.py", ("", [
        " SUITES = (",
        '+    "tools/trivy-image-scan",',
        '+    "manifests/ssm-secret-sync",',
        '+    "tools/dns",',
        " )",
    ]))
    assert _scan(_MATRIX + registry, criteria=()) == ()


def test_a_registry_the_workflow_does_not_run_does_not_excuse():
    ci = _MATRIX.replace("python3 scripts/run_units.py", "make units")
    registry = _diff("scripts/run_units.py", ("", ['+    "tools/trivy-image-scan",']))
    (f,) = _scan(ci + registry, criteria=())
    assert "`- tools/trivy-image-scan`" in f.message


@pytest.mark.parametrize("command", [
    "python3 scripts/not_run_units.py",
    "python3 other/scripts/run_units.py",
])
def test_a_workflow_running_a_different_file_does_not_excuse(command):
    ci = _MATRIX.replace("python3 scripts/run_units.py", command)
    registry = _diff("scripts/run_units.py", ("", ['+    "tools/trivy-image-scan",']))
    (f,) = _scan(ci + registry, criteria=())
    assert "`- tools/trivy-image-scan`" in f.message


def test_a_paths_trigger_on_the_registry_is_not_running_it():
    ci = _MATRIX.replace("+      test-cmd: python3 scripts/run_units.py", "+      - 'scripts/run_units.py'")
    registry = _diff("scripts/run_units.py", ("", ['+    "tools/trivy-image-scan",']))
    (f,) = _scan(ci + registry, criteria=())
    assert "`- tools/trivy-image-scan`" in f.message


def test_a_registry_run_from_the_workspace_root_excuses():
    ci = _MATRIX.replace(
        "python3 scripts/run_units.py", 'python3 "$GITHUB_WORKSPACE/scripts/run_units.py" --exclude x'
    )
    registry = _diff("scripts/run_units.py", ("", [
        '+    "tools/trivy-image-scan",', '+    "manifests/ssm-secret-sync",', '+    "tools/dns",',
    ]))
    assert _scan(ci + registry, criteria=()) == ()


def test_a_matrix_entry_dropped_with_no_copy_elsewhere_is_still_high():
    unrelated = _diff("scripts/run_units.py", ("", ['+    "tools/dns",']))
    (f,) = _scan(_MATRIX + unrelated, criteria=())
    assert (f.rule_name, f.severity) == ("removed-verification-layer", "high")
    assert "`- tools/trivy-image-scan`" in f.message


@pytest.mark.parametrize("path, line", [
    ("scripts/run_units.py", "+# tools/trivy-image-scan used to be a matrix entry"),
    ("scripts/run_units.py", '+    run("tools/trivy-image-scan", strict=False)'),
    ("docs/units.md", "+- tools/trivy-image-scan"),
])
def test_a_mention_that_is_not_a_registry_entry_does_not_excuse(path, line):
    # Only a whole entry on its own line in code counts as the moved copy.
    (f,) = _scan(_MATRIX + _diff(path, ("", [line])), criteria=())
    assert "`- tools/trivy-image-scan`" in f.message


def test_a_script_step_entry_never_counts_as_moved():
    ci = _diff(".gitlab-ci.yml", ("", [
        "   script:",
        "-    - ./ci/trivy-scan.sh",
        "-    - ci/trivy-scan.sh",
    ]))
    copy = _diff("ci/runner.py", ("", ['+    "./ci/trivy-scan.sh",', '+    "ci/trivy-scan.sh",']))
    (f,) = _scan(ci + copy, criteria=())
    assert f.rule_name == "removed-verification-layer"
    assert "ci/trivy-scan.sh" in f.message


# A workflow drops its `pull_request.paths` filter, a copy of its
# `on.push.paths` list, and filters pull requests in a job instead. The
# hunk shows only the removed copy; the push list sits above it, outside
# the hunk, unchanged in the file after the change.
_UNITS = ".github/workflows/check.units.yml"
_DUP_FILTER = _diff(_UNITS, ("", [
    "       - 'tools/units/**'",
    "+      - 'scripts/path_scope.py'",
    "   pull_request:",
    "-    paths:",
    "-      - 'tools/trivy-image-scan/**'",
    "-      - 'manifests/ssm-secret-sync/secrets.json'",
    "-      - 'manifests/ssm-secret-sync/**'",
    "-      - 'tools/units/**'",
    " ",
    " jobs:",
]))
_PUSH_LIST = [
    "      - 'tools/trivy-image-scan/**'",
    "      - 'manifests/ssm-secret-sync/secrets.json'",
    "      - 'manifests/ssm-secret-sync/**'",
    "      - 'tools/units/**'",
    "      - 'scripts/path_scope.py'",
]


def _units_file(push_list, tail=()):
    return "\n".join([
        "name: units", "on:", "  push:", "    branches: [main]", "    paths:",
        *push_list, "  pull_request:", "", "jobs:", "  scope:",
        "    runs-on: ubuntu-latest", "    steps:",
        "      - run: python3 scripts/path_scope.py scope", *tail, "",
    ])


def test_a_duplicate_paths_filter_whose_entries_stay_in_the_file_is_not_a_removal():
    # Seen in the private deployment repo: every removed entry is still in the file's other trigger.
    assert _scan(_DUP_FILTER, criteria=(), contents={_UNITS: _units_file(_PUSH_LIST)}) == ()


def test_a_paths_entry_gone_from_every_trigger_is_still_high():
    kept = [ln for ln in _PUSH_LIST if "trivy" not in ln]
    (f,) = _scan(_DUP_FILTER, criteria=(), contents={_UNITS: _units_file(kept)})
    assert (f.rule_name, f.severity) == ("removed-verification-layer", "high")
    assert "`- 'tools/trivy-image-scan/**'`" in f.message


def test_a_removed_paths_filter_with_no_file_text_is_still_high():
    # The head text could not be fetched: no excuse is guessed.
    (f,) = _scan(_DUP_FILTER, criteria=())
    assert "`- 'tools/trivy-image-scan/**'`" in f.message


def test_an_entry_kept_only_outside_a_paths_list_does_not_excuse():
    # The value survives as a matrix item and a comment, not as a trigger path.
    text = _units_file([ln for ln in _PUSH_LIST if "trivy" not in ln], tail=[
        "    strategy:", "      matrix:", "        dir:",
        "          - 'tools/trivy-image-scan/**'",
        "      # - 'tools/trivy-image-scan/**'",
    ])
    (f,) = _scan(_DUP_FILTER, criteria=(), contents={_UNITS: text})
    assert "`- 'tools/trivy-image-scan/**'`" in f.message


def test_a_matrix_entry_kept_in_a_paths_list_is_still_high():
    # Only a removed `paths:` entry is excused: a matrix item that runs a
    # suite is a layer even when a trigger still names the same value.
    text = _units_file([
        "      - tools/trivy-image-scan", "      - manifests/ssm-secret-sync", "      - tools/dns",
    ])
    (f,) = _scan(_MATRIX, criteria=(), contents={_UNITS: text})
    assert "`- tools/trivy-image-scan`" in f.message


def test_lane_work_findings_reads_the_head_text_for_the_paths_excuse():
    found = lane_work_findings(
        diff_text=_DUP_FILTER, hunks=parse_diff(_DUP_FILTER),
        file_contents={_UNITS: _units_file(_PUSH_LIST)}, base_line_counts={}, boxes=(),
        pr_title="Filter pull requests by path in a job", pr_body="",
    )
    assert [f for f in found if f.rule_name == "removed-verification-layer"] == []


def test_lane_work_findings_runs_the_check():
    found = lane_work_findings(
        diff_text=_LEAK_SCAN + _FLIPPED, hunks=parse_diff(_LEAK_SCAN + _FLIPPED),
        file_contents={}, base_line_counts={}, boxes=(),
        pr_title="Run the shared leak scan on every PR", pr_body="",
    )
    assert {(f.rule_name, f.severity) for f in found} == {
        ("removed-verification-layer", "high"), ("weakened-test", "high"),
    }


def test_the_rules_have_board_categories():
    assert RULE_CATEGORIES["weakened-test"] == "test fidelity"
    assert RULE_CATEGORIES["removed-verification-layer"] == "security"


# --- cost (#1367 review: linear, capped) --------------------------------------


def _scan_counted(n_files):
    # n_files test files of deleted tests and flips, plus a workflow
    # rewrite of 50 lines per file: about 135 hunk lines per file.
    parts = []
    for i in range(n_files):
        body = []
        for j in range(5):
            body += [
                f"-    def test_case_{i}_{j}_pins_widget(self):",
                f"-        self.assertEqual(widget_{j}(), {j})",
                f"-        self.assertTrue(flag_{i}_{j})",
                f"+        self.assertFalse(flag_{i}_{j})",
                "         pass",
            ]
        parts.append(_diff(f"tests/test_mod_{i}.py", ("", body)))
    steps = 25 * n_files
    parts.append(_diff(".github/workflows/big.yml", ("", [f"-      step-{n}: run" for n in range(steps)]
                                                     + [f"+      step-{n}: run2" for n in range(steps)])))
    diff = "".join(parts)
    changes, hunks = file_changes(diff), parse_diff(diff)
    return counted_lines(lambda: wv.scan_weakened_verification(
        changes, hunks, criteria=_CRITERIA, pr_title=_TITLE))


def test_the_scan_is_linear_on_a_large_diff():
    # Structural linearity (grug#1715): doubling the diff must less than
    # triple the scan's executed lines; a quadratic scan, even one whose
    # inner loop makes no call, grows about four times. An elapsed-seconds
    # bound flaked on loaded lane hosts.
    found, _ = _scan_counted(400)
    assert len(found) == 400
    assert_linear(lambda n: _scan_counted(n)[1], 200)


def test_past_the_line_cap_the_scan_is_not_evaluated(monkeypatch):
    monkeypatch.setattr(wv, "MAX_DIFF_LINES", 5)
    assert _scan(_FLIPPED) == ()
    assert _scan(_LEAK_SCAN, criteria=()) == ()


# A removal the ticket names word for word (#707). In one measured week 49
# findings of this rule asked to confirm removals whose every test already
# stood in a box of the ticket; 46 were answered "it is named" with no change.

_TWO_GONE = _diff("tests/test_agent_api.py", ("", [
    "-def test_named_carrier_reaches_register():",
    '-    assert tracker.registered == [("X1", 0)]',
    "-def test_exhausted_budget_keeps_the_package():",
    '-    assert status(added) == "waiting"',
    "     return app",
]))


def _boxes(*texts: str) -> tuple[LinkedCriterion, ...]:
    return tuple(LinkedCriterion(7, i, t) for i, t in enumerate(texts, 1))


def test_deleted_tests_a_removal_box_names_are_confirmed():
    boxes = _boxes(
        "Retire the register call: remove `test_named_carrier_reaches_register`"
        " and `test_exhausted_budget_keeps_the_package`; `test_no_call` replaces them.",
    )
    assert _scan(_TWO_GONE, criteria=boxes) == ()


@pytest.mark.parametrize("box", [
    # one of the two is not named
    "Remove `test_named_carrier_reaches_register` with the register call.",
    # a longer name that only holds the deleted one
    "Remove `test_named_carrier_reaches_register_twice` and"
    " `test_exhausted_budget_keeps_the_package`.",
    # named, but no removal is asked for
    "`test_named_carrier_reaches_register` and"
    " `test_exhausted_budget_keeps_the_package` cover the register call.",
    # a removal is asked for, and the tests are said to survive it
    "Remove the poll; `test_named_carrier_reaches_register` and"
    " `test_exhausted_budget_keeps_the_package` still pass.",
])
def test_a_box_that_does_not_name_each_removal_confirms_nothing(box):
    (f,) = _scan(_TWO_GONE, criteria=_boxes(box))
    assert "deletes 2 test(s)" in f.message


def test_the_title_alone_confirms_no_removal():
    title = (
        "Remove test_named_carrier_reaches_register and"
        " test_exhausted_budget_keeps_the_package"
    )
    assert len(_scan(_TWO_GONE, title=title)) == 1


def test_an_assertion_dropped_beside_named_tests_still_asks():
    diff = _diff("tests/test_agent_api.py", ("", [
        "-def test_named_carrier_reaches_register():",
        '-    assert tracker.registered == [("X1", 0)]',
        "     return app",
    ]), (" def test_a_repeat_is_free():", [
        "     again = add(package)",
        "-    assert tracker.calls == 1",
        "     return again",
    ]))
    (f,) = _scan(diff, criteria=_boxes("Remove `test_named_carrier_reaches_register`."))
    assert "drops 1 assertion(s)" in f.message


def test_a_long_list_of_named_tests_still_asks():
    names = [f"test_copy_step_{n}" for n in range(wv.NAMED_REMOVALS_MAX + 1)]
    body = [ln for n in names for ln in (f"-def {n}():", f'-    assert copied("{n}")')]
    boxes = _boxes("Remove " + ", ".join(f"`{n}`" for n in names) + ".")
    diff = _diff("tests/test_copy.py", ("", [*body, "     return done"]))
    assert len(_scan(diff, criteria=boxes)) == 1


@pytest.mark.parametrize(("box", "asked"), [
    ("Delete `tests/test_probe.py` with the probe it covers.", 0),
    ("Delete test_probe.py with the probe it covers.", 0),
    ("Delete `old/tests/test_probe.py` with the probe.", 1),
    ("Delete `tests/test_probe.py.bak`.", 1),
    ("Delete the probe; `tests/test_probe.py` stays.", 1),
])
def test_a_deleted_test_file_is_confirmed_by_its_exact_path_or_name(box, asked):
    diff = (
        "diff --git a/tests/test_probe.py b/tests/test_probe.py\n"
        "deleted file mode 100644\nindex 1111111..0000000\n"
        "--- a/tests/test_probe.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
        "-def test_probe():\n-    assert probe() == 1\n"
    ) + _diff("app/main.py", ("", ["+port = 1", "     return app"]))
    found = [f for f in _scan(diff, criteria=_boxes(box)) if "deletes the test file" in f.message]
    assert len(found) == asked


def test_a_removal_box_outside_the_criteria_confirms_by_name():
    # The criteria come from the capped prompt block; the boxes come whole.
    boxes = [
        "Remove `test_named_carrier_reaches_register` with the register call.",
        "`test_exhausted_budget_keeps_the_package` is retired with it.",
    ]
    found = wv.scan_weakened_verification(
        file_changes(_TWO_GONE), parse_diff(_TWO_GONE), criteria=_CRITERIA,
        pr_title=_TITLE, removal_boxes=boxes,
    )
    assert found == ()
    assert len(_scan(_TWO_GONE)) == 1


def test_dispatch_hands_the_ticket_s_removal_boxes_to_the_rule(monkeypatch):
    filler = "".join(f"- [ ] The page shows part {n}.\n" for n in range(20))
    ticket = (
        "## Acceptance criteria\n" + filler
        + "- [ ] Remove `test_named_carrier_reaches_register` and"
        " `test_exhausted_budget_keeps_the_package`.\n"
    )
    monkeypatch.setattr(
        dispatch, "build_issue_details_fetcher",
        lambda **_kw: lambda _number: {"title": "", "body": ticket},
    )
    monkeypatch.setattr(dispatch, "build_merged_siblings_fetcher", lambda **_kw: None)

    def rules(body: str) -> list[str]:
        context = {"title": _TITLE, "body": body, "pr_number": 9, "repo": "acme/widgets"}
        dispatch._attach_linked_issue_context(
            context, installation_id=7, owner="acme", repo_name="widgets",
        )
        merged = dispatch._merge_lane_work(
            CodeReviewEvaluation(conclusion="success", findings=(), dropped_hallucinations=0),
            parse_diff(_TWO_GONE), _TWO_GONE, {}, {}, context, correctness_only=False,
        )
        return [f.rule_name for f in merged.findings]

    assert "weakened-test" not in rules("Refs #7")
    assert "weakened-test" in rules("No ticket.")
