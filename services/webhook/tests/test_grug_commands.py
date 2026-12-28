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


def _normalize_ws(text: str) -> str:
    """Collapse runs of whitespace to single spaces for wrap-insensitive matching."""
    return " ".join(text.split()).lower()


def _check_command_behavior_contracts(
    markdown: str, verb_descriptions: dict[str, str],
) -> list[str]:
    """Verify key runtime command contracts stay documented in `docs/COMMANDS.md`."""
    errors: list[str] = []
    md_norm = _normalize_ws(markdown)

    row_contracts: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
        (
            "improve",
            (
                "unchanged approved head",
                "unchanged title and description",
                "unchanged review-thread state",
                "no open carried threads",
                "immediate +1",
                "no eyes reaction",
                "no `grug:reviewing` label",
                "no queued review",
            ),
            (),
        ),
        (
            "ask",
            (
                "inline review threads",
                "thread replies",
                "new inline thread roots",
                "diff-hunk",
                "private repositories",
                "tired-rock",
                "-1",
            ),
            (),
        ),
        (
            "learnings",
            ("private repositories", "not classified", "store no learning", "confused"),
            (),
        ),
        (
            "walkthrough",
            (
                "private repositories",
                "file-stats-only",
                "heuristic effort",
                "no ai summary",
                "per-file blurbs",
            ),
            (),
        ),
        ("docstrings", (".py", "eyes", "+1", "-1"), ()),
        ("fix", ("eyes", "+1", "-1"), ()),
        ("tests", ("eyes", "+1", "-1"), ()),
        ("test-gaps", ("get_smasher_enabled()", "get_smasher_network_policy_enforced()", "-1", "no check run"), ()),
        ("resume", ("acknowledgment reply comment", "+1", "-1"), ("the eyes reaction flips",)),
        ("review", ("acknowledgment reply comment", "+1", "-1"), ("the eyes reaction flips",)),
    )
    for verb, required, forbidden in row_contracts:
        desc = _normalize_ws(verb_descriptions.get(verb, ""))
        missing = [p for p in required if p.lower() not in desc]
        if missing:
            errors.append(f"Contract drift for `{verb}` row in docs/COMMANDS.md: missing {missing}")
        present_bad = [p for p in forbidden if p.lower() in desc]
        if present_bad:
            errors.append(f"Contract drift for `{verb}` row in docs/COMMANDS.md: stale phrase {present_bad}")

    doc_contracts: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("inline ask disabled no_op", ("inline review-thread", "no_op", "elder is disabled")),
        ("manual grug:walkthrough timing", ("queues a teller walkthrough immediately", "next push or reopen", "labeled")),
        (
            "grug:improve label fast-path",
            (
                "grug:improve",
                "skips queueing",
                "grug:reviewing",
                "unchanged approved head",
                "removing `grug:improve`",
                "no comment reactions",
            ),
        ),
        (
            "ADR-0030 private-repository behavior",
            (
                "adr-0030",
                "0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md",
                "unknown visibility",
                "engine:private",
                "self-hosted models only",
                "no cloud model behind them",
            ),
        ),
    )
    for label, required in doc_contracts:
        missing = [p for p in required if p.lower() not in md_norm]
        if missing:
            errors.append(f"Contract drift for {label} in docs/COMMANDS.md: missing {missing}")

    return errors


def _check_readme_walkthrough_timing(readme: str) -> list[str]:
    """Verify `README.md` documents manual `grug:walkthrough` next-push/reopen timing."""
    norm = _normalize_ws(readme)
    required = ("/grug walkthrough", "grug:walkthrough", "immediately", "next push or reopen")
    missing = [p for p in required if p.lower() not in norm]
    if missing:
        return [f"README.md Teller walkthrough timing drift: missing {missing}"]
    return []


def _check_phrase_contracts(
    doc_text: str,
    doc_label: str,
    contracts: tuple[tuple[str, tuple[str, ...]], ...],
) -> list[str]:
    """Check that normalized `doc_text` contains every required phrase for each contract."""
    norm = _normalize_ws(doc_text)
    errors: list[str] = []
    for label, required in contracts:
        missing = [p for p in required if p.lower() not in norm]
        if missing:
            errors.append(f"Contract drift for {label} in {doc_label}: missing {missing}")
    return errors


