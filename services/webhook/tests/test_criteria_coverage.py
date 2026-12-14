"""Tests for the deterministic criteria-coverage check (#1179).

Recorded shape: a lane PR titled "Free lane slots verify shipped tickets,
and the station applies the proof" added one helper, `verify_due`, that
nothing outside its own tests called, plus two unit tests. Its ticket had
three runtime criteria. Elder read the criteria, reported "clear", and the
PR merged having met none of them.

The check must:
- raise ONE high intent-mismatch naming every runtime criterion no hunk
  can satisfy, when every production change is an uncalled new function;
- raise a medium dead-code finding on each new function nothing calls,
  unless the PR body declares it an entry point;
- stay silent when the diff wires the new function into a caller;
- skip "Live:" criteria and criteria about tests or docs;
- fail open: a production file with no head text never yields an unmet
  criterion.
"""

from __future__ import annotations

from collections.abc import Sequence

from personas.code_reviewer.criteria_coverage import (
    LinkedCriterion,
    scan_criteria_coverage,
)
from personas.code_reviewer.diff_parser import DiffHunk

_TITLE = "Free lane slots verify shipped tickets, and the station applies the proof"
_BODY = "Closes #436\n\nAdds the verify-due check for shipped tickets."

_RUNTIME_CRITERIA = (
    LinkedCriterion(436, 1, "A free lane slot picks up a shipped ticket whose verify run is due"),
    LinkedCriterion(436, 2, "The station applies the proof a verify run returns to the ticket"),
    LinkedCriterion(436, 3, "A ticket whose verify run fails is reopened"),
)

_VERIFY_BASE = (
    '"""Verify runs for shipped tickets."""\n'
    "\n"
    "VERIFY_AFTER = 3600\n"
    "\n"
    "\n"
    "def shipped(ticket):\n"
    "    return ticket.shipped_at is not None\n"
)
_VERIFY_ADDED = [
    "",
    "",
    "def verify_due(ticket, now):",
    '    """True when a shipped ticket\'s verify run is due."""',
    "    return shipped(ticket) and now - ticket.shipped_at >= VERIFY_AFTER",
]
_VERIFY_HEAD = _VERIFY_BASE + "\n".join(_VERIFY_ADDED) + "\n"
# Line 10 of the head file is `def verify_due(`.
_VERIFY_DEF_LINE = 10

_TEST_ADDED = [
    "from station.verify import verify_due",
    "",
    "",
    "def test_due_after_an_hour():",
    "    assert verify_due(_ticket(shipped_at=0), now=3600)",
    "",
    "",
    "def test_not_due_before_an_hour():",
    "    assert not verify_due(_ticket(shipped_at=0), now=10)",
]

_LOOP_HEAD = (
    "from station.verify import verify_due\n"
    "\n"
    "\n"
    "def tick(slots, tickets, now):\n"
    "    for ticket in tickets:\n"
    "        if verify_due(ticket, now):\n"
    "            slots.dispatch_verify(ticket)\n"
)


def _hunk(
    path: str, start: int, added: Sequence[str], removed: Sequence[str] = (),
) -> DiffHunk:
    lines = [f"-{ln}" for ln in removed] + [f"+{ln}" for ln in added]
    return DiffHunk(
        file_path=path,
        new_start=start,
        new_lines=frozenset(range(start, start + len(added))),
        body=f"@@ -1 +{start},{len(added)} @@\n" + "\n".join(lines),
    )


def _helper_only_diff() -> tuple[tuple[DiffHunk, ...], dict[str, str]]:
    """The recorded shape: one uncalled helper plus its unit tests."""
    hunks = (
        _hunk("station/verify.py", 8, _VERIFY_ADDED),
        _hunk("tests/test_verify.py", 1, _TEST_ADDED),
    )
    contents = {
        "station/verify.py": _VERIFY_HEAD,
        "tests/test_verify.py": "\n".join(_TEST_ADDED) + "\n",
    }
    return hunks, contents


def _wired_diff() -> tuple[tuple[DiffHunk, ...], dict[str, str]]:
    """The same helper, plus a call from the existing `tick` loop."""
    hunks, contents = _helper_only_diff()
    loop_lines = _LOOP_HEAD.rstrip("\n").split("\n")
    hunks = hunks + (
        _hunk("station/loop.py", 1, loop_lines[:1]),
        _hunk("station/loop.py", 6, loop_lines[5:]),
    )
    return hunks, {**contents, "station/loop.py": _LOOP_HEAD}


def _by_rule(findings, rule):
    return [f for f in findings if f.rule_name == rule]


# --- the recorded shape -----------------------------------------------------


