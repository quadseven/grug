"""Checked committable suggestions (#1149, part of #1143).

A ```suggestion block replaces the anchored line in one click, so every block
must change that line and, for Python, leave the file parseable. These tests
pin the three sources (the model's field, a promoted prose fix, ruff's own
fix) and the dispatch seam that renders the result.
"""
from __future__ import annotations

import ast
import shutil

import pytest

import personas.code_reviewer.lint as lint_mod
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.lint import _map_results
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.suggestion import (
    _replaces_the_line,
    checked_suggestion,
    ruff_fix_line,
)

_NULL_DEREF_FILE = (
    "def pick(options, wanted):\n"
    "    option = next(o for o in options if o.name == wanted)\n"
    "    return option.value\n"
)
_NULL_DEREF_MESSAGE = (
    "next() raises StopIteration when nothing matches; pass a default and "
    "guard the None: `option = next((o for o in options if ...), None)`"
)


def _finding(
    message: str = "m", suggestion: str | None = None, *,
    file: str = "app/pick.py", line: int = 2, rule: str = "null-deref",
) -> Finding:
    return Finding(
        file=file, line=line, severity="high", rule_name=rule,
        message=message, suggestion=suggestion,
    )


def _added_diff(path, text):
    lines = text.splitlines()
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
    )


def test_prose_replacement_is_promoted_to_suggestion():
    """The live miss: the exact one-line fix sat in the message as a code
    span, the suggestion field was empty, and no block was offered."""
    out = checked_suggestion(_finding(_NULL_DEREF_MESSAGE), 2, _NULL_DEREF_FILE)
    assert out == "    option = next((o for o in options if ...), None)"


def test_suggestion_that_breaks_parse_renders_as_prose():
    """A one-click commit must never leave a Python file unparseable."""
    broken = _finding(suggestion="    option = next((o for o in options, None)")
    assert checked_suggestion(broken, 2, _NULL_DEREF_FILE) is None

    evaluation = CodeReviewEvaluation(
        findings=(broken,), conclusion="failure", degraded_reason=None,
    )
    result, _ = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
        file_contents={"app/pick.py": _NULL_DEREF_FILE},
        diff_text=_added_diff("app/pick.py", _NULL_DEREF_FILE),
    )
    assert result is not None
    body = result.comments[0].body
    assert "```suggestion" not in body
    assert "next((o for o in options, None)" in body


@pytest.mark.parametrize(("text", "line", "candidate"), [
    ('spec = {\n    "query": "count(results)",\n    "window": 5,\n}\n', 2,
     "    # pages = load_pages()"),
    ("ending = '\\n'\nlines.append(value + ending)\n", 1,
     "lines.append(value + ending)"),
    ("count = load_count()\n", 1, "total = load_count()"),
    ("pending.append(value)\nunrelated.clear()\n", 1, "unrelated.clear()"),
    ("pending.append(value)\n", 1, "pending.clear()"),
])
def test_parseable_replacement_for_a_different_python_line_stays_as_prose(
    text, line, candidate,
):
    path = "app/t.py"
    finding = _finding(suggestion=candidate, file=path, line=line)
    lines = text.splitlines()
    ast.parse("\n".join(lines[:line - 1] + [candidate] + lines[line:]))
    assert checked_suggestion(finding, line, text) is None
    result, _ = cr_dispatch.build_review_result(
        CodeReviewEvaluation(findings=(finding,), conclusion="failure"),
        head_sha="a" * 40, event="COMMENT", file_contents={path: text},
        diff_text=_added_diff(path, text),
    )
    body = result.comments[0].body
    assert "```suggestion" not in body
    assert candidate.strip() in body


def test_same_call_can_change_arguments():
    text = "pending . append(value)\n"
    finding = _finding(suggestion="pending.append(normalize(value))", line=1)
    assert checked_suggestion(finding, 1, text) == "pending.append(normalize(value))"