def _check_readme_private_repo_contracts(readme: str) -> list[str]:
    """Verify `README.md` retains ADR-0030 private-repo limits for Guard, Teller, and /grug ask."""
    contracts: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "Guard private-repo CVE skip",
            ("adr-0030", "skips dependency cve lookups", "unchecked dependencies", "guard check summary"),
        ),
        (
            "Teller private-repo fallback",
            ("file-stats-only", "without an ai summary", "per-file blurbs"),
        ),
        (
            "/grug ask private-repo answer",
            ("on private repositories (adr-0030) a self-hosted model answers", "tired-rock", "-1 reaction"),
        ),
    )
    return _check_phrase_contracts(readme, "README.md", contracts)


def _check_readme_improve_idempotency_contracts(readme: str) -> list[str]:
    """Verify `README.md` retains `/grug improve` pre-enqueue idempotency fast-path wording."""
    contracts: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "/grug improve pre-enqueue fast-path",
            (
                "unchanged approved head",
                "unchanged title and description",
                "unchanged review-thread state",
                "no open carried threads",
                "posts `+1` directly",
                "without queueing",
                "adding an `eyes` reaction",
                "`eyes` reaction flips to `+1`",
                "`-1`",
            ),
        ),
    )
    return _check_phrase_contracts(readme, "README.md", contracts)


def _check_troubleshooting_improve_idempotency_contracts(
    doc: str, *, max_digest_threads: int,
) -> list[str]:
    """Verify `docs/TROUBLESHOOTING.md` distinguishes queued `/grug improve` from the
    idle pre-enqueue fast-path and lists its fallback conditions."""
    contracts: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "/grug improve fast-path vs queued reactions",
            (
                "immediate `+1`",
                "no `eyes` reaction",
                "no `grug:reviewing` label",
                "no queued review",
                "swaps `eyes` for `+1`",
            ),
        ),
        (
            "/grug improve fast-path fallback conditions",
            (
                "active elder review",
                "new commit",
                "edited title or description",
                "withdrawn approval",
                "thread reply",
                "thread resolution",
                "new thread",
                "max_digest_threads",
                f"({max_digest_threads})",
                "missing stored digest",
                "api read failure",
                "falls back to queueing",
            ),
        ),
    )
    return _check_phrase_contracts(doc, "docs/TROUBLESHOOTING.md", contracts)


def _check_troubleshooting_private_repo_contracts(
    doc: str, *, tired_msg: str, unjudged_reaction: str,
) -> list[str]:
    """Verify `docs/TROUBLESHOOTING.md` retains ADR-0030 private-repo guidance."""
    contracts: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "/grug ask private-repo no-retry",
            ("adr-0030", "unknown visibility", "engine:private", tired_msg, "retrying will not succeed"),
        ),
        (
            "Teller private-repo fallback",
            ("file-stats-only", "heuristic", "(llm summary degraded to fallback)"),
        ),
        (
            "Reply-learning private-repo confused reaction",
            ("not classified", "no learning", unjudged_reaction),
        ),
    )
    return _check_phrase_contracts(doc, "docs/TROUBLESHOOTING.md", contracts)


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


def _parse_documented_verbs(
    markdown: str,
) -> tuple[dict[str, tuple[str, str, str]], dict[str, str]]:
    """Parse `## Slash commands` table rows into metadata and description maps."""
    import re

    documented_verbs: dict[str, tuple[str, str, str]] = {}
    verb_descriptions: dict[str, str] = {}
    for row in _parse_markdown_section_table(markdown, "## Slash commands"):
        if len(row) < 4:
            continue
        m = re.search(r"`/grug\s+([a-z0-9-]+)\b", row[0])
        if not m:
            continue
        verb = m.group(1)
        documented_verbs[verb] = (row[1], row[2], row[3])
        verb_descriptions[verb] = row[4] if len(row) > 4 else ""
    return documented_verbs, verb_descriptions


def _check_verb_auth_drift(
    documented_verbs: dict[str, tuple[str, str, str]],
) -> list[str]:
    """Compare documented bot-rerun and accept-removal authorization gates."""
    from grug_commands import BOT_RERUN_VERBS

    errors: list[str] = []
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
    return errors


