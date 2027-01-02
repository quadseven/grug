"""Offline drift checks for user troubleshooting docs, runbook, README, and web links.

Derives all expected thresholds, modes, error strings, and command feedback
rules directly from the live Python handlers under ``services/`` (via AST and
pure module imports) rather than hardcoded oracles, and verifies that:

1. ``docs/TROUBLESHOOTING.md`` stays in sync with all 13 verified PR,
   slash-command, Elder, Chief, Smasher, and dashboard API error categories.
2. ``docs/RUNBOOK.md`` accurately separates ``/grug improve`` (``eyes``
   reaction) from ``/grug resume`` / ``/grug review`` (queued reply), and
   accurately states ``diff_too_large`` check conclusions in BLOCK vs WARN mode.
3. ``README.md``, ``web/public/index.html``, and ``web/src/routes/Dashboard.tsx``
   link directly to ``docs/TROUBLESHOOTING.md``.
4. Negative/mutation cases prove each validator catches documentation drift.
"""

from __future__ import annotations

import ast
import functools
import re
import runpy
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SHARED_DIR = _REPO / "services" / "_shared"
if str(_SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(_SHARED_DIR))

from personas.code_reviewer.degraded_gate import degraded_conclusion  # noqa: E402

_TROUBLESHOOTING_DOC = _REPO / "docs" / "TROUBLESHOOTING.md"
_RUNBOOK_DOC = _REPO / "docs" / "RUNBOOK.md"
_README_DOC = _REPO / "README.md"
_INDEX_HTML = _REPO / "web" / "public" / "index.html"
_DASHBOARD_TSX = _REPO / "web" / "src" / "routes" / "Dashboard.tsx"

_DISPATCHER_PY = _REPO / "services" / "webhook" / "dispatcher.py"
_ACCEPT_REMOVAL_PY = _REPO / "services" / "webhook" / "accept_removal.py"
_AUTOFIX_PY = _REPO / "services" / "webhook" / "autofix.py"
_ASK_JOB_PY = _REPO / "services" / "webhook" / "ask_job.py"
_DOCSTRING_ACTION_PY = _REPO / "services" / "webhook" / "docstring_action.py"
_INTERACTIVE_PY = _REPO / "services" / "webhook" / "interactive.py"
_RERUN_PY = _REPO / "services" / "webhook" / "rerun.py"
_REVIEW_TIMING_PY = _REPO / "services" / "webhook" / "review_timing.py"
_TEST_ACTION_PY = _REPO / "services" / "webhook" / "test_action.py"
_API_AUTH_DEPS_PY = _REPO / "services" / "api" / "auth" / "dependencies.py"
_API_GITHUB_OAUTH_PY = _REPO / "services" / "api" / "auth" / "github_oauth.py"
_API_INSTALLATIONS_PY = _REPO / "services" / "api" / "installations.py"
_AUTOPAUSE_PY = _SHARED_DIR / "personas" / "code_reviewer" / "autopause.py"
_ELDER_DISPATCH_PY = _SHARED_DIR / "personas" / "code_reviewer" / "dispatch.py"
_OUTAGE_ADVISORY_PY = _SHARED_DIR / "personas" / "code_reviewer" / "outage_advisory.py"
_REVIEW_LANE_PY = _SHARED_DIR / "personas" / "code_reviewer" / "review_lane.py"
_SMASHER_DISPATCH_PY = _SHARED_DIR / "personas" / "smasher" / "dispatch.py"
_DOR_CHECKS_PY = _SHARED_DIR / "personas" / "tpm" / "dor_checks.py"

_TROUBLESHOOTING_GH_URL = (
    "https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md"
)


@functools.lru_cache(maxsize=256)
def _parse_text(filename: str, text: str) -> ast.Module:
    """One parsed source file, cached by its path and its text: every drift
    validator re-reads the same live files for each mutation case, and a
    changed file (different text) always parses fresh."""
    return ast.parse(text, filename=filename)


def _parse_ast(path: Path) -> ast.Module:
    return _parse_text(str(path), path.read_text(encoding="utf-8"))


def _module_assign_value(tree: ast.Module, name: str) -> ast.expr:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value
        ):
            return node.value
    raise KeyError(f"Constant {name!r} not found")


def _literal_const(path: Path, name: str):
    return ast.literal_eval(_module_assign_value(_parse_ast(path), name))