def test_inline_suggestion_requires_the_hunk_line_to_match_head_text():
    path = "app/t.py"
    finding = _finding(suggestion="count = 3", file=path, line=1)
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    diff += "@@ -1 +1 @@\n-count = 0\n+count = 1\n"
    result, _ = cr_dispatch.build_review_result(
        CodeReviewEvaluation(findings=(finding,), conclusion="failure"),
        head_sha="a" * 40, event="COMMENT", file_contents={path: "count = 2\n"},
        diff_text=diff,
    )
    body = result.comments[0].body
    assert "```suggestion" not in body
    assert "count = 3" in body


def test_ruff_safe_fix_becomes_suggestion():
    """Ruff's safe one-line fix rides through lint mapping and the check."""
    text = "def read(cfg):\n    return getattr(cfg, \"name\")\n"
    results = [{
        "filename": "/work/grug-lint-x/app/read.py",
        "code": "B009",
        "message": "Do not call `getattr` with a constant attribute value",
        "location": {"row": 2, "column": 12},
        "fix": {
            "applicability": "safe",
            "message": "Replace `getattr` with attribute access",
            "edits": [{
                "content": "cfg.name",
                "location": {"row": 2, "column": 12},
                "end_location": {"row": 2, "column": 32},
            }],
        },
    }]
    (finding,) = _map_results(
        results, "/work/grug-lint-x/", {"app/read.py": {2}}, {"app/read.py": text},
    )
    assert finding.suggestion == "    return cfg.name"
    assert checked_suggestion(finding, 2, text) == "    return cfg.name"


def test_real_ruff_safe_fix_becomes_suggestion(monkeypatch):
    """The hand-built JSON above mirrors ruff's output; this runs the pinned
    ruff binary itself, so a ruff release that renames `applicability` or
    stops marking B009 safe fails here instead of silently offering no block.
    """
    if shutil.which("ruff") is None:
        pytest.fail("ruff is not on PATH; make webhook-test installs it")
    monkeypatch.setattr(lint_mod, "_ENABLED", True)
    text = "def read(cfg):\n    return getattr(cfg, \"name\")\n"
    hunk = DiffHunk(
        file_path="app/read.py", new_start=1, new_lines=frozenset(),
        body="@@ -0,0 +1,2 @@\n+def read(cfg):\n+    return getattr(cfg, \"name\")\n",
    )
    findings = [f for f in lint_mod.scan_ruff((hunk,), {"app/read.py": text})
                if "B009" in f.message]
    if not findings:
        pytest.skip("installed ruff reports no B009 finding for getattr with a "
                    "constant attribute; the ruff behaviour this test relies "
                    "on is absent in this ruff version (grug#1715)")
    (finding,) = findings
    assert finding.suggestion == "    return cfg.name"
    assert checked_suggestion(finding, 2, text) == "    return cfg.name"


def test_ruff_unsafe_or_multiline_fix_is_not_offered():
    line = "    return getattr(cfg, \"name\")"
    edit = {
        "content": "cfg.name",
        "location": {"row": 2, "column": 12},
        "end_location": {"row": 2, "column": 32},
    }
    assert ruff_fix_line({"applicability": "unsafe", "edits": [edit]}, 2, line) is None
    spans_lines = dict(edit, end_location={"row": 3, "column": 1})
    assert ruff_fix_line({"applicability": "safe", "edits": [spans_lines]}, 2, line) is None
    assert ruff_fix_line(None, 2, line) is None


def test_unchanged_line_is_not_offered():
    """A block identical to the anchored line is a no-op commit."""
    same = _finding(suggestion="    return option.value")
    assert checked_suggestion(same, 3, _NULL_DEREF_FILE) is None
    # Unindented echo of the same line is still the same line.
    assert checked_suggestion(_finding(suggestion="return option.value", line=3), 3, _NULL_DEREF_FILE) is None