def _check_verb_table_drift(
    documented_verbs: dict[str, tuple[str, str, str]],
) -> list[str]:
    """Compare documented slash command verbs, aliases, personas, and auth gates."""
    from grug_commands import VERB_PERSONA, VERBS, _CANON

    errors: list[str] = []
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

    errors.extend(_check_verb_auth_drift(documented_verbs))
    return errors


def _check_commands_doc_drift(markdown: str) -> list[str]:
    """Compare `docs/COMMANDS.md` tables against `grug_commands` and `grug_command_labels`.

    Returns a list of human-readable drift messages (empty when in sync).
    """
    import re
    from grug_command_labels import _LABELS

    documented_verbs, verb_descriptions = _parse_documented_verbs(markdown)
    errors = _check_verb_table_drift(documented_verbs)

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

    errors.extend(_check_command_behavior_contracts(markdown, verb_descriptions))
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


def test_readme_walkthrough_timing_matches_runtime():
    """Pin `README.md` Teller opt-in wording so manual `grug:walkthrough`
    next-push/reopen timing cannot drift back to implying immediate trigger."""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert _check_readme_walkthrough_timing(readme) == []

    stale_readme = readme.replace("next push or\n  reopen", "the PR")
    assert stale_readme != readme
    assert _check_readme_walkthrough_timing(stale_readme) != []


def test_commands_doc_drift_detector_catches_contract_regressions():
    """Verify the drift detector fails when any documented runtime command
    contract (inline ask, .py-only docstrings, mutating reactions, Smasher
    global gates, resume/review reply receipts, or walkthrough timing) is removed."""
    import re
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    baseline = (repo_root / "docs" / "COMMANDS.md").read_text(encoding="utf-8")

    mutations = [
        (r"immediate \+1 reaction", "eyes reaction", "`improve` row"),
        (r"unchanged review-thread state", "unchanged diff", "`improve` row"),
        (r"unchanged title and description", "unchanged diff", "`improve` row"),
        (r"skips queueing", "always queues", "grug:improve label fast-path"),
        (r"inline review threads", "PR comments", "`ask` row"),
        (r"`no_op`", "skip", "inline ask disabled no_op"),
        (r"in `\.py` files only", "", "`docstrings` row"),
        (r"Adds an eyes reaction on receipt and settles it to \+1 \(completed or no-op\) or -1 \(skipped or failed\)\.", "", "`fix` row"),
        (r"get_smasher_enabled\(\)", "smasher_flag", "`test-gaps` row"),
        (r"Posts an acknowledgment reply comment on receipt \(not an eyes reaction\)", "The eyes reaction flips", "`resume` row"),
        (r"next\s+push\s+or\s+reopen", "immediately", "manual grug:walkthrough timing"),
    ]
    for pattern, replacement, expected_fragment in mutations:
        mutated, count = re.subn(pattern, replacement, baseline)
        assert count > 0, f"mutation pattern not found: {pattern!r}"
        errors = _check_commands_doc_drift(mutated)
        assert any(expected_fragment in e for e in errors), (
            f"expected {expected_fragment!r} in drift errors, got {errors}"
        )


