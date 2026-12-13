"""#528: the /grug command parser - verbs, args, first-wins."""

from __future__ import annotations

from grug_commands import GrugCommand, parse_command


def test_parses_each_verb():
    assert parse_command("/grug recheck").verb == "recheck"
    assert parse_command("/grug improve").verb == "improve"
    assert parse_command("/grug test-gaps").verb == "test-gaps"
    assert parse_command("/grug test_gaps").verb == "test-gaps"  # underscore alias
    assert parse_command("/grug fix").verb == "fix"
    assert parse_command("/grug docstrings").verb == "docstrings"
    assert parse_command("/grug tests").verb == "tests"
    assert parse_command("/GRUG Fix").verb == "fix"


def test_ask_captures_arg():
    c = parse_command("/grug ask why does this rollback restore secrets?")
    assert c.verb == "ask" and c.arg == "why does this rollback restore secrets?"


def test_none_when_no_command():
    assert parse_command("just a normal comment") is None
    assert parse_command("/grug frobnicate") is None  # unknown verb
    assert parse_command("") is None


def test_command_on_its_own_line_in_longer_comment():
    body = "thanks!\n\n/grug improve\n\nplease and thank you"
    assert parse_command(body) == GrugCommand(verb="improve", arg="")


def test_case_insensitive():
    assert parse_command("/GRUG ASK foo").verb == "ask"


def test_first_command_wins():
    assert parse_command("/grug improve\n/grug recheck").verb == "improve"


def test_parses_resume_and_review_verbs():
    """grug#1188: the auto-pause note names both commands."""
    assert parse_command("/grug resume") == GrugCommand(verb="resume", arg="")
    assert parse_command("/grug review") == GrugCommand(verb="review", arg="")
    assert parse_command("/GRUG Resume").verb == "resume"


def test_review_is_a_whole_word():
    """`/grug reviewed it` is prose, not the review command."""
    assert parse_command("/grug reviewed it") is None


def test_learnings_list_and_delete_parse():
    c = parse_command("/grug learnings list")
    assert c.verb == "learnings" and c.arg == "list"
    c = parse_command("/grug learnings delete abc123456789")
    assert c.verb == "learnings" and c.arg == "delete abc123456789"
    c = parse_command("/GRUG LearNInGs DeLeTe deadbeef")
    assert c.verb == "learnings" and c.arg == "DeLeTe deadbeef"


def test_walkthrough_verb_parses():
    assert parse_command("/grug walkthrough").verb == "walkthrough"
    assert parse_command("/grug walkthrough").arg == ""
    assert parse_command("/GRUG WALKTHROUGH").verb == "walkthrough"
    assert parse_command("please\n/grug walkthrough\nthanks").verb == "walkthrough"


# --- #822: a free-form /grug <question> is an ask -------------------------

def test_freeform_question_parses_as_ask():
    c = parse_command("/grug why did you flag this?")
    assert c.verb == "ask" and c.arg == "why did you flag this?"
    c = parse_command("/grug is this actually a race")
    assert c.verb == "ask" and c.arg == "is this actually a race"


def test_freeform_single_word_question_mark_parses_as_ask():
    c = parse_command("/grug why?")
    assert c.verb == "ask" and c.arg == "why?"


def test_freeform_known_verb_still_wins():
    assert parse_command("/grug improve").verb == "improve"
    assert parse_command("/grug ask why").verb == "ask"
    assert parse_command("/grug ask why").arg == "why"


def test_freeform_single_nonsense_word_still_none():
    # One bare token is a typo'd verb, not a question - it must not spend
    # an LLM call (the pre-#822 unknown-verb behaviour).
    assert parse_command("/grug frobnicate") is None
    assert parse_command("/grug") is None


def test_freeform_imperative_is_not_a_question():
    # Imperatives are statements to the room, not questions to Grug.
    assert parse_command("/grug do the thing") is None
    assert parse_command("/grug tell the team this is fine") is None


def test_every_verb_names_a_persona_toggle():
    """grug#1624: the dispatcher gates each verb on its own persona, so a
    verb with no entry would have no gate. Every parsed verb maps to a
    persona whose `<persona>_enabled` flag the repo config carries."""
    from grug_commands import VERB_PERSONA, VERBS
    from adapters.pg_install_store import _DEFAULT_PERSONA_CONFIG

    assert set(VERB_PERSONA) == set(VERBS)
    for verb, persona in VERB_PERSONA.items():
        assert f"{persona}_enabled" in _DEFAULT_PERSONA_CONFIG, verb
    assert VERB_PERSONA["recheck"] == "tpm"
    assert VERB_PERSONA["improve"] == "code_reviewer"
    assert VERB_PERSONA["ask"] == "code_reviewer"


