"""Linked-issue guidance for criteria that require test evidence."""

from personas.code_reviewer.linked_issue import build_linked_issue_context


def test_header_distinguishes_existing_coverage_from_required_test_changes():
    block = build_linked_issue_context(
        "Refs #42",
        fetch_issue=lambda _: "## Acceptance criteria\n- The retry test fails on main.",
    )

    assert block is not None
    assert "fails on main/without the change" in block
    assert (
        "is `acceptance-criterion-unmet` when no added or changed test in the diff exercises it."
        in block
    )
    assert (
        "only when the PR body names no existing test for it and "
        "no added or changed test in the diff exercises it"
        in block
    )


def test_header_tells_elder_to_search_the_full_head_for_existing_coverage():
    # The false positive (#1964): the PR neither changes nor names the test,
    # but a test on its head already exercises the criterion.
    block = build_linked_issue_context(
        "Refs #42",
        fetch_issue=lambda _: "## Acceptance criteria\n- The queue retries (tests).",
    )

    assert block is not None
    assert (
        "Before raising `acceptance-criterion-unmet` for any criterion that asks "
        "for test evidence, search the full PR head, not only the diff, for an "
        "existing test that exercises the criterion: when one exists, do not "
        "raise the finding and cite the test's path and name when describing the "
        "coverage."
        in block
    )


def test_full_head_guidance_stays_in_the_conditional_linked_issue_block():
    # No linked issue with acceptance criteria: no block, so no guidance leaks
    # into the static review prompt.
    assert (
        build_linked_issue_context("No issue here", fetch_issue=lambda _: "") is None
    )
    block = build_linked_issue_context(
        "Refs #42",
        fetch_issue=lambda _: "## Acceptance criteria\n- The queue retries (tests).",
    )
    assert block is not None
    assert "search the full PR head" in block


def test_header_exempts_tested_criterion_when_pr_names_existing_test():
    block = build_linked_issue_context(
        "Refs #42\n\nExisting coverage: `tests/test_queue.py::test_retries`.",
        fetch_issue=lambda _: "## Acceptance criteria\n- The queue retries (tests).",
    )

    assert block is not None
    header, _, criteria = block.partition("\n#42 criterion 1 [open]: ")
    assert criteria == "The queue retries (tests)."
    assert "only says a behavior is tested ('(test)', '(tests)', or 'tests show')" in header
    assert (
        "when the PR body names an existing test for such a criterion, "
        "do not flag it as unmet."
        in header
    )