def test_adr0030_private_repo_docs_match_runtime_sources():
    """Pin ADR-0030 private-repo docs in `docs/COMMANDS.md`, `README.md`, and
    `docs/TROUBLESHOOTING.md` against the shipped runtime contracts in:
    - `services/_shared/private_code.py` (`private_or_unknown`)
    - `services/webhook/ask_job.py` (`_ASK_TIRED`)
    - `services/webhook/learn_job.py` (`LEARN_REACTION_UNJUDGED`)
    - `services/_shared/personas/guard/dispatch.py` (`_DEPS_NOT_CHECKED`)

    That the ask, walkthrough and learn jobs ask only the self-hosted model for
    such code, and what they show without an answer, is held in
    `test_private_code.py`, from each job to the wire.
    """
    from pathlib import Path

    import ask_job
    import learn_job
    import private_code
    from personas.guard import dispatch as guard_dispatch

    # Ground expectations in shipped runtime behavior.
    assert private_code.private_or_unknown({"repo_private": True}) is True
    assert private_code.private_or_unknown({}) is True
    assert private_code.private_or_unknown({"repo_private": False, "engine_private": True}) is True
    assert private_code.private_or_unknown({"repo_private": False}) is False
    assert "thinking-rock is tired" in ask_job._ASK_TIRED
    assert learn_job.LEARN_REACTION_UNJUDGED == "confused"
    assert "private repository" in guard_dispatch._DEPS_NOT_CHECKED
    assert "not checked" in guard_dispatch._DEPS_NOT_CHECKED

    repo_root = Path(__file__).resolve().parents[3]
    commands_md = (repo_root / "docs" / "COMMANDS.md").read_text(encoding="utf-8")
    readme_md = (repo_root / "README.md").read_text(encoding="utf-8")
    troubleshooting_md = (repo_root / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")

    assert _check_commands_doc_drift(commands_md) == []
    assert _check_readme_private_repo_contracts(readme_md) == []
    assert _check_troubleshooting_private_repo_contracts(
        troubleshooting_md,
        tired_msg=ask_job._ASK_TIRED,
        unjudged_reaction=learn_job.LEARN_REACTION_UNJUDGED,
    ) == []


def test_adr0030_private_repo_doc_drift_detectors_catch_mutations():
    """Verify the ADR-0030 doc drift detectors catch regressions when required
    private-repository notes are removed from `docs/COMMANDS.md`, `README.md`,
    or `docs/TROUBLESHOOTING.md` (ADR-0030)."""
    import re
    from pathlib import Path

    import ask_job
    import learn_job

    repo_root = Path(__file__).resolve().parents[3]
    commands_md = (repo_root / "docs" / "COMMANDS.md").read_text(encoding="utf-8")
    readme_md = (repo_root / "README.md").read_text(encoding="utf-8")
    troubleshooting_md = (repo_root / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")

    commands_mutations = [
        (r"tired-rock fallback", "fallback", "`ask` row"),
        (r"store no learning", "no-op", "`learnings` row"),
        (r"heuristic effort", "default effort", "`walkthrough` row"),
        (r"unknown\s+visibility", "other visibility", "ADR-0030 private-repository behavior"),
    ]
    for pattern, replacement, expected in commands_mutations:
        mutated, count = re.subn(pattern, replacement, commands_md)
        assert count > 0, f"COMMANDS.md mutation pattern not found: {pattern!r}"
        errors = _check_commands_doc_drift(mutated)
        assert any(expected in e for e in errors), f"expected {expected!r}, got {errors}"

    readme_mutations = [
        (r"skips dependency CVE lookups", "runs CVE lookups", "Guard private-repo CVE skip"),
        (r"file-stats-only", "full", "Teller private-repo fallback"),
        (r"On private repositories \(ADR-0030\) a self-hosted model answers", "Works everywhere", "/grug ask private-repo answer"),
    ]
    for pattern, replacement, expected in readme_mutations:
        mutated, count = re.subn(pattern, replacement, readme_md)
        assert count > 0, f"README.md mutation pattern not found: {pattern!r}"
        errors = _check_readme_private_repo_contracts(mutated)
        assert any(expected in e for e in errors), f"expected {expected!r}, got {errors}"

    troubleshooting_mutations = [
        (r"retrying will not succeed", "try again later", "/grug ask private-repo no-retry"),
        (r"\(LLM summary degraded to fallback\)", "", "Teller private-repo fallback"),
        (r"not\s+classified", "ignored", "Reply-learning private-repo confused reaction"),
    ]
    for pattern, replacement, expected in troubleshooting_mutations:
        mutated, count = re.subn(pattern, replacement, troubleshooting_md)
        assert count > 0, f"TROUBLESHOOTING.md mutation pattern not found: {pattern!r}"
        errors = _check_troubleshooting_private_repo_contracts(
            mutated,
            tired_msg=ask_job._ASK_TIRED,
            unjudged_reaction=learn_job.LEARN_REACTION_UNJUDGED,
        )
        assert any(expected in e for e in errors), f"expected {expected!r}, got {errors}"


def test_improve_idempotency_docs_match_runtime_sources():
    """Pin `/grug improve` and `grug:improve` pre-enqueue idempotency docs in
    `docs/COMMANDS.md`, `README.md`, and `docs/TROUBLESHOOTING.md` against the
    shipped runtime contracts in:
    - `services/webhook/interactive.py` (`_run_persona_rerun`, `_already_reviewed_answer`)
    - `services/webhook/rerun.py` (`already_reviewed_before_enqueue`)
    - `services/_shared/personas/code_reviewer/carry_verdict.py` (`already_reviewed`, `MAX_DIGEST_THREADS`, `thread_digest`)
    - `services/webhook/dispatcher.py` (`_handle_grug_command_label`)
    """
    from pathlib import Path

    import dispatcher
    import interactive
    import rerun
    from personas.code_reviewer import carry_verdict

    # Ground expectations in shipped runtime symbols and threshold.
    assert callable(interactive._already_reviewed_answer)
    assert callable(rerun.already_reviewed_before_enqueue)
    assert callable(carry_verdict.already_reviewed)
    assert callable(dispatcher._handle_grug_command_label)
    max_threads = carry_verdict.MAX_DIGEST_THREADS
    assert max_threads > 0
    assert carry_verdict.thread_digest([{"id": str(i)} for i in range(max_threads)]) == ""

    repo_root = Path(__file__).resolve().parents[3]
    commands_md = (repo_root / "docs" / "COMMANDS.md").read_text(encoding="utf-8")
    readme_md = (repo_root / "README.md").read_text(encoding="utf-8")
    troubleshooting_md = (repo_root / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")

    assert _check_commands_doc_drift(commands_md) == []
    assert _check_readme_improve_idempotency_contracts(readme_md) == []
    assert _check_troubleshooting_improve_idempotency_contracts(
        troubleshooting_md,
        max_digest_threads=max_threads,
    ) == []


def test_improve_idempotency_doc_drift_detectors_catch_mutations():
    """Verify the `/grug improve` idempotency drift detectors fail when the
    immediate `+1` fast-path wording, review-thread-state condition, or
    `MAX_DIGEST_THREADS` fallback is removed from `README.md` or
    `docs/TROUBLESHOOTING.md` (grounded in `interactive.py`, `rerun.py`, and
    `carry_verdict.py`)."""
    import re
    from pathlib import Path

    from personas.code_reviewer import carry_verdict

    repo_root = Path(__file__).resolve().parents[3]
    readme_md = (repo_root / "README.md").read_text(encoding="utf-8")
    troubleshooting_md = (repo_root / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    max_threads = carry_verdict.MAX_DIGEST_THREADS

    readme_mutations = [
        (r"posts `\+1` directly", "queues a review", "/grug improve pre-enqueue fast-path"),
        (r"unchanged review-thread state", "unchanged diff", "/grug improve pre-enqueue fast-path"),
    ]
    for pattern, replacement, expected in readme_mutations:
        mutated, count = re.subn(pattern, replacement, readme_md)
        assert count > 0, f"README.md mutation pattern not found: {pattern!r}"
        errors = _check_readme_improve_idempotency_contracts(mutated)
        assert any(expected in e for e in errors), f"expected {expected!r}, got {errors}"

    troubleshooting_mutations = [
        (r"immediate `\+1`", "queued `eyes`", "/grug improve fast-path vs queued reactions"),
        (r"MAX_DIGEST_THREADS", "thread cap", "/grug improve fast-path fallback conditions"),
        (r"edited title or\s+description", "edit", "/grug improve fast-path fallback conditions"),
        (r"thread\s+resolution", "thread update", "/grug improve fast-path fallback conditions"),
    ]
    for pattern, replacement, expected in troubleshooting_mutations:
        mutated, count = re.subn(pattern, replacement, troubleshooting_md)
        assert count > 0, f"TROUBLESHOOTING.md mutation pattern not found: {pattern!r}"
        errors = _check_troubleshooting_improve_idempotency_contracts(
            mutated,
            max_digest_threads=max_threads,
        )
        assert any(expected in e for e in errors), f"expected {expected!r}, got {errors}"

