"""Offline drift checks for user troubleshooting docs, runbook, README, and web links.

Derives all expected thresholds, modes, error strings, and command feedback
rules directly from the live Python handlers under ``services/`` (via AST and
pure module imports) rather than hardcoded oracles, and verifies that:

1. ``docs/TROUBLESHOOTING.md`` stays in sync with all 9 verified PR and
   slash-command error categories.
2. ``docs/RUNBOOK.md`` accurately separates ``/grug improve`` (``eyes``
   reaction) from ``/grug resume`` / ``/grug review`` (queued reply), and
   accurately states ``diff_too_large`` check conclusions in BLOCK vs WARN mode.
3. ``README.md``, ``web/public/index.html``, and ``web/src/routes/Dashboard.tsx``
   link directly to ``docs/TROUBLESHOOTING.md``.
4. Negative/mutation cases prove each validator catches documentation drift.
"""

from __future__ import annotations

import ast
import re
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
_INTERACTIVE_PY = _REPO / "services" / "webhook" / "interactive.py"
_RERUN_PY = _REPO / "services" / "webhook" / "rerun.py"
_RECONCILER_PY = _REPO / "services" / "webhook" / "check_run_reconciler.py"
_AUTOPAUSE_PY = _SHARED_DIR / "personas" / "code_reviewer" / "autopause.py"
_ELDER_DISPATCH_PY = _SHARED_DIR / "personas" / "code_reviewer" / "dispatch.py"

_TROUBLESHOOTING_GH_URL = (
    "https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md"
)


def _parse_ast(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _module_assign_value(tree: ast.Module, name: str) -> ast.expr:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name and node.value:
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


def _env_int_default(path: Path, const_name: str) -> int:
    expr = _module_assign_value(_parse_ast(path), const_name)
    if isinstance(expr, ast.Call) and expr.args:
        inner = expr.args[0]
        if isinstance(inner, ast.Call) and len(inner.args) >= 2:
            return int(ast.literal_eval(inner.args[1]))
    raise ValueError(f"Could not extract int(os.getenv(..., default)) for {const_name}")


def _extract_section(markdown: str, heading: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)",
        re.M | re.S,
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
    low_pct = int(round(_literal_const(_DISPATCHER_PY, "_LOW_BUDGET_FRACTION") * 100))
    if f"{low_pct}%" not in doc_text:
        errors.append(f"missing {low_pct}% rate-limit deferral threshold")
    hold_minutes = _env_int_default(_RECONCILER_PY, "_STUCK_IN_PROGRESS_MAX_AGE_MINUTES")
    poll_seconds: int = _literal_const(_RERUN_PY, "_COMMAND_HOLD_POLL_SECONDS")
    if f"{hold_minutes}-minute" not in doc_text or f"{poll_seconds} seconds" not in doc_text:
        errors.append(f"missing hold cap ({hold_minutes}m) or poll interval ({poll_seconds}s)")
    pushes: int = _literal_const(_AUTOPAUSE_PY, "_DEFAULT_PUSHES")
    window: int = _literal_const(_AUTOPAUSE_PY, "_DEFAULT_WINDOW_MINUTES")
    if f"{pushes} pushes" not in doc_text or f"{window} minutes" not in doc_text:
        errors.append(f"missing autopause threshold ({pushes} pushes in {window} minutes)")
    return errors


def _validate_troubleshooting_doc(doc_text: str) -> list[str]:
    return (
        _check_allowlist_and_refusals(doc_text)
        + _check_accept_removal_doc(doc_text)
        + _check_diff_too_large_doc(doc_text)
        + _check_autofix_and_ask_doc(doc_text)
        + _check_budget_hold_and_autopause_doc(doc_text)
    )


def _validate_runbook_queued_feedback(runbook_text: str) -> list[str]:
    errors: list[str] = []
    stale_claim = '| `/grug improve` answered "Elder is already reviewing'
    if stale_claim in runbook_text:
        errors.append("stale runbook claim: /grug improve does not post queued reply")
    row_match = re.search(
        r"^\|[^\n]*Elder is already reviewing[^\n]*$",
        runbook_text,
        re.M,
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
    """All 9 error categories in docs/TROUBLESHOOTING.md stay in sync with live code."""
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