def test_prose_span_for_another_statement_is_not_promoted():
    """A span that does not open with the anchored line's target or keyword
    is not a rewrite of that line."""
    msg = "guard it with `if option is None: return None` first"
    assert checked_suggestion(_finding(msg), 2, _NULL_DEREF_FILE) is None
    two_spans = "use `option = None` or `option = next(iter(options))`"
    assert checked_suggestion(_finding(two_spans), 2, _NULL_DEREF_FILE) is None
    prefix_only = "`optional = 1`"
    assert checked_suggestion(_finding(prefix_only), 2, _NULL_DEREF_FILE) is None


def test_no_file_text_offers_no_block():
    assert checked_suggestion(_finding(suggestion="x = 1"), 2, "") is None


def test_dispatch_inline_body_carries_checked_suggestion_block():
    """The dispatch seam: the promoted fix lands as a committable block in
    the posted inline body, and the posted findings keep their identity."""
    finding = _finding(_NULL_DEREF_MESSAGE)
    evaluation = CodeReviewEvaluation(
        findings=(finding,), conclusion="failure", degraded_reason=None,
    )
    result, posted = cr_dispatch.build_review_result(
        evaluation, head_sha="a" * 40, event="COMMENT",
        file_contents={"app/pick.py": _NULL_DEREF_FILE.replace("\n", "\r\n")},
        diff_text=_added_diff("app/pick.py", _NULL_DEREF_FILE),
    )
    assert result is not None
    assert posted == (finding,)
    body = result.comments[0].body
    assert (
        "```suggestion\n    option = next((o for o in options if ...), None)\n```"
        in body
    )


def test_backslash_continued_line_offers_no_block():
    """Replacing only the first physical line of a continued statement leaves
    its tail as a separate statement that can still parse, so no block."""
    text = "total = 1 + \\\n    2\n"
    finding = _finding(suggestion="total = 5", line=1, file="app/t.py", rule="x")
    assert checked_suggestion(finding, 1, text) is None


@pytest.mark.parametrize(("text", "candidate"), [
    # A trailing backslash joins the next line: `x = f(y)`.
    ("x = 1\n(y)\n", "x = f\\"),
    # An unclosed triple quote runs to the `\"\"\"` in the next line's comment.
    ('x = 1\ns = "a"  # """\n', 'x = """'),
])
def test_candidate_that_swallows_the_next_line_offers_no_block(text, candidate):
    """The replaced file parses, but only because the candidate left a
    statement open that the next line closes, so the commit rewrites two
    lines while the block shows one."""
    finding = _finding(suggestion=candidate, line=1, file="app/t.py", rule="x")
    replaced = candidate + "\n" + text.splitlines()[1] + "\n"
    ast.parse(replaced)
    assert checked_suggestion(finding, 1, text) is None


def test_open_candidate_for_an_open_line_is_still_checked_by_parse():
    """Rewriting the head of a bracketed statement keeps the bracket open;
    that is a real one-line fix, and the parse check covers it."""
    text = "total = add(1,\n    2)\n"
    finding = _finding(suggestion="total = mul(1,", line=1, file="app/t.py", rule="x")
    assert checked_suggestion(finding, 1, text) == "total = mul(1,"


def test_empty_suggestion_field_does_not_fall_back_to_prose():
    """A suggestion field the model filled, even with nothing usable, is the
    model's answer: the prose span is only read when the field is None."""
    blank = _finding(_NULL_DEREF_MESSAGE, suggestion="")
    assert checked_suggestion(blank, 2, _NULL_DEREF_FILE) is None
    fenced = _finding(_NULL_DEREF_MESSAGE, suggestion="```\nx\n```")
    assert checked_suggestion(fenced, 2, _NULL_DEREF_FILE) is None


def test_prose_span_echoing_the_anchored_line_is_not_offered():
    """A message quoting the flagged line itself is not a fix."""
    msg = "this raises: `option = next(o for o in options if o.name == wanted)`"
    assert checked_suggestion(_finding(msg), 2, _NULL_DEREF_FILE) is None