# --- docs/COMMANDS.md drift guard -----------------------------------------

_PERSONA_PRODUCT_NAMES = {
    "tpm": "Chief",
    "code_reviewer": "Elder",
    "walkthrough": "Teller",
}

_ALLOWED_APP_BOT_PHRASE = "allowed App bot"
_ACCEPT_REMOVAL_AUTH_PHRASES = ("admin", "trusted operator")


def _parse_markdown_section_table(markdown: str, heading: str) -> list[list[str]]:
    """Return data rows (list of stripped cell strings) from the first table under `heading`."""
    lines = markdown.splitlines()
    in_section = False
    table_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == heading:
            in_section = True
            continue
        if in_section:
            if stripped.startswith("## "):
                break
            if stripped.startswith("|") and stripped.endswith("|"):
                table_lines.append(stripped)
            elif table_lines:
                break
    if len(table_lines) < 3:
        return []
    rows: list[list[str]] = []
    for raw in table_lines[2:]:
        cells = [cell.strip() for cell in raw.strip("|").split("|")]
        rows.append(cells)
    return rows


def _check_commands_doc_drift(markdown: str) -> list[str]:
    """Compare `docs/COMMANDS.md` tables against `grug_commands` and `grug_command_labels`.

    Returns a list of human-readable drift messages (empty when in sync).
    """
    import re
    from grug_command_labels import _LABELS
    from grug_commands import BOT_RERUN_VERBS, VERB_PERSONA, VERBS, _CANON

    errors: list[str] = []

    cmd_rows = _parse_markdown_section_table(markdown, "## Slash commands")
    documented_verbs: dict[str, tuple[str, str, str]] = {}
    for row in cmd_rows:
        if len(row) < 4:
            continue
        m = re.search(r"`/grug\s+([a-z0-9-]+)\b", row[0])
        if not m:
            continue
        verb = m.group(1)
        documented_verbs[verb] = (row[1], row[2], row[3])

    missing_verbs = sorted(set(VERBS) - set(documented_verbs))
    extra_verbs = sorted(set(documented_verbs) - set(VERBS))
    if missing_verbs:
        errors.append(f"Missing verbs in docs/COMMANDS.md: {missing_verbs}")
    if extra_verbs:
        errors.append(f"Undocumented/stale verbs in docs/COMMANDS.md: {extra_verbs}")

    for alias, canonical in sorted(_CANON.items()):
        entry = documented_verbs.get(canonical)
        if not entry or f"/grug {alias}" not in entry[0]:
            errors.append(
                f"Missing alias `/grug {alias}` for `{canonical}` in docs/COMMANDS.md"
            )

    ask_entry = documented_verbs.get("ask")
    if not ask_entry or "/grug <question>" not in ask_entry[0]:
        errors.append("Missing free-form `/grug <question>` alias on `ask` in docs/COMMANDS.md")

    for verb, persona_key in sorted(VERB_PERSONA.items()):
        expected_persona = _PERSONA_PRODUCT_NAMES.get(persona_key)
        if expected_persona is None:
            errors.append(f"Unmapped persona key `{persona_key}` for verb `{verb}`")
            continue
        entry = documented_verbs.get(verb)
        if entry and entry[1] != expected_persona:
            errors.append(
                f"Persona mismatch for `{verb}`: docs has `{entry[1]}`, expected `{expected_persona}`"
            )

    documented_bot_verbs = {
        verb for verb, (_, _, who) in documented_verbs.items()
        if _ALLOWED_APP_BOT_PHRASE.lower() in who.lower()
    }
    if documented_bot_verbs != set(BOT_RERUN_VERBS):
        errors.append(
            f"Bot rerun verbs drift: docs has {sorted(documented_bot_verbs)}, "
            f"expected {sorted(BOT_RERUN_VERBS)}"
        )

    accept_removal_entry = documented_verbs.get("accept-removal")
    if accept_removal_entry:
        who_lower = accept_removal_entry[2].lower()
        missing_auth = [p for p in _ACCEPT_REMOVAL_AUTH_PHRASES if p not in who_lower]
        if missing_auth:
            errors.append(
                f"Authorization gate drift for `accept-removal`: missing {missing_auth} in `Who can run` cell"
            )

    label_rows = _parse_markdown_section_table(markdown, "## PR label triggers")
    documented_labels = {
        row[0].strip("`") for row in label_rows if row and row[0].strip("`")
    }
    expected_labels = {name for name, _, _ in _LABELS}
    if documented_labels != expected_labels:
        errors.append(
            f"PR trigger labels drift: docs has {sorted(documented_labels)}, "
            f"expected {sorted(expected_labels)}"
        )

    for raw_key in ("code_reviewer", "tpm"):
        if re.search(rf"\b{raw_key}\b", markdown):
            errors.append(
                f"Raw internal persona key `{raw_key}` must not appear in user-facing docs/COMMANDS.md"
            )

    return errors


