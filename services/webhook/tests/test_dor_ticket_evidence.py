"""The `ticket-evidence` plan check: a PR that delivers a ticket quotes each
of its unticked boxes in `## Ticket evidence` with the proof, so the merge
can tick the ticket and close it."""

from __future__ import annotations

from personas.tpm.dor_checks import (
    IssueFacts,
    check_ticket_evidence,
    run_all,
    ticket_evidence_quotes,
)

TICKET = """## Acceptance criteria

- [ ] The parser keeps a box split
- [ ] The guard runs on the deployed runner
- [x] Already done

## Out of scope

- [ ] Exempt box
"""


def fetch(bodies):
    def _fetch(num):
        if num not in bodies:
            raise RuntimeError("404")
        return bodies[num]

    return _fetch


def pr(section, links="Refs #7"):
    return f"## Why\n\nx\n\n## Ticket evidence\n\n{section}\n\n## Dependencies\n\n{links}\n"


FULL = (
    "#7\n"
    "- [x] The parser keeps a box split\n"
    "  Evidence: test_split passed (`1 passed`)\n"
    "- [ ] The guard runs on the deployed runner\n"
    "  Proof: `gh run list --workflow guard.yml --limit 1`\n"
)


def test_every_open_box_quoted_with_evidence_or_proof_passes():
    r = check_ticket_evidence(pr(FULL), fetch_issue=fetch({7: TICKET}))
    assert r.passed and not r.skipped
    assert r.detail == "every open box of #[7] names its proof"


def test_a_missing_box_fails_and_names_it():
    section = "#7\n- [x] The parser keeps a box split\n  Evidence: test_split passed\n"
    r = check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "#7: The guard runs on the deployed runner (not quoted)" in r.detail
    assert "Exempt box" not in r.detail


def test_a_ticked_quote_without_evidence_fails():
    section = FULL.replace("  Evidence: test_split passed (`1 passed`)\n", "")
    r = check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "The parser keeps a box split (ticked with no Evidence line)" in r.detail


def test_an_unticked_quote_without_proof_fails():
    section = FULL.replace("  Proof: `gh run list --workflow guard.yml --limit 1`\n", "")
    r = check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "(unticked with no Proof line)" in r.detail


def test_a_reworded_quote_does_not_count():
    section = FULL.replace("The parser keeps a box split", "The parser keeps boxes")
    r = check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET}))
    assert not r.passed and "The parser keeps a box split (not quoted)" in r.detail


def test_whitespace_and_case_are_folded():
    section = FULL.replace("The parser keeps a box split", "the  PARSER keeps a box split")
    assert check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET})).passed


def test_quotes_before_any_ticket_line_belong_to_a_lone_ticket():
    section = FULL.replace("#7\n", "")
    assert check_ticket_evidence(pr(section), fetch_issue=fetch({7: TICKET})).passed


def test_part_of_links_are_not_required_to_quote():
    r = check_ticket_evidence(pr("", links="Part of #7"), fetch_issue=fetch({7: TICKET}))
    assert r.passed and r.detail.startswith("no ticket delivered")


def test_a_ticket_with_every_box_ticked_passes_with_no_section():
    body = "## Why\n\nx\n\nRefs #7\n"
    assert check_ticket_evidence(body, fetch_issue=fetch({7: "- [x] done\n"})).passed


def test_an_epic_is_skipped():
    facts = IssueFacts(number=7, title="Epic: big", body=TICKET, labels=(), sub_issue_count=3, parent_number=None)
    r = check_ticket_evidence(pr(""), fetch_issue_facts=lambda n: facts)
    assert r.passed


def test_a_fetch_failure_falls_open_and_is_marked_skipped():
    r = check_ticket_evidence(pr(FULL), fetch_issue=fetch({}))
    assert r.passed and r.skipped and "fetch failed for #[7]" in r.detail


def test_no_fetcher_falls_open_and_is_marked_skipped():
    r = check_ticket_evidence(pr(FULL))
    assert r.passed and r.skipped


def test_a_link_inside_a_code_span_delivers_nothing():
    body = "## Why\n\nquote `Refs #7` here\n"
    assert check_ticket_evidence(body, fetch_issue=fetch({7: TICKET})).detail.startswith("no ticket delivered")


def test_quotes_parse_ticket_lines_and_fields():
    q = ticket_evidence_quotes(pr(FULL + "\n### #8\n- [x] Other\n  Evidence: e\n"))
    assert q[7] == {"the parser keeps a box split": "evidence", "the guard runs on the deployed runner": "proof"}
    assert q[8] == {"other": "evidence"}


# --- closing links (#2302): a closing keyword claims the whole ticket ---------

DELIVERED = (
    "#7\n"
    "- [x] The parser keeps a box split\n"
    "  Evidence: test_split passed (`1 passed`)\n"
    "- [x] The guard runs on the deployed runner\n"
    "  Evidence: run 12 passed\n"
)