@pytest.mark.parametrize("parse_error", [RecursionError, MemoryError])
@pytest.mark.parametrize("failed_parse", [1, 2])
def test_parser_resource_error_offers_no_block(monkeypatch, parse_error, failed_parse):
    parse = ast.parse
    calls = 0

    def fail_parse(source):
        nonlocal calls
        calls += 1
        if calls == failed_parse:
            raise parse_error
        return parse(source)

    monkeypatch.setattr("personas.code_reviewer.suggestion.ast.parse", fail_parse)
    finding = _finding(suggestion="option = None")
    assert checked_suggestion(finding, 2, _NULL_DEREF_FILE) is None


@pytest.mark.parametrize(("text", "line", "candidate"), [
    # A JSON "\\udcff" escape decodes to a lone surrogate in the field.
    (_NULL_DEREF_FILE, 2, 'option = "\udcff"'),
    # The anchored line itself carries one; the open candidate tokenizes it.
    ('x = "\udcff"\ny = 1\n', 1, "x = f(1,"),
])
def test_unencodable_line_offers_no_block_instead_of_raising(text, line, candidate):
    """The open-statement guard runs before the parse check's try; a line
    the tokenizer cannot encode must not crash the review."""
    finding = _finding(suggestion=candidate, line=line, file="app/t.py", rule="x")
    assert checked_suggestion(finding, line, text) is None


# mod-overseer PR 1083: the "Fix (one-click, line-exact)" block held this
# English sentence for a C++ line. Only Python files are parse-checked, so
# one click would have replaced code with prose.
_CPP_FILE = (
    "void GearReadItemSpells(Item const& spell, Resolved& resolved)\n"
    "{\n"
    "    GearReadOneEquipSpell(spell.effects, resolved);\n"
    "}\n"
)
_PR_1083_PROSE = (
    "In GearReadItemSpells, call GearReadOneEquipSpell and set "
    "resolved.unresolved = true when it returns false; the caller should "
    "check the result. So speaks Grug."
)


def _cpp_finding(suggestion: str) -> Finding:
    return _finding(
        suggestion=suggestion, file="src/overseer_decisions.cpp", line=3,
        rule="dead-code",
    )


def test_prose_suggestion_on_a_non_python_file_offers_no_block():
    assert checked_suggestion(_cpp_finding(_PR_1083_PROSE), 3, _CPP_FILE) is None


@pytest.mark.parametrize("prose", [
    "So speaks Grug.",
    "Check the result and set the flag when it fails",
    "set it only when the call returns false",
])
def test_prose_shapes_on_a_non_python_file_offer_no_block(prose):
    assert checked_suggestion(_cpp_finding(prose), 3, _CPP_FILE) is None


@pytest.mark.parametrize("code", [
    # Stopwords inside a string literal or a trailing comment are not prose.
    'GearReadOneEquipSpell(spell.effects, resolved); Log("set the flag when it fails and then call it");',
    # Wrapping the line's own call in a new statement is a rewrite of it.
    "if (!GearReadOneEquipSpell(spell.effects, resolved)) return; // the and when",
])
def test_real_code_line_on_a_non_python_file_is_still_offered(code):
    assert checked_suggestion(_cpp_finding(code), 3, _CPP_FILE) == "    " + code


def test_a_block_that_starts_somewhere_the_line_does_not_is_refused():
    """#709, live 2026-12-06: valid C++ that is not a rewrite of its line.
    The call on line 3 disappears and an unrelated `ok` takes its place, so
    one click would delete the call. The fix renders as prose instead."""
    code = "if (!ok) resolved.unresolved = true;"
    assert checked_suggestion(_cpp_finding(code), 3, _CPP_FILE) is None


def test_the_wrap_check_matches_the_call_whole():
    """The escape hatch for a wrapped call names that call: `log(msg);` read
    as `catalog(msg)` is a different call that one click would commit."""
    line = "    GearReadOneEquipSpell(spell.effects, resolved);"
    wrap = "if (!GearReadOneEquipSpell(spell.effects, resolved)) return;"
    assert _replaces_the_line(line, wrap)
    assert not _replaces_the_line("    log(msg);", "if (!catalog(msg)) return;")
    assert not _replaces_the_line("    log(msg);", "catalog(msg);")