def test_commands_doc_matches_runtime_definitions():
    """Pin `docs/COMMANDS.md` against `grug_commands.py` (`VERBS`, `_CANON`,
    `VERB_PERSONA`, `BOT_RERUN_VERBS`) and `grug_command_labels.py` (`_LABELS`)
    so command or trigger-label changes cannot ship without updating the docs."""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    doc_path = repo_root / "docs" / "COMMANDS.md"
    assert doc_path.is_file(), "docs/COMMANDS.md must exist"
    errors = _check_commands_doc_drift(doc_path.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_commands_doc_drift_detector_catches_missing_entries():
    """Verify the drift detector fails when a verb, persona gate, bot rerun
    verb, accept-removal auth gate, alias, or PR trigger label is dropped or
    altered in docs/COMMANDS.md."""
    from pathlib import Path
    from grug_commands import VERB_PERSONA

    repo_root = Path(__file__).resolve().parents[3]
    baseline = (repo_root / "docs" / "COMMANDS.md").read_text(encoding="utf-8")

    # Dropping a canonical verb row triggers missing-verb drift.
    no_tests = "\n".join(
        line for line in baseline.splitlines() if not line.startswith("| `/grug tests`")
    )
    assert any("Missing verbs" in e and "tests" in e for e in _check_commands_doc_drift(no_tests))

    # Changing a verb's persona triggers persona-mismatch drift.
    recheck_persona = _PERSONA_PRODUCT_NAMES[VERB_PERSONA["recheck"]]
    alt_persona = next(p for p in _PERSONA_PRODUCT_NAMES.values() if p != recheck_persona)
    wrong_persona = baseline.replace(
        f"| `/grug recheck` | — | {recheck_persona} |",
        f"| `/grug recheck` | — | {alt_persona} |",
    )
    assert wrong_persona != baseline
    assert any("Persona mismatch for `recheck`" in e for e in _check_commands_doc_drift(wrong_persona))

    # Dropping a bot-rerun permission triggers bot-rerun drift.
    no_bot_recheck = baseline.replace(
        f"| `/grug recheck` | — | {recheck_persona} | PR author, write+ collaborator, or {_ALLOWED_APP_BOT_PHRASE} |",
        f"| `/grug recheck` | — | {recheck_persona} | PR author or write+ collaborator |",
    )
    assert no_bot_recheck != baseline
    assert any("Bot rerun verbs drift" in e for e in _check_commands_doc_drift(no_bot_recheck))

    # Weakening the accept-removal authorization cell triggers auth-gate drift.
    weak_accept_removal_lines = []
    for line in baseline.splitlines():
        if line.startswith("| `/grug accept-removal"):
            parts = line.split("|")
            parts[4] = " PR author or write+ collaborator "
            line = "|".join(parts)
        weak_accept_removal_lines.append(line)
    weak_accept_removal = "\n".join(weak_accept_removal_lines)
    assert weak_accept_removal != baseline
    assert any(
        "Authorization gate drift for `accept-removal`" in e
        for e in _check_commands_doc_drift(weak_accept_removal)
    )

    # Dropping an underscore alias triggers alias drift.
    no_alias = baseline.replace("`/grug test_gaps`", "—")
    assert any("Missing alias `/grug test_gaps`" in e for e in _check_commands_doc_drift(no_alias))

    # Dropping a trigger label triggers PR-label drift.
    no_label = "\n".join(
        line for line in baseline.splitlines() if not line.startswith("| `grug:recheck`")
    )
    assert any("PR trigger labels drift" in e for e in _check_commands_doc_drift(no_label))

