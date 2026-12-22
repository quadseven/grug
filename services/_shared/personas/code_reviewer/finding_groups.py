"""One review thread per finding, however many lines it is reported on (#2307).

A reviewer can report one finding on many lines of a file: live, one missing
timeout became 37 threads with the same text, and each thread wants an answer
before the pull request merges. The dedup key is (file, line, rule), so a
repeat on another line of the same review counts as new.

`group_findings` merges the findings of one review that share file, rule and
message, line numbers in the message aside, into one finding that names every
line in `Finding.reported_lines`. Only the threads are grouped: the caller's
evaluation, its verdict and its finding count keep every finding.

Pure: no I/O. A review without a diff groups the same way and puts the thread
on the group's first line.
"""
from __future__ import annotations

import re
from dataclasses import replace

from personas.code_reviewer.diff_parser import DiffParseError, added_lines, parse_diff
from personas.code_reviewer.line_refs import without_line_numbers
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.repo_config import _SEVERITY_RANK
from personas.code_reviewer.suggestion import diff_right_side

# Single-backtick inline code, the way a message quotes the code it is about.
_CODE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_CALL = re.compile(r"\w\(")
_IDENTIFIER = re.compile(r"[A-Za-z_]\w{2,}")

_GroupKey = tuple[str, str, str, str | None]


def group_findings(
    findings: tuple[Finding, ...], diff_text: str = "",
) -> tuple[Finding, ...]:
    """`findings` with each group of repeats merged into one, in the order
    each group first appears. A finding reported once is returned unchanged."""
    groups: dict[_GroupKey, list[Finding]] = {}
    for f in findings:
        key = (f.file, f.rule_name, without_line_numbers(f.message, f.file),
               f.complexity_function)
        groups.setdefault(key, []).append(f)
    if len(groups) == len(findings):
        return findings
    visible, changed = _diff_lines(diff_text)
    return tuple(
        members[0] if len(members) == 1
        else _merged(members, visible.get(path, {}), changed.get(path, {}))
        for (path, *_), members in groups.items()
    )


def _merged(
    members: list[Finding], visible: dict[int, str], changed: dict[int, str],
) -> Finding:
    """One finding for the group: the text of the member on the thread's line,
    else of the most severe member, at the group's highest severity."""
    lines = tuple(sorted({f.line for f in members}))
    worst = max(members, key=lambda f: _SEVERITY_RANK[f.severity])
    anchor = _thread_line(worst.message, lines, visible, changed)
    spokesman = next((f for f in members if f.line == anchor), worst)
    return replace(
        spokesman,
        line=anchor,
        severity=worst.severity,
        origins=tuple(dict.fromkeys(o for f in members for o in f.origins)),
        reported_lines=lines if len(lines) > 1 else (),
    )


def _thread_line(
    message: str, lines: tuple[int, ...],
    visible: dict[int, str], changed: dict[int, str],
) -> int:
    """Where the thread sits: a line of the group that holds code the message
    quotes, else a changed line of the file that does, else the first line."""
    quoted = _quoted_code(message)
    for candidates in ({n: visible.get(n, "") for n in lines}, changed):
        for code in quoted:
            for number in sorted(candidates):
                if code.search(" ".join(candidates[number].split())):
                    return number
    return lines[0]


def _quoted_code(message: str) -> list[re.Pattern[str]]:
    """Patterns for the code the message quotes, longest quote first.

    A quoted call names a place, while a bare name is often the very thing
    the message says is missing (`timeout`), so bare names count only when no
    call is quoted. `name()` stands for a call with any arguments."""
    spans = {" ".join(s.split()) for s in _CODE_SPAN.findall(message)}
    named = [s for s in spans if _IDENTIFIER.search(s)]
    calls = [s for s in named if _CALL.search(s)]
    return [
        _as_pattern(s) for s in sorted(calls or named, key=lambda s: (-len(s), s))
    ]


def _as_pattern(code: str) -> re.Pattern[str]:
    """`code` as whole words, so `open()` does not match `urlopen(...)`."""
    code = code[:-1] if code.endswith("()") else code
    before = r"(?<!\w)" if re.match(r"\w", code) else ""
    after = r"(?!\w)" if re.search(r"\w\Z", code) else ""
    return re.compile(before + re.escape(code) + after)


def _diff_lines(
    diff_text: str,
) -> tuple[dict[str, dict[int, str]], dict[str, dict[int, str]]]:
    """(visible, changed): each file's new-side lines the diff shows, and the
    added ones among them. Both empty for no diff or one the parser refuses."""
    try:
        hunks = parse_diff(diff_text)
    except DiffParseError:
        return {}, {}
    visible = {
        path: {n: text for view in views for n, text in view.right_lines.items()}
        for path, views in diff_right_side(diff_text).items()
    }
    changed: dict[str, dict[int, str]] = {}
    for hunk in hunks:
        changed.setdefault(hunk.file_path, {}).update(added_lines(hunk))
    return visible, changed