def test_prose_fix_on_a_markdown_file_is_still_offered():
    """A one-line fix to a document is prose by nature; only the sign-off
    is refused there."""
    text = "# Setup\n\nRun the installer and set the path.\n"
    fix = "Run the installer, then set the path in the shell profile."
    finding = _finding(suggestion=fix, file="docs/SETUP.md", line=3, rule="typo")
    assert checked_suggestion(finding, 3, text) == fix
    signed = _finding(suggestion=fix + " So speaks Grug.", file="docs/SETUP.md",
                      line=3, rule="typo")
    assert checked_suggestion(signed, 3, text) is None


# #709, live after #1880: blocks on non-Python lines that were not rewrites of
# the anchored line. Each one would commit garbage in one click.
_YAML_FILE = (
    "volumeMounts:\n"
    "  - {name: fleet-agents, mountPath: /opt/rex-fleet/agents, readOnly: true}\n"
    "\n"
    "  privileged: true\n"
)


def _yaml_finding(suggestion: str, line: int) -> Finding:
    return _finding(suggestion=suggestion, file="deploy/deployments.yaml", line=line, rule="x")


@pytest.mark.parametrize("candidate, line", [
    ("t=", 2),                                   # a mount became t=
    ("remove the comment lines entirely", 4),    # an instruction
    ("path: /run", 4),                           # an unrelated key
    ("if addr not in current: pending.pop(addr, None)", 3),  # blank line
])
def test_a_non_python_block_that_is_not_a_rewrite_of_its_line_is_refused(candidate, line):
    assert checked_suggestion(_yaml_finding(candidate, line), line, _YAML_FILE) is None


def test_a_placeholder_ellipsis_in_a_code_file_is_refused():
    text = "#!/bin/bash\ncurl --max-time 60 https://example.test/x\n"
    finding = _finding(suggestion="curl --max-time 600 ...", file="bin/fetch", line=2, rule="x")
    assert checked_suggestion(finding, 2, text) is None
    quoted = _finding(suggestion='curl --max-time 600 "https://example.test/..."', file="bin/fetch",
                      line=2, rule="x")
    assert checked_suggestion(quoted, 2, text) == 'curl --max-time 600 "https://example.test/..."'


def test_a_real_rewrite_on_a_non_python_line_is_still_offered():
    fixed = "  - {name: fleet-agents, mountPath: /opt/rex-fleet/agents, readOnly: false}"
    assert checked_suggestion(_yaml_finding(fixed, 2), 2, _YAML_FILE) == fixed


def test_an_ellipsis_in_a_document_is_not_a_placeholder():
    text = "# Notes\n\nWait for the build to finish.\n"
    fix = "Wait for the build to finish... then deploy."
    finding = _finding(suggestion=fix, file="docs/NOTES.md", line=3, rule="typo")
    assert checked_suggestion(finding, 3, text) == fix


# #709, live 2026-12-06 after #1971: infra's fleet scripts are Python with no
# .py suffix, so the anchor and parse checks never ran on them, and blocks on
# files with no parser at all changed the line's first token.
_SHEBANG_FILE = (
    "#!/usr/bin/env python3\n"
    "def scoreboard():\n"
    "    try:\n"
    "        data = json.loads(raw)\n"
    "    except (OSError, ValueError):\n"
    "        return None\n"
    "    return data\n"
)


def _bin_finding(suggestion: str, line: int) -> Finding:
    return _finding(suggestion=suggestion, file="bin/crush-health", line=line, rule="x")


def test_a_statement_beside_the_line_is_refused_on_a_shebang_python_file():
    """`data = json.loads(raw)` was replaced by the except clause
    that belongs on the next line, and one click would commit it."""
    clause = "    except (OSError, json.JSONDecodeError):"
    assert checked_suggestion(_bin_finding(clause, 4), 4, _SHEBANG_FILE) is None


