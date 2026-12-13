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


def test_run_all_includes_the_rule():
    assert "ticket-evidence" in {r.name for r in run_all("")}