def _function_node(path: Path, func_name: str) -> ast.FunctionDef:
    for node in _parse_ast(path).body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise KeyError(f"Function {func_name!r} not found in {path}")


def _string_literals_in_func(path: Path, func_name: str) -> list[str]:
    func = _function_node(path, func_name)
    body = func.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    literals: list[str] = []
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.append(node.value)
    return literals


def _called_names_in_func(path: Path, func_name: str) -> set[str]:
    func = _function_node(path, func_name)
    names: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


def _top_level_node(path: Path, name: str) -> ast.AST:
    for node in _parse_ast(path).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == name:
            return node
    raise KeyError(f"Definition {name!r} not found in {path}")


def _static_str_prefix(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr) and expr.values:
        first = expr.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value.rstrip(" (:")
    return None


def _kwarg_str_values(path: Path, names: tuple[str, ...], kwarg: str) -> set[str]:
    values: set[str] = set()
    for name in names:
        for node in ast.walk(_top_level_node(path, name)):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg == kwarg:
                    text = _static_str_prefix(kw.value)
                    if text:
                        values.add(text)
    return values


def _dict_keys_with_prefix(path: Path, func_name: str, prefix: str) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(_function_node(path, func_name)):
        if not isinstance(node, ast.Dict):
            continue
        for key in node.keys:
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.startswith(prefix):
                keys.add(key.value)
    return keys


def _heading_slug(heading: str) -> str:
    cleaned = re.sub(r"[^a-z0-9 _-]", "", heading.strip().lower())
    return re.sub(r"\s+", "-", cleaned)


def _heading_anchors(markdown: str) -> set[str]:
    return {
        _heading_slug(match.group(1))
        for match in re.finditer(r"^#{1,6}\s+(.+?)\s*$", markdown, re.MULTILINE)
    }


def _missing_tokens(doc_text: str, tokens: set[str] | tuple[str, ...], label: str) -> list[str]:
    return [f"missing {label}: {token}" for token in sorted(tokens) if token not in doc_text]