def test_uncalled_helper_with_runtime_criteria_is_a_high_intent_mismatch():
    hunks, contents = _helper_only_diff()
    findings = scan_criteria_coverage(
        hunks, contents, criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    mismatches = _by_rule(findings, "intent-mismatch")
    assert len(mismatches) == 1, findings
    finding = mismatches[0]
    assert finding.severity == "high"
    assert (finding.file, finding.line) == ("station/verify.py", _VERIFY_DEF_LINE)
    for criterion in _RUNTIME_CRITERIA:
        assert f"#436 criterion {criterion.number}" in finding.message
        assert criterion.text in finding.message
    assert "verify_due" in finding.message
    assert _TITLE in finding.message


def test_uncalled_helper_is_a_medium_dead_code_finding():
    hunks, contents = _helper_only_diff()
    findings = scan_criteria_coverage(
        hunks, contents, criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    dead = _by_rule(findings, "dead-code")
    assert len(dead) == 1, findings
    assert dead[0].severity == "medium"
    assert (dead[0].file, dead[0].line) == ("station/verify.py", _VERIFY_DEF_LINE)
    assert "verify_due" in dead[0].message
    # No criteria were linked, so nothing can be unmet.
    assert not _by_rule(findings, "intent-mismatch")


# --- a diff that meets its criteria ------------------------------------------


def test_wired_function_covering_each_non_live_criterion_is_clear():
    hunks, contents = _wired_diff()
    criteria = (
        LinkedCriterion(436, 1, "A free lane slot picks up a shipped ticket whose verify run is due"),
        LinkedCriterion(436, 2, "A test shows a due ticket is dispatched to a free slot"),
        LinkedCriterion(436, 3, "Live: the next shipped ticket gets a verify run within an hour"),
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch"), findings
    assert not _by_rule(findings, "dead-code"), findings


def test_helper_called_only_by_another_uncalled_helper_is_still_dead():
    hunks, contents = _helper_only_diff()
    added = ["", "", "def verify_batch(tickets, now):", "    return [t for t in tickets if verify_due(t, now)]"]
    head = _VERIFY_HEAD + "\n".join(added) + "\n"
    hunks = (_hunk("station/verify.py", 8, _VERIFY_ADDED + added),) + hunks[1:]
    findings = scan_criteria_coverage(
        hunks, {**contents, "station/verify.py": head},
        criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert len(_by_rule(findings, "intent-mismatch")) == 1
    dead = _by_rule(findings, "dead-code")
    # One marking for the call tree, on its root, naming the stranded helper.
    assert len(dead) == 1, findings
    assert dead[0].line == 15  # `def verify_batch(`
    assert dead[0].message.split("`")[1] == "verify_batch"
    assert "`verify_due`" in dead[0].message


def test_uncalled_root_and_its_private_helpers_are_one_marking():
    added = [
        "",
        "",
        "def publish_report(rows):",
        "    return _render(_group(_clean(rows)))",
        "",
        "",
        "def _clean(rows):",
        "    return [r for r in rows if r]",
        "",
        "",
        "def _group(rows):",
        "    return sorted(rows)",
        "",
        "",
        "def _render(rows):",
        "    return ', '.join(rows)",
    ]
    head = _VERIFY_BASE + "\n".join(added) + "\n"
    findings = scan_criteria_coverage(
        (_hunk("station/verify.py", 8, added),), {"station/verify.py": head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    dead = _by_rule(findings, "dead-code")
    assert len(dead) == 1, findings
    assert (dead[0].file, dead[0].line) == ("station/verify.py", 10)
    assert dead[0].message.split("`")[1] == "publish_report"
    assert "neither do the 3 new helpers it calls" in dead[0].message
    for helper in ("_clean", "_group", "_render"):
        assert f"`{helper}`" in dead[0].message


def test_mutually_recursive_uncalled_defs_still_get_a_marking():
    added = [
        "",
        "",
        "def ping(n):",
        "    return pong(n - 1) if n else 0",
        "",
        "",
        "def pong(n):",
        "    return ping(n - 1) if n else 1",
    ]
    head = _VERIFY_BASE + "\n".join(added) + "\n"
    findings = scan_criteria_coverage(
        (_hunk("station/verify.py", 8, added),), {"station/verify.py": head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    dead = _by_rule(findings, "dead-code")
    assert len(dead) == 1, findings
    assert dead[0].message.split("`")[1] == "ping"
    assert "`pong`" in dead[0].message


# --- exemptions --------------------------------------------------------------


def test_live_criteria_are_exempt_when_the_diff_changes_runtime():
    hunks, contents = _wired_diff()
    criteria = (LinkedCriterion(436, 1, "Live: a shipped ticket gets a verify run within an hour"),)
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


def test_live_criteria_are_unmet_when_nothing_in_the_diff_runs():
    # #1364: a deploy can make a Live: criterion true only if the diff
    # changes something that runs. An uncalled helper deploys nothing.
    hunks, contents = _helper_only_diff()
    criteria = (LinkedCriterion(436, 1, "Live: a shipped ticket gets a verify run within an hour"),)
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    mismatch = _by_rule(findings, "intent-mismatch")
    assert len(mismatch) == 1 and mismatch[0].severity == "high"
    assert "Live: a shipped ticket" in mismatch[0].message


def test_test_and_doc_criteria_can_be_met_without_runtime_hunks():
    hunks, contents = _helper_only_diff()
    criteria = (
        LinkedCriterion(436, 1, "A test shows verify_due is true after an hour"),
        LinkedCriterion(436, 2, "The README documents the verify window"),
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


def test_every_inflection_of_document_is_a_doc_criterion():
    # #1729: `document` and `documenting` fell through the doc vocabulary
    # while `documents`, `documented` and `documentation` passed.
    from personas.code_reviewer.criteria_coverage import _is_runtime_criterion

    for word in ("document", "documenting", "documents", "documented", "documentation"):
        assert not _is_runtime_criterion(f"Operators {word} the retry window"), word
    # Near misses stay outside the vocabulary.
    assert _is_runtime_criterion("The documenter retries the window")
    assert _is_runtime_criterion("The documental store retries the window")


def test_a_bare_document_verb_criterion_is_met_without_runtime_hunks():
    # #1729: the exact criterion that drew a high intent-mismatch on a
    # README-only change.
    from personas.code_reviewer.criteria_coverage import _is_runtime_criterion

    text = ("If no fixed upstream image exists, document the checked image "
            "version and Node version in the repository.")
    assert not _is_runtime_criterion(text)
    hunks, contents = _helper_only_diff()
    findings = scan_criteria_coverage(
        hunks, contents, criteria=(LinkedCriterion(436, 1, text),),
        pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


def test_doc_word_does_not_exempt_compound_runtime_criterion():
    # #1735: a doc word in one clause must not exempt a runtime clause
    # in the same criterion.
    from personas.code_reviewer.criteria_coverage import _is_runtime_criterion

    assert _is_runtime_criterion(
        "the handler documents its retries and returns 503 on a store fault"
    )
    assert _is_runtime_criterion(
        "the README documents the flag, and the handler returns 503 when it is unset"
    )
    for doc_only in (
        "README documents the new flag",
        "the changelog records the retirement",
        "document the checked image version in the repository",
    ):
        assert not _is_runtime_criterion(doc_only), doc_only


def test_a_criterion_naming_a_prose_path_is_met_without_runtime_hunks():
    # #1711: the doc exemption fired only on doc VOCABULARY (readme, docs,
    # guide), so a criterion naming a prose file whose path carries none of
    # those words was read as demanding runtime behavior, and a docs-only
    # change to a passive standard could never clear intent-mismatch.
    hunks, contents = _helper_only_diff()
    criteria = (
        LinkedCriterion(
            436, 1,
            "`skills/standard-example/SKILL.md` carries a section for the "
            "fleet-of-repositories direction, citing the tickets by number",
        ),
        LinkedCriterion(436, 2, "AGENTS.md states the rule for a public repo"),
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


def test_a_criterion_naming_a_code_path_still_demands_runtime():
    # The other direction of #1711: widening the doc exemption must not
    # excuse a criterion about code an uncalled helper cannot satisfy.
    hunks, contents = _helper_only_diff()
    criteria = (
        LinkedCriterion(
            436, 1,
            "`services/webhook/verify.py` picks up a shipped ticket whose "
            "verify run is due",
        ),
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    mismatch = _by_rule(findings, "intent-mismatch")
    assert len(mismatch) == 1 and mismatch[0].severity == "high"


def _docs_only_diff() -> tuple[tuple[DiffHunk, ...], dict[str, str]]:
    """A docs file plus its unit test: no production hunk at all."""
    hunks = (
        _hunk("AGENTS.md", 170, ["Write American English spelling."]),
        _hunk("tests/test_rule.py", 1, _TEST_ADDED),
    )
    contents = {
        "AGENTS.md": "Write American English spelling.\n",
        "tests/test_rule.py": "\n".join(_TEST_ADDED) + "\n",
    }
    return hunks, contents


def _intent_mismatches(text: str) -> int:
    hunks, contents = _docs_only_diff()
    findings = scan_criteria_coverage(
        hunks, contents,
        criteria=(LinkedCriterion(1724, 3, text),),
        pr_title=_TITLE, pr_body=_BODY,
    )
    return len(_by_rule(findings, "intent-mismatch"))


# One plain clause that only says something is left alone: a docs-only diff
# meets it by not touching the thing (#1726).
_PRESERVE_ONLY = (
    "The prompt module is not edited",
    "README.md is left untouched",
    "is not edited by this PR",
    "stays unchanged in this diff",
    "The Elder prompt module is not edited by this PR",
    "services/webhook/main.py stays unchanged in this diff",
    "The scoring table is left untouched",
    "The config schema is never modified by this change",
    "The scoring table must not change",
    "The scoring table must not be changed",
    "The prompt module never changes",
    "The prompt module never edits.",
)


def test_a_plain_preservation_criterion_is_met_by_leaving_the_thing_alone():
    # #1726: "X is not edited" / "stays unchanged" is met by the ABSENCE of a
    # hunk, so no hunk can "satisfy" it. It was read as runtime behavior, and a
    # docs-only change that promised not to touch a prompt module was blocked.
    for text in _PRESERVE_ONLY:
        assert _intent_mismatches(text) == 0, text



def test_a_preservation_criterion_does_not_excuse_a_positive_runtime_one():
    # The other direction of #1726: the exemption is per criterion. A
    # positive runtime criterion beside a preservation one is still unmet by
    # a docs-only diff, and the finding names only that one.
    hunks, contents = _docs_only_diff()
    criteria = (
        LinkedCriterion(1724, 3, "The prompt module is not edited"),
        LinkedCriterion(1724, 7, "A ticket whose verify run fails is reopened"),
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    mismatch = _by_rule(findings, "intent-mismatch")
    assert len(mismatch) == 1 and mismatch[0].severity == "high"
    assert "criterion 7" in mismatch[0].message
    assert "criterion 3" not in mismatch[0].message


# Runtime guards that use preservation words. Each says what the code must
# leave alone WHEN something happens, so only a runtime hunk can meet it (#1726).


# Anything but one plain preservation clause is checked (fail-safe, #1727).
# Each round of review found another runtime verb a word list missed, so the
# exemption admits only the plain shape and every other wording stays checked.
_STILL_CHECKED = (
    # Runtime guards with a trigger clause.
    "The record is never modified when the call fails",
    "The row must not be changed when validation fails",
    "The row must not change when validation fails",
    "The endpoint returns 404 and leaves the response unchanged",
    "The cache stays untouched if the upstream times out",
    "The stored token is not altered after a refused login",
    "The record is never modified by this PR when the call fails",
    "The scoring table must not change when a rule fails",
    # R1: an adjective is no predicate, a scope phrase excuses nothing.
    "handler.py returns 404 for an unchanged request in this PR",
    "handler.py returns 404 when the request is unchanged",
    "The filter drops an unmodified message in this diff",
    # R3 and R4: a relative subject or an earlier subordinate clause hides a
    # top-level runtime requirement.
    "The endpoint that handles requests returns 404 and leaves the response unchanged",
    "The endpoint which serves users fails the call and leaves the row unchanged",
    "The endpoint that handles requests when available returns 404 with the response unchanged",
    # The operator's matrix for the fail-safe rule.
    "The service that accepts uploads rejects files over 10 MB and leaves the quota unchanged",
    "The worker which sends emails writes the audit row and is not edited",
    "The gateway that rejects bad tokens sends a 401 and is not modified",
    "The handler that rejects bad input leaves the schema unchanged",
    # Declined R2 and R5: a relative subject is checked even when the
    # sentence only preserves a module; a false finding is the cheap mistake.
    "The module that formats prompts when a request arrives is not edited",
    "The module that handles requests is not edited",
    "The module that returns responses and handles requests is not edited",
    "The module that handles requests and returns responses is not edited",
    # More than one clause, or a qualifier after the predicate.
    "The prompt module is not edited, so the baseline hash stays the same",
    "The webhook response is unchanged for existing callers",
)


def test_anything_but_one_plain_preservation_clause_is_still_checked():
    for text in _STILL_CHECKED:
        assert _intent_mismatches(text) == 1, text



# A participle in the subject states runtime behavior ("the module serving
# requests"), and a long subject is no plain noun phrase. The subject bar is
# structural, not a verb list: any -ing word outside a short noun allowlist,
# an infinitive "to", or more than six words makes the criterion checked
# (Elder review 5874151160 on #1727).
_PARTICIPLE_SUBJECTS = (
    "The module serving requests is not edited",
    "The module handling uploads is not edited",
    "The worker running jobs stays unchanged",
    "The job processing refunds must not change",
    "The module to serve requests is not edited",
    "The shared helper module for every webhook request path is not edited",
)
_PLAIN_SUBJECTS = (
    "The prompt module is not edited",
    "README.md is left untouched",
    "The schema file is not modified",
    "The scoring table is left untouched",
    "The logging config is not edited",
)


def test_a_subject_with_a_participle_or_a_clause_is_still_checked():
    for text in _PARTICIPLE_SUBJECTS:
        assert _intent_mismatches(text) == 1, text
    for text in _PLAIN_SUBJECTS:
        assert _intent_mismatches(text) == 0, text


def test_a_live_criterion_about_unchanged_state_is_still_checked():
    # A `Live:` criterion keeps its handling: with nothing in the diff that
    # runs, no deploy can make it true, preservation wording or not.
    hunks, contents = _docs_only_diff()
    criteria = (LinkedCriterion(1724, 8, "Live: the host config is unchanged after deploy"),)
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert len(_by_rule(findings, "intent-mismatch")) == 1


def test_declared_entry_point_is_not_dead_and_counts_as_runtime():
    hunks, contents = _helper_only_diff()
    body = _BODY + "\n\n`verify_due` is an exported API for the station plugin."
    findings = scan_criteria_coverage(
        hunks, contents, criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=body,
    )
    assert findings == ()


def test_decorated_and_dunder_defs_are_not_dead():
    added = [
        "",
        "",
        "@app.route('/verify')",
        "def verify_route():",
        "    return 'ok'",
        "",
        "",
        "class Proof:",
        "    def __init__(self, data):",
        "        self.data = data",
    ]
    head = _VERIFY_BASE + "\n".join(added) + "\n"
    findings = scan_criteria_coverage(
        (_hunk("station/verify.py", 8, added),), {"station/verify.py": head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "dead-code"), findings


def test_alembic_revision_hooks_are_not_dead():
    head = (
        '"""add verify table"""\n'
        "from alembic import op\n"
        "\n"
        "revision = '0042'\n"
        "down_revision = '0041'\n"
        "\n"
        "\n"
        "def upgrade():\n"
        "    op.create_table('verify')\n"
        "\n"
        "\n"
        "def downgrade():\n"
        "    op.drop_table('verify')\n"
    )
    path = "migrations/versions/0042_verify.py"
    findings = scan_criteria_coverage(
        (_hunk(path, 1, head.rstrip("\n").split("\n")),), {path: head},
        criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert findings == ()


def test_upgrade_outside_an_alembic_revision_is_still_dead():
    added = ["", "", "def upgrade(ticket):", "    return ticket"]
    head = _VERIFY_BASE + "\n".join(added) + "\n"
    findings = scan_criteria_coverage(
        (_hunk("station/verify.py", 8, added),), {"station/verify.py": head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert len(_by_rule(findings, "dead-code")) == 1, findings


def test_override_on_a_subclass_is_not_dead():
    # urllib calls `redirect_request` by dispatch through the base class,
    # so no caller names it.
    head = (
        "import urllib.request\n"
        "\n"
        "\n"
        "class _NoRedirects(urllib.request.HTTPRedirectHandler):\n"
        "    def redirect_request(self, req, fp, code, msg, headers, newurl):\n"
        "        return None\n"
        "\n"
        "\n"
        "OPENER = urllib.request.build_opener(_NoRedirects)\n"
    )
    path = "station/http.py"
    findings = scan_criteria_coverage(
        (_hunk(path, 1, head.rstrip("\n").split("\n")),), {path: head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "dead-code"), findings


def test_method_of_a_baseless_class_is_still_dead():
    added = ["", "", "class Proof(object):", "    def check(self):", "        return True"]
    head = _VERIFY_BASE + "\n".join(added) + "\n"
    findings = scan_criteria_coverage(
        (_hunk("station/verify.py", 8, added),), {"station/verify.py": head},
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert [f.message.split("`")[1] for f in _by_rule(findings, "dead-code")] == ["check"]


def test_defs_in_test_files_are_ignored():
    _, contents = _helper_only_diff()
    findings = scan_criteria_coverage(
        (_hunk("tests/test_verify.py", 1, _TEST_ADDED),), contents,
        criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert findings == ()


# --- fail-open ---------------------------------------------------------------


def test_missing_head_text_never_yields_an_unmet_criterion():
    hunks, contents = _helper_only_diff()
    del contents["station/verify.py"]
    findings = scan_criteria_coverage(
        hunks, contents, criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert findings == ()


def test_unparseable_head_text_never_yields_an_unmet_criterion():
    hunks, contents = _helper_only_diff()
    contents["station/verify.py"] = "def verify_due(:\n"
    findings = scan_criteria_coverage(
        hunks, contents, criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert findings == ()


def test_removed_production_lines_count_as_runtime_change():
    hunks, contents = _helper_only_diff()
    removal = _hunk("station/loop.py", 3, [], removed=["    legacy_verify(ticket)"])
    findings = scan_criteria_coverage(
        hunks + (removal,), contents,
        criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


def test_an_edited_signature_is_not_a_new_def():
    # #2142: a private pull request (head 2104fcb) changed only the return
    # annotation of an existing payload function, whose caller lives in a
    # file the diff does not touch. The re-added `def` line made it "new".
    head = (
        "def member_payload(wanted: str, where: str) -> dict | None:\n"
        '    """The frame for one member, or None outside the closed set."""\n'
        "    if wanted not in MEMBERS:\n"
        "        return None\n"
        "    return {'name': wanted, 'where': where}\n"
    )
    edit = _hunk(
        "server/members.py", 1,
        ["def member_payload(wanted: str, where: str) -> dict | None:"],
        removed=["def member_payload(wanted: str, where: str) -> dict:"],
    )
    findings = scan_criteria_coverage(
        (edit,), {"server/members.py": head},
        criteria=_RUNTIME_CRITERIA, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "dead-code"), findings
    assert not _by_rule(findings, "intent-mismatch"), findings


def test_a_new_def_beside_a_removed_one_of_another_name_is_still_dead():
    hunks, contents = _helper_only_diff()
    rename = _hunk("station/verify.py", 8, _VERIFY_ADDED, removed=["def verify_old(ticket):"])
    findings = scan_criteria_coverage(
        (rename,) + hunks[1:], contents, criteria=(), pr_title=_TITLE, pr_body=_BODY,
    )
    assert [f.line for f in _by_rule(findings, "dead-code")] == [_VERIFY_DEF_LINE]


# --- dispatch merge ------------------------------------------------------------


def _evaluation(findings=()):
    from personas.code_reviewer.persona import CodeReviewEvaluation

    return CodeReviewEvaluation(
        findings=tuple(findings), conclusion="success",
        dropped_hallucinations=0, degraded_reason=None,
    )


def _pr_context(body: str) -> dict:
    from personas.code_reviewer.linked_issue import render_linked_issue_block

    block = render_linked_issue_block(
        {436: [("open", c.text) for c in _RUNTIME_CRITERIA]},
    )
    return {"title": _TITLE, "body": body, "linked_issue_context": block}


def _merge(evaluation, hunks, contents, body, *, correctness_only=False):
    from personas.code_reviewer import dispatch

    return dispatch._merge_lane_work(
        evaluation, hunks, "", contents, {}, _pr_context(body),
        correctness_only=correctness_only,
    )


def test_dispatch_merges_a_high_mismatch_for_a_closed_issue():
    hunks, contents = _helper_only_diff()
    merged = _merge(_evaluation(), hunks, contents, _BODY)
    assert [f.rule_name for f in merged.findings] == ["dead-code", "intent-mismatch"]
    assert merged.conclusion == "failure"


def test_dispatch_ignores_criteria_of_issues_the_pr_only_refs():
    hunks, contents = _helper_only_diff()
    merged = _merge(_evaluation(), hunks, contents, "Refs #436")
    assert [f.rule_name for f in merged.findings] == ["dead-code"]


def test_dispatch_checks_a_lane_pr_against_the_ticket_it_refs():
    # #1364: a lane PR links its ticket with Refs, and the station closes
    # that ticket when the PR merges, so its criteria are this PR's to meet.
    hunks, contents = _helper_only_diff()
    body = "Refs #436\n\n---\nLoom ticket example.repo-436, lane codex, model m.\nRefs owner/repo#436"  # leak-guard-allow: placeholder repo
    merged = _merge(_evaluation(), hunks, contents, body)
    assert [f.rule_name for f in merged.findings] == ["dead-code", "intent-mismatch"]
    assert merged.conclusion == "failure"


def test_dispatch_correctness_scope_drops_dead_code_and_llm_rows_win():
    from personas.code_reviewer.persona import Finding

    hunks, contents = _helper_only_diff()
    llm = Finding(
        file="station/verify.py", line=_VERIFY_DEF_LINE, severity="high",
        rule_name="intent-mismatch", message="model row", suggestion=None,
    )
    merged = _merge(_evaluation([llm]), hunks, contents, _BODY, correctness_only=True)
    assert merged.findings == (llm,)


def test_criteria_about_the_pull_request_itself_need_no_hunk():
    # A ticket to land or supersede an older pull request: the review
    # process meets these, a docs-only diff is fine.
    criteria = (
        LinkedCriterion(436, 1, "The change reaches the default branch through a pull request"),
        LinkedCriterion(436, 2, "The new pull request's checks pass and every review thread is answered"),
    )
    hunks = (_hunk("skills/verify/SKILL.md", 1, ["# Verify", "Check before you claim."]),)
    findings = scan_criteria_coverage(
        hunks, {}, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    assert not _by_rule(findings, "intent-mismatch")


# grug#1752: an if/else pair over one fact, verbatim from the recorded
# ticket. Exactly one branch can be delivered; the other's antecedent is
# false, so no diff can satisfy it.
_IF_ELSE_PAIR = (
    "Check the current upstream Scrypted image for Node >= 22.23.4.",
    "If a fixed upstream image exists, update Scrypted to use it.",
    "If no fixed upstream image exists, document the checked image version "
    "and Node version in the repository.",
)


def _pair_mismatches(texts: Sequence[str]) -> int:
    hunks, contents = _docs_only_diff()
    criteria = tuple(LinkedCriterion(6149, n, t) for n, t in enumerate(texts, 1))
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    return len(_by_rule(findings, "intent-mismatch"))


def test_a_docs_diff_delivering_the_else_branch_exempts_the_if_branch():
    assert _pair_mismatches(_IF_ELSE_PAIR[1:]) == 0
    # The unconditional check criterion stays as it was on its own.
    assert _pair_mismatches(_IF_ELSE_PAIR) == _intent_mismatches(_IF_ELSE_PAIR[0])


def test_the_pair_is_matched_whichever_branch_is_negated():
    swapped = (
        "If no fixed upstream image exists, update Scrypted to pin the patched base.",
        "If a fixed upstream image exists, document the image version in the repository.",
    )
    assert _pair_mismatches(swapped) == 0
    assert _pair_mismatches(tuple(reversed(swapped))) == 0
    assert _pair_mismatches(tuple(reversed(_IF_ELSE_PAIR[1:]))) == 0


def test_an_unpaired_conditional_is_still_a_runtime_criterion():
    alone = "If the cache is enabled, the handler returns 304 on a repeat read."
    assert _pair_mismatches((alone,)) == 1
    unrelated = (
        alone,
        "If no fixed upstream image exists, document the checked image version "
        "in the repository.",
    )
    assert _pair_mismatches(unrelated) == 1


def test_a_pair_whose_branches_both_need_runtime_is_still_unmet():
    both_runtime = (
        "If the cache is enabled, the handler returns 304 on a repeat read.",
        "If the cache is not enabled, the handler returns 200 on a repeat read.",
    )
    assert _pair_mismatches(both_runtime) == 1


# #2125: criteria that prescribe the docs-and-test or test-only diff itself.
# The wording below is the scrubbed shape from the ticket: no file path is
# repeated in the first criterion, and the fixture criterion expressly
# forbids the runtime hunk the old check demanded.
_DOCS_AND_TEST_CRITERION = (
    "Both files state the rest of the shape Chief counts: a Why section "
    "of at least 5 words, a Size line, a non-empty Out of scope, a "
    "plain-text ticket link, and a closing keyword only when every box "
    "is already ticked."
)
_TEST_ONLY_CRITERION = (
    "The fixture still pins the scripted-event skip and its stored "
    "reason, with no runtime code change."
)


def _docs_and_test_diff() -> tuple[tuple[DiffHunk, ...], dict[str, str]]:
    line = "State a Why section, a Size line, and a non-empty Out of scope."
    test = [
        "from pathlib import Path",
        "",
        "def test_both_briefs_state_the_shape():",
        "    for name in ('brief-a.md', 'brief-b.md'):",
        "        assert 'Size line' in Path(name).read_text()",
    ]
    hunks = (
        _hunk("briefs/brief-a.md", 3, [line]),
        _hunk("briefs/brief-b.md", 3, [line]),
        _hunk("tests/test_briefs.py", 1, test),
    )
    contents = {
        "briefs/brief-a.md": line + "\n",
        "briefs/brief-b.md": line + "\n",
        "tests/test_briefs.py": "\n".join(test) + "\n",
    }
    return hunks, contents


def _test_only_diff() -> tuple[tuple[DiffHunk, ...], dict[str, str]]:
    test = [
        "def test_scripted_event_is_skipped():",
        "    assert result.reason == 'scripted event'",
    ]
    return (
        (_hunk("tests/test_events.py", 1, test),),
        {"tests/test_events.py": "\n".join(test) + "\n"},
    )


def _mismatches(diff, texts):
    hunks, contents = diff
    criteria = tuple(
        LinkedCriterion(2125, n, t) for n, t in enumerate(texts, 1)
    )
    findings = scan_criteria_coverage(
        hunks, contents, criteria=criteria, pr_title=_TITLE, pr_body=_BODY,
    )
    return _by_rule(findings, "intent-mismatch")


def test_both_files_state_criterion_is_met_by_two_markdown_hunks_and_a_test():
    assert not _mismatches(_docs_and_test_diff(), (_DOCS_AND_TEST_CRITERION,))


def test_fixture_pins_criterion_with_no_runtime_change_is_met_by_one_test_file():
    assert not _mismatches(_test_only_diff(), (_TEST_ONLY_CRITERION,))


def test_plain_runtime_criterion_met_only_by_docs_or_tests_still_mismatches():
    text = "The handler rejects requests over the limit."
    for diff in (_docs_and_test_diff(), _test_only_diff()):
        mismatch = _mismatches(diff, (text,))
        assert len(mismatch) == 1 and mismatch[0].severity == "high", text


def test_stated_text_does_not_exempt_a_compound_runtime_criterion():
    # A bare brief or files-state subject excuses only the stated text:
    # a rejection or a return in another clause still needs code.
    for text in (
        "The briefs state the limit and the handler rejects requests over it.",
        "Both files state the flag, and the handler returns 503 when it is unset.",
        "The handler reads the brief and rejects requests over the limit.",
    ):
        mismatch = _mismatches(_docs_and_test_diff(), (text,))
        assert len(mismatch) == 1 and mismatch[0].severity == "high", text


def test_fixture_word_and_no_change_scope_do_not_exempt_runtime_work():
    for text in (
        ("The fixture still pins the skip and the handler rejects "
         "oversized requests, with no runtime code change."),
        "The handler rejects oversized requests, with no runtime code change.",
        ("The fixture pins the skip; the handler returns the stored "
         "reason, with no runtime code change."),
    ):
        mismatch = _mismatches(_test_only_diff(), (text,))
        assert len(mismatch) == 1 and mismatch[0].severity == "high", text


def test_test_only_criterion_does_not_exempt_a_separate_runtime_criterion():
    mismatch = _mismatches(
        _test_only_diff(),
        (_TEST_ONLY_CRITERION, "The handler rejects requests over the limit."),
    )
    assert len(mismatch) == 1 and mismatch[0].severity == "high"
    assert "criterion 2" in mismatch[0].message
    assert "criterion 1" not in mismatch[0].message

# grug#2156: the recorded shape. A skill-file change whose ticket asked for
# a rule that cites two measured examples. The criterion carries no doc
# vocabulary word, so it read as runtime behavior and the docs-only diff
# drew a high intent-mismatch though its table cites the reference.
_CITE_TITLE = "standard-testing: a test never waits on wall-clock time"
_CITE_CRITERION = (
    "The rule cites #4242 and the follow-up PR as the measured examples."
)


def _skill_diff(table_row: str) -> tuple[DiffHunk, ...]:
    return (
        _hunk("skills/standard-testing/SKILL.md", 3, [
            "description: Use when a suite or CI check is slow.",
            "| Shape | Fix | Measured |",
            table_row,
        ]),
    )


def _cite_mismatches(text: str, table_row: str) -> int:
    findings = scan_criteria_coverage(
        _skill_diff(table_row), {},
        criteria=(LinkedCriterion(1178, 3, text),),
        pr_title=_CITE_TITLE, pr_body="Refs #1178",
    )
    return len(_by_rule(findings, "intent-mismatch"))


_CITED_ROW = "| server stop | close at once | #4242 (160s to 24s), #4250 |"


def test_a_citation_criterion_a_doc_line_carries_needs_no_runtime_hunk():
    assert _cite_mismatches(_CITE_CRITERION, _CITED_ROW) == 0


def test_a_citation_criterion_whose_reference_no_doc_line_adds_is_flagged():
    # A nearby number is not the reference: #42420 is not #4242.
    row = "| server stop | close at once | #42420, #4250 |"
    assert _cite_mismatches(_CITE_CRITERION, row) == 1


def test_a_citation_only_in_a_test_file_does_not_meet_the_criterion():
    hunks = _skill_diff("| server stop | close at once | none |") + (
        _hunk("tests/test_rule.py", 1, ["# measured in #4242"]),
    )
    findings = scan_criteria_coverage(
        hunks, {}, criteria=(LinkedCriterion(1178, 3, _CITE_CRITERION),),
        pr_title=_CITE_TITLE, pr_body="Refs #1178",
    )
    assert len(_by_rule(findings, "intent-mismatch")) == 1


def test_a_citation_criterion_with_a_runtime_clause_stays_checked():
    text = "The handler returns 503 and the log line cites #4242"
    assert _cite_mismatches(text, _CITED_ROW) == 1


def test_a_criterion_naming_a_reference_without_a_citation_verb_stays_checked():
    text = "The station closes the stale lease from #4242 on restart"
    assert _cite_mismatches(text, _CITED_ROW) == 1


def test_single_clause_stated_text_naming_a_runtime_verb_is_doc_only():
    """Pins the intended verdict (2125): the briefs say a demand, so the
    briefs' text is the deliverable and docs meet it. The same demand
    without the stated-text subject still mismatches."""
    text = "The briefs say the handler rejects requests over the limit."
    assert not _mismatches(_docs_and_test_diff(), (text,))
    bare = "The handler rejects requests over the limit."
    assert len(_mismatches(_docs_and_test_diff(), (bare,))) == 1


_FIXTURE_OUTPUT = (
    "A fixture using the example input returns two selected fields "
    "and ignores whitespace, punctuation and comments."
)
_SUITE_REPORT = "Run the entire parser suite against the unchanged sample and record the passing result."


def test_fixture_output_and_suite_report_can_be_met_by_test_code():
    assert not _mismatches(_test_only_diff(), (_FIXTURE_OUTPUT, _SUITE_REPORT))


def test_verification_steps_leave_other_runtime_criteria_in_scope():
    runtime = "The handler rejects missing fields."
    finding, = _mismatches(_test_only_diff(), (_FIXTURE_OUTPUT, _SUITE_REPORT, runtime))
    assert finding.severity == "high"
    assert "criterion 3" in finding.message
    assert "criterion 1" not in finding.message and "criterion 2" not in finding.message


def test_verification_needs_test_code_and_cannot_exempt_a_runtime_clause():
    for text in (_FIXTURE_OUTPUT, _SUITE_REPORT):
        for path in ("GUIDE.md", "tests/test_parser.py"):
            prose = ((_hunk(path, 1, ["# Example"]),), {path: "# Example\n"})
            finding, = _mismatches(prose, (text,))
            assert finding.severity == "high"
        for suffix in (" and the handler rejects missing fields.", "; enable the handler."):
            finding, = _mismatches(_test_only_diff(), (text.rstrip(".") + suffix,))
            assert finding.severity == "high"


def test_suite_verification_cannot_exempt_live_state():
    text = "Run the parser suite against servers in production and record the passing result."
    finding, = _mismatches(_test_only_diff(), (text,))
    assert finding.severity == "high"


def test_verification_requires_an_added_assertion_inside_a_test():
    for path, lines in (
        ("tests/README.md", ["assert result"]),
        ("tests/test_parser.py", ['"""Example', 'assert result', '"""']),
        ("tests/test_parser.py", ["def helper():", "    assert result"]),
        ("tests/test_parser.py", ["def test_parser():", "    pass"]),
    ):
        diff = ((_hunk(path, 1, lines),), {path: "\n".join(lines) + "\n"})
        finding, = _mismatches(diff, (_FIXTURE_OUTPUT,))
        assert finding.severity == "high"


def test_assertion_added_to_existing_method_counts_only_on_the_changed_line():
    path = "tests/test_parser.py"
    assertion = "        self.assertEqual(result, expected)"
    lines = ["class TestParser:", "    def test_example(self):", assertion, "        # Example"]
    head = {path: "\n".join(lines) + "\n"}
    assert not _mismatches(((_hunk(path, 3, [assertion]),), head), (_FIXTURE_OUTPUT,))
    assert _mismatches(((_hunk(path, 4, [lines[-1]]),), head), (_FIXTURE_OUTPUT,))