def test_the_parse_check_runs_without_a_python_suffix():
    """A file that only the shebang calls Python is still parse-checked."""
    broken = "        data = json.loads(raw, cls="
    assert checked_suggestion(_bin_finding(broken, 4), 4, _SHEBANG_FILE) is None


def test_prose_on_a_shebang_python_file_is_refused():
    prose = "use delete=True so the handle closes and removes the file, or unlink it in the except block too"
    assert checked_suggestion(_bin_finding(prose, 4), 4, _SHEBANG_FILE) is None


def test_the_sign_off_is_refused_on_a_shebang_python_file():
    """A comment line parses in a Python file, so only the prose test keeps
    the review's own sign-off out of a one-click commit there."""
    text = "#!/usr/bin/env python3\n# note\ndef f():\n    return 1\n"
    finding = _finding(suggestion="# So speaks Grug.", file="bin/fleet-tool", line=2, rule="x")
    assert checked_suggestion(finding, 2, text) is None


def test_a_real_rewrite_on_a_shebang_python_file_is_still_offered():
    fix = "        data = json.loads(raw) if raw else {}"
    assert checked_suggestion(_bin_finding(fix, 4), 4, _SHEBANG_FILE) == fix


@pytest.mark.parametrize("text, line, candidate", [
    # a setting became a comment about itself. The identifiers
    # still overlap, so only the first-token test refuses it.
    ('MAX_PER_DAY=24\n', 1, "# Escalation crusher: MAX_PER_DAY raised to 24 overnight"),
    # a comment became prose that would commit in its place.
    ("# The scan server takes 8080 from the Rex agent pods only\n", 1,
     "verify the target pods carry the labels the NetworkPolicy selects on"),
    # a mapping key became a list entry.
    ("  path: /run/scanner\n", 1, "  - {name: scanner}"),
])
def test_a_block_that_does_not_start_the_line_does_not_replace_it(text, line, candidate):
    finding = _finding(suggestion=candidate, file="deploy/fleet.yaml", line=line, rule="x")
    assert checked_suggestion(finding, line, text) is None


def test_a_comment_still_replaces_a_comment_on_a_file_with_no_parser():
    text = "# 2026-12-04: six left queued escalations waiting overnight\n"
    fix = "# six left queued escalations waiting overnight: raised 6 to 24 on 2026-12-04"
    finding = _finding(suggestion=fix, file="conf/crushers/sol.conf", line=1, rule="x")
    assert checked_suggestion(finding, 1, text) == fix


@pytest.mark.parametrize("path, text, fix", [
    # The whole line is one whitespace-delimited token, so changing the
    # value changes that token even though the setting is the same.
    ("conf/limits.conf", "MAX_PER_DAY=24\n", "MAX_PER_DAY=48"),
    ("bin/retry.sh", "#!/bin/bash\nretries=3\n", "retries=5"),
    ("src/counter.cpp", "count+=1;\n", "count+=2;"),
])
def test_a_no_space_assignment_still_replaces_its_own_line(path, text, fix):
    line = text.count("\n")
    finding = _finding(suggestion=fix, file=path, line=line, rule="x")
    assert checked_suggestion(finding, line, text) == fix


@pytest.mark.parametrize("candidate", [
    # A different setting, even one whose value names the anchored setting.
    "OTHER_LIMIT=MAX_PER_DAY",
    # A comparison is not an assignment to the anchored setting.
    "MAX_PER_DAY==48",
])
def test_a_no_space_line_for_another_target_is_refused(candidate):
    finding = _finding(suggestion=candidate, file="conf/limits.conf", line=1, rule="x")
    assert checked_suggestion(finding, 1, "MAX_PER_DAY=24\n") is None


def test_an_augmented_assignment_is_not_replaced_by_a_plain_one():
    finding = _finding(suggestion="count=2;", file="src/counter.cpp", line=1, rule="x")
    assert checked_suggestion(finding, 1, "count+=1;\n") is None