def _extract_section(markdown: str, heading: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    return match.group(1) if match else ""


def _check_allowlist_and_refusals(doc_text: str) -> list[str]:
    errors: list[str] = []
    if "installer not allowlisted" not in doc_text:
        errors.append("missing allowlist silent no-op reason")
    persona_display: dict[str, str] = _literal_const(_DISPATCHER_PY, "_PERSONA_DISPLAY")
    for persona_key, display_name in persona_display.items():
        if persona_key not in doc_text or display_name not in doc_text:
            errors.append(f"missing persona {display_name} ({persona_key})")
    bot_env: str = _literal_const(_DISPATCHER_PY, "_ALLOWED_APP_BOT_LOGINS_ENV")
    if bot_env not in doc_text:
        errors.append(f"missing {bot_env}")
    return errors


def _check_accept_removal_doc(doc_text: str) -> list[str]:
    errors: list[str] = []
    sha_len: int = _literal_const(_ACCEPT_REMOVAL_PY, "SHA_LEN")
    reaction: str = _literal_const(_ACCEPT_REMOVAL_PY, "_ACCEPTANCE_REACTION_CONTENT")
    if f"{sha_len}-character" not in doc_text:
        errors.append(f"missing {sha_len}-character SHA requirement")
    if reaction not in doc_text:
        errors.append(f"missing accept-removal reaction {reaction!r}")
    for assoc in ("OWNER", "MEMBER", "COLLABORATOR"):
        if assoc not in doc_text:
            errors.append(f"missing accept-removal association {assoc}")
    return errors


def _check_diff_too_large_doc(doc_text: str) -> list[str]:
    errors: list[str] = []
    reason: str = _literal_const(_ELDER_DISPATCH_PY, "DIFF_TOO_LARGE")
    block_conc = degraded_conclusion(True)
    warn_conc = degraded_conclusion(False)
    if reason not in doc_text:
        errors.append(f"missing {reason}")
    if "HTTP 406" not in doc_text:
        errors.append("missing HTTP 406 reference")
    if f"`{block_conc}`" not in doc_text or f"`{warn_conc}`" not in doc_text:
        errors.append(f"missing BLOCK={block_conc} / WARN={warn_conc} conclusions")
    return errors


def _check_autofix_and_ask_doc(doc_text: str) -> list[str]:
    errors: list[str] = []
    for phrase in _string_literals_in_func(_AUTOFIX_PY, "_refuse_unsafe_head"):
        if len(phrase) > 20 and phrase.replace("`", "") not in doc_text.replace("`", ""):
            errors.append(f"missing autofix refusal: {phrase}")
    for phrase in _string_literals_in_func(_AUTOFIX_PY, "_load_candidates"):
        if phrase.startswith("Grug found no") and phrase not in doc_text:
            errors.append(f"missing autofix candidate message: {phrase}")
    for const_name in ("_ASK_PLACEHOLDER", "_ASK_TIRED"):
        text: str = _literal_const(_ASK_JOB_PY, const_name)
        if text not in doc_text:
            errors.append(f"missing ask_job.{const_name}")
    return errors


def _check_budget_hold_and_autopause_doc(doc_text: str) -> list[str]:
    errors: list[str] = []
    low_pct = round(_literal_const(_DISPATCHER_PY, "_LOW_BUDGET_FRACTION") * 100)
    if f"{low_pct}%" not in doc_text:
        errors.append(f"missing {low_pct}% rate-limit deferral threshold")
    # A held command waits by Elder's limit, not by the sweep's general one.
    hold_minutes: int = runpy.run_path(str(_REVIEW_TIMING_PY))["ELDER_STUCK_MINUTES"]
    poll_seconds: int = _literal_const(_RERUN_PY, "_COMMAND_HOLD_POLL_SECONDS")
    if f"{hold_minutes}-minute" not in doc_text or f"{poll_seconds} seconds" not in doc_text:
        errors.append(f"missing hold cap ({hold_minutes}m) or poll interval ({poll_seconds}s)")
    pushes: int = _literal_const(_AUTOPAUSE_PY, "_DEFAULT_PUSHES")
    window: int = _literal_const(_AUTOPAUSE_PY, "_DEFAULT_WINDOW_MINUTES")
    if f"{pushes} pushes" not in doc_text or f"{window} minutes" not in doc_text:
        errors.append(f"missing autopause threshold ({pushes} pushes in {window} minutes)")
    return errors


def _check_quick_index_anchors(doc_text: str) -> list[str]:
    index = _extract_section(doc_text, "Quick index by symptom")
    if not index:
        return ["missing Quick index by symptom section"]
    anchors = _heading_anchors(doc_text)
    linked = re.findall(r"\(#([a-z0-9_-]+)\)", index)
    missing = [f"broken quick-index anchor #{anchor}" for anchor in linked if anchor not in anchors]
    if not linked:
        missing.append("quick index contains no anchor links")
    return missing


def _check_api_auth_and_oauth_doc(doc_text: str) -> list[str]:
    auth_details = _kwarg_str_values(
        _API_AUTH_DEPS_PY, ("require_authenticated", "require_allowlisted", "require_admin"), "detail",
    )
    oauth_details = _kwarg_str_values(
        _API_GITHUB_OAUTH_PY, ("SessionSigningUnavailable", "_enforce_ip_limit", "callback"), "detail",
    )
    return (
        _missing_tokens(doc_text, auth_details, "API auth error")
        + _missing_tokens(doc_text, oauth_details, "OAuth error")
    )


def _check_api_installations_doc(doc_text: str) -> list[str]:
    raw_details = _kwarg_str_values(
        _API_INSTALLATIONS_PY,
        ("_ensure_can_access", "_ensure_install_allowlisted", "rerun_all_errored", "fix_enforcement"),
        "detail",
    )
    details = {d for d in raw_details if not d.endswith("not found")}
    literals = _string_literals_in_func(_API_INSTALLATIONS_PY, "fix_enforcement")
    if "permission_denied" in literals:
        details.add("permission_denied")
    return _missing_tokens(doc_text, details, "installation/ruleset error")


def _check_elder_outcomes_doc(doc_text: str) -> list[str]:
    errors: list[str] = []
    titles = _kwarg_str_values(
        _RERUN_PY, ("_close_superseded", "close_timed_out_elder_check"), "title",
    )
    timeout_reason: str = _literal_const(_RERUN_PY, "_REVIEW_TIMEOUT_REASON")
    rerun_src = _RERUN_PY.read_text(encoding="utf-8")
    tokens = set(titles) | {timeout_reason}
    if "rerun_skipped_pr_closed" in rerun_src:
        tokens.add("rerun_skipped_pr_closed")
    errors.extend(_missing_tokens(doc_text, tokens, "Elder outcome"))

    max_lines: int = _literal_const(_REVIEW_LANE_PY, "SMALL_DIFF_MAX_LINES")
    max_files: int = _literal_const(_REVIEW_LANE_PY, "SMALL_DIFF_MAX_FILES")
    sensitive_label: str = _literal_const(_REVIEW_LANE_PY, "SENSITIVE_LABEL")
    lane_tokens = {f"{max_lines} lines", f"{max_files} files", sensitive_label, "Review lane: fast"}
    errors.extend(_missing_tokens(doc_text, lane_tokens, "fast-lane rule"))

    advisory_title: str = _literal_const(_OUTAGE_ADVISORY_PY, "ADVISORY_TITLE")
    window_min = int(_literal_const(_OUTAGE_ADVISORY_PY, "DEFAULT_WINDOW_MINUTES"))
    outage_tokens = {advisory_title, f"{window_min} minutes"}
    errors.extend(_missing_tokens(doc_text, outage_tokens, "outage advisory rule"))
    return errors


def _check_chief_dor_doc(doc_text: str) -> list[str]:
    op_heading: str = _literal_const(_DOR_CHECKS_PY, "OPERATOR_STEPS_HEADING")
    evidence_id: str = _literal_const(_DOR_CHECKS_PY, "TICKET_EVIDENCE")
    tokens = {
        _function_node(_DOR_CHECKS_PY, "strip_html_comments").name,
        f"## {op_heading}",
        evidence_id,
    }
    for fn in ("check_why", "check_acceptance", "check_estimate", "check_scope_fence"):
        for phrase in _string_literals_in_func(_DOR_CHECKS_PY, fn):
            if phrase.startswith(("missing ## ", "Size XL --")):
                tokens.add(phrase)
    if any("belong to no epic" in s for s in _string_literals_in_func(_DOR_CHECKS_PY, "check_linked_issue_in_epic")):
        tokens.add("belong to no epic")
    if any("## Ticket evidence" in s for s in _string_literals_in_func(_DOR_CHECKS_PY, "_evidence_failure")):
        tokens.add("## Ticket evidence")
    return _missing_tokens(doc_text, tokens, "Chief DoR rule")


def _check_label_smasher_and_action_failures_doc(doc_text: str) -> list[str]:
    tokens = _dict_keys_with_prefix(_DISPATCHER_PY, "_handle_grug_command_label", "grug:")
    for literal in _string_literals_in_func(_SMASHER_DISPATCH_PY, "dispatch_smasher_review"):
        if literal.startswith("disabled_"):
            tokens.add(literal)
    for literal in _string_literals_in_func(_ACCEPT_REMOVAL_PY, "run_accept_removal"):
        if literal in {"flagged_unreadable", "record_failed"}:
            tokens.add(literal)
    for literal in _string_literals_in_func(_TEST_ACTION_PY, "_fork_skip"):
        if "comes from a fork" in literal:
            tokens.add(literal)
    for path, fn in ((_DOCSTRING_ACTION_PY, "run_docstrings"), (_TEST_ACTION_PY, "_commit_changes")):
        for literal in _string_literals_in_func(path, fn):
            if literal in {"diff_unavailable", "commit_failed", "could not parse PR diff", "commit could not be created"}:
                tokens.add(literal)
    return _missing_tokens(doc_text, tokens, "label/Smasher/action failure")


def _validate_troubleshooting_doc(doc_text: str) -> list[str]:
    return (
        _check_quick_index_anchors(doc_text)
        + _check_allowlist_and_refusals(doc_text)
        + _check_accept_removal_doc(doc_text)
        + _check_diff_too_large_doc(doc_text)
        + _check_autofix_and_ask_doc(doc_text)
        + _check_budget_hold_and_autopause_doc(doc_text)
        + _check_api_auth_and_oauth_doc(doc_text)
        + _check_api_installations_doc(doc_text)
        + _check_elder_outcomes_doc(doc_text)
        + _check_chief_dor_doc(doc_text)
        + _check_label_smasher_and_action_failures_doc(doc_text)
    )


def _validate_runbook_queued_feedback(runbook_text: str) -> list[str]:
    errors: list[str] = []
    stale_claim = '| `/grug improve` answered "Elder is already reviewing'
    if stale_claim in runbook_text:
        errors.append("stale runbook claim: /grug improve does not post queued reply")
    row_match = re.search(
        r"^\|[^\n]*Elder is already reviewing[^\n]*$",
        runbook_text,
        re.MULTILINE,
    )
    if not row_match:
        return errors + ["missing queued-command row in RUNBOOK.md"]
    row = row_match.group(0)
    for token in ("/grug resume", "/grug review", "/grug improve", "eyes"):
        if token not in row:
            errors.append(f"queued-command row missing {token!r}")
    return errors


def _validate_runbook_diff_too_large(runbook_text: str) -> list[str]:
    errors: list[str] = []
    reason: str = _literal_const(_ELDER_DISPATCH_PY, "DIFF_TOO_LARGE")
    block_conc = degraded_conclusion(True)
    warn_conc = degraded_conclusion(False)
    if f"a neutral `{reason}` check" in runbook_text:
        errors.append("stale runbook claim: diff_too_large is not always neutral")
    match = re.search(
        rf"with 406[^\n]*(?:\n[^\n]*){{0,4}}`{re.escape(reason)}`[^\n]*(?:\n[^\n]*){{0,5}}",
        runbook_text,
    )
    if not match:
        return errors + [f"missing {reason} paragraph in RUNBOOK.md"]
    snippet = match.group(0)
    if f"`{block_conc}`" not in snippet or "BLOCK" not in snippet:
        errors.append(f"RUNBOOK.md missing BLOCK -> `{block_conc}` for {reason}")
    if f"`{warn_conc}`" not in snippet or "WARN" not in snippet:
        errors.append(f"RUNBOOK.md missing WARN -> `{warn_conc}` for {reason}")
    return errors


def _validate_readme_links(readme_text: str) -> list[str]:
    errors: list[str] = []
    ts_section = _extract_section(readme_text, "Troubleshooting")
    docs_section = _extract_section(readme_text, "Docs")
    if not ts_section or "docs/TROUBLESHOOTING.md" not in ts_section:
        errors.append("README.md ## Troubleshooting missing link to docs/TROUBLESHOOTING.md")
    if not docs_section or "docs/TROUBLESHOOTING.md" not in docs_section:
        errors.append("README.md ## Docs table missing docs/TROUBLESHOOTING.md")
    return errors


def _validate_web_link(file_text: str, label: str) -> list[str]:
    expected = f'<a href="{_TROUBLESHOOTING_GH_URL}">Troubleshooting</a>'
    if expected not in file_text:
        return [f"{label} missing Troubleshooting link to {_TROUBLESHOOTING_GH_URL}"]
    return []


def test_interactive_code_matches_queued_feedback_contract() -> None:
    """Source-level contract: /grug improve reacts with eyes only; /grug resume and
    /grug review post _queued_note via _wake_elder."""
    improve_calls = _called_names_in_func(_INTERACTIVE_PY, "_run_persona_rerun")
    wake_calls = _called_names_in_func(_INTERACTIVE_PY, "_wake_elder")
    assert "_react" in improve_calls
    assert "_queued_note" not in improve_calls
    assert "_queued_note" in wake_calls


def test_troubleshooting_doc_matches_live_code() -> None:
    """All 13 error categories in docs/TROUBLESHOOTING.md stay in sync with live code."""
    doc_text = _TROUBLESHOOTING_DOC.read_text(encoding="utf-8")
    assert _validate_troubleshooting_doc(doc_text) == []


def test_runbook_matches_live_queued_and_diff_too_large_behavior() -> None:
    """docs/RUNBOOK.md matches interactive.py and degraded_gate.py."""
    runbook_text = _RUNBOOK_DOC.read_text(encoding="utf-8")
    assert _validate_runbook_queued_feedback(runbook_text) == []
    assert _validate_runbook_diff_too_large(runbook_text) == []


def test_readme_and_web_expose_troubleshooting_links() -> None:
    """README.md, web/public/index.html, and Dashboard.tsx link to TROUBLESHOOTING.md."""
    assert _validate_readme_links(_README_DOC.read_text(encoding="utf-8")) == []
    assert _validate_web_link(_INDEX_HTML.read_text(encoding="utf-8"), "index.html") == []
    assert _validate_web_link(_DASHBOARD_TSX.read_text(encoding="utf-8"), "Dashboard.tsx") == []


def test_drift_validators_catch_mutations() -> None:
    """Negative mutation checks proving each drift validator fails on stale docs."""
    baseline_ts = _TROUBLESHOOTING_DOC.read_text(encoding="utf-8")
    mutated_ts = baseline_ts.replace("10%", "25%").replace("40-character", "7-character")
    ts_errors = _validate_troubleshooting_doc(mutated_ts)
    assert len(ts_errors) >= 2

    baseline_rb = _RUNBOOK_DOC.read_text(encoding="utf-8")
    stale_rb = (
        baseline_rb.replace(
            "`/grug resume` or `/grug review` answered",
            '`/grug improve` answered',
        ).replace(
            "with a `diff_too_large` check",
            "with a neutral `diff_too_large` check",
        )
    )
    assert _validate_runbook_queued_feedback(stale_rb)
    assert _validate_runbook_diff_too_large(stale_rb)

    mutated_readme = _README_DOC.read_text(encoding="utf-8").replace(
        "docs/TROUBLESHOOTING.md", "docs/MISSING.md"
    )
    assert len(_validate_readme_links(mutated_readme)) == 2

    mutated_html = _INDEX_HTML.read_text(encoding="utf-8").replace(
        _TROUBLESHOOTING_GH_URL, "https://github.com/quadseven/grug"
    )
    assert _validate_web_link(mutated_html, "index.html")


def test_expanded_section_validators_catch_mutations() -> None:
    """Negative mutation checks for every newly added troubleshooting validator."""
    baseline = _TROUBLESHOOTING_DOC.read_text(encoding="utf-8")
    cases = [
        (_check_quick_index_anchors, "#session-authentication-errors", "#missing-anchor"),
        (_check_api_auth_and_oauth_doc, "not authenticated", "unauth_changed"),
        (_check_api_auth_and_oauth_doc, "session_signing_unavailable", "signing_changed"),
        (_check_api_installations_doc, "not your installation", "wrong_owner_changed"),
        (_check_api_installations_doc, "permission_denied", "perm_changed"),
        (_check_elder_outcomes_doc, "Elder superseded - new head", "Elder replaced"),
        (_check_elder_outcomes_doc, "50 lines", "99 lines"),
        (_check_elder_outcomes_doc, "Elder advisory: review backends down", "Elder down"),
        (_check_chief_dor_doc, "Size XL -- split into multiple PRs before review", "Size XXL"),
        (_check_chief_dor_doc, "## Operator steps before merge", "## Manual steps"),
        (_check_label_smasher_and_action_failures_doc, "disabled_no_netpol_enforcement", "disabled_cni"),
        (_check_label_smasher_and_action_failures_doc, "flagged_unreadable", "flags_missing"),
        (_check_label_smasher_and_action_failures_doc, "diff_unavailable", "diff_missing"),
    ]
    for validator, old, new in cases:
        assert old in baseline, f"mutation target {old!r} not in baseline doc"
        assert validator(baseline.replace(old, new)), f"{validator.__name__} missed mutation of {old!r}"


def test_the_parse_cache_does_not_hide_a_broken_copy(tmp_path, monkeypatch) -> None:
    """The shared parse cache reuses a tree for unchanged text, and a changed
    file under the same path must still parse fresh and fail the drift check."""
    # Expected values sourced from live code: dor_checks.py defines
    # OPERATOR_STEPS_HEADING = "Operator steps before merge", and
    # _check_chief_dor_doc looks for f"## {heading}" in the doc. The clean
    # expectation [] is what test_troubleshooting_doc_matches_live_code proves
    # for every validator on the in-sync doc.
    baseline = _TROUBLESHOOTING_DOC.read_text(encoding="utf-8")
    original = _DOR_CHECKS_PY.read_text(encoding="utf-8")
    copy = tmp_path / "dor_checks.py"
    copy.write_text(original, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "_DOR_CHECKS_PY", copy)

    assert _check_chief_dor_doc(baseline) == []
    hits = _parse_text.cache_info().hits
    assert _check_chief_dor_doc(baseline) == []
    assert _parse_text.cache_info().hits > hits, "second check re-parsed unchanged text"

    broken = original.replace(
        'OPERATOR_STEPS_HEADING = "Operator steps before merge"',
        'OPERATOR_STEPS_HEADING = "Manual steps before merge"',
    )
    assert broken != original, "mutation target moved in dor_checks.py"
    copy.write_text(broken, encoding="utf-8")
    errors = _check_chief_dor_doc(baseline)
    assert any("## Manual steps before merge" in e for e in errors), errors