def test_a_closing_link_with_a_box_on_a_proof_line_fails_and_says_switch_to_refs():
    r = check_ticket_evidence(pr(FULL, links="Closes #7"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "#7: The guard runs on the deployed runner (only a Proof line)" in r.detail
    assert "The parser keeps a box split" not in r.detail
    assert "`Refs #7`" in r.detail


def test_the_same_body_with_refs_passes():
    assert check_ticket_evidence(pr(FULL, links="Refs #7"), fetch_issue=fetch({7: TICKET})).passed


def test_a_closing_link_with_an_unticked_box_names_it_and_says_switch_to_refs():
    section = FULL.replace("  Proof: `gh run list --workflow guard.yml --limit 1`\n", "")
    r = check_ticket_evidence(pr(section, links="Fixes #7"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "#7: The guard runs on the deployed runner (unticked with no Proof line)" in r.detail
    assert "`Refs #7`" in r.detail


def test_a_closing_link_with_an_unquoted_box_names_it_and_says_switch_to_refs():
    section = "#7\n- [x] The parser keeps a box split\n  Evidence: test_split passed\n"
    r = check_ticket_evidence(pr(section, links="Resolves #7"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "#7: The guard runs on the deployed runner (not quoted)" in r.detail
    assert "`Refs #7`" in r.detail


def test_a_closing_link_with_evidence_for_every_box_passes():
    r = check_ticket_evidence(pr(DELIVERED, links="Closes #7"), fetch_issue=fetch({7: TICKET}))
    assert r.passed and not r.skipped


def test_a_ticket_named_by_both_refs_and_a_closing_link_is_read_as_closing():
    r = check_ticket_evidence(pr(FULL, links="Refs #7\n\nCloses #7"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed and "(only a Proof line)" in r.detail


def test_a_refs_failure_does_not_mention_switching_links():
    r = check_ticket_evidence(pr("#7\n"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed and "`Refs #7`" not in r.detail


def test_a_closing_link_to_a_ticket_with_no_boxes_passes():
    r = check_ticket_evidence(pr("", links="Closes #7"), fetch_issue=fetch({7: "Prose only.\n"}))
    assert r.passed


def test_a_closing_link_folds_whitespace_in_the_quoted_box():
    spaced = "The  guard runs\ton the   deployed runner"
    delivered = DELIVERED.replace("The guard runs on the deployed runner", spaced)
    assert check_ticket_evidence(pr(delivered, links="Closes #7"), fetch_issue=fetch({7: TICKET})).passed
    on_proof = FULL.replace("The guard runs on the deployed runner", spaced)
    r = check_ticket_evidence(pr(on_proof, links="Closes #7"), fetch_issue=fetch({7: TICKET}))
    assert not r.passed
    assert "#7: The guard runs on the deployed runner (only a Proof line)" in r.detail


def test_a_closing_link_to_another_repository_is_named_as_unread_and_does_not_block():
    asked = []

    def fetch_local(num):
        asked.append(num)
        return TICKET

    link = "octo/widgets#7"  # leak-guard-allow: made-up cross-repo link, the input the check parses
    r = check_ticket_evidence(pr(FULL, links=f"Closes {link}"), fetch_issue=fetch_local)
    assert r.passed and r.skipped
    assert link in r.detail and "not read" in r.detail
    assert asked == [], "this repository's ticket of the same number is a different ticket"


def test_an_unread_cross_repository_link_does_not_hide_a_local_failure():
    link = "octo/widgets#9"  # leak-guard-allow: made-up cross-repo link, the input the check parses
    r = check_ticket_evidence(
        pr(FULL, links=f"Closes {link}\n\nCloses #7"), fetch_issue=fetch({7: TICKET}),
    )
    assert not r.passed and "#7: The guard runs on the deployed runner" in r.detail


def test_an_unread_cross_repository_link_beside_a_proven_ticket_is_still_named():
    link = "octo/widgets#9"  # leak-guard-allow: made-up cross-repo link, the input the check parses
    r = check_ticket_evidence(
        pr(DELIVERED, links=f"Closes {link}\n\nCloses #7"), fetch_issue=fetch({7: TICKET}),
    )
    assert r.passed and r.skipped and link in r.detail


def test_a_refs_link_to_another_repository_still_needs_nothing():
    link = "octo/widgets#7"  # leak-guard-allow: made-up cross-repo link, the input the check parses
    r = check_ticket_evidence(pr("", links=f"Refs {link}"), fetch_issue=fetch({7: TICKET}))
    assert r.passed and not r.skipped and r.detail.startswith("no ticket delivered")


def test_a_closing_link_to_an_unreadable_ticket_says_so_and_does_not_block():
    r = check_ticket_evidence(pr(FULL, links="Closes #7"), fetch_issue=fetch({}))
    assert r.passed and r.skipped and "fetch failed for #[7]" in r.detail


def test_two_closing_links_name_only_the_undelivered_ticket():
    second = "#8\n- [ ] The report lists retries\n  Proof: read the report after deploy\n"
    tickets = {7: TICKET, 8: "- [ ] The report lists retries\n"}
    r = check_ticket_evidence(
        pr(DELIVERED + "\n" + second, links="Closes #7\n\nCloses #8"), fetch_issue=fetch(tickets),
    )
    assert not r.passed
    assert "#8: The report lists retries (only a Proof line)" in r.detail and "`Refs #8`" in r.detail
    assert "#7" not in r.detail


def test_run_all_includes_the_rule():
    assert "ticket-evidence" in {r.name for r in run_all("")}
