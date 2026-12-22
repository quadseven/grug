"""Checked one-line fixes for committable suggestion blocks (#1149, part of #1143).

A GitHub ```suggestion block replaces the single anchored line in one click.
That makes it the fastest fix a lane agent or an author can take, and also
the most dangerous: nothing used to check that the offered line still parses
once applied, so a one-click commit could break the file.

Measured 2026-10-12: 7 of 85 bot threads (8%) carried a block. The model
fills the optional `suggestion` field rarely, while real findings still spell
the exact one-line fix out in prose (a null-deref finding gave
`option = next((o for o in options if ...), None)` with no block).

`checked_suggestion` is the single gate every block passes through:

  (a) the finding's own single-line suggestion, kept only if it changes the
      anchored line and, for a file that is Python by suffix or by its
      shebang, keeps its recognizable anchor and parses;
  (b) when there is none, the message's ONE inline code span, promoted only
      if it starts with the anchored line's assignment target or leading
      statement keyword, and it passes the same check;
  (c) ruff findings carry ruff's own fix as their suggestion when that fix
      is marked safe and confined to the anchored line (`ruff_fix_line`,
      used by lint.py), then pass the same check as (a).

Every block passes the prose test first, in any file (the review's "So speaks
Grug." sign-off, or three or more distinct common English words outside string
literals and the comment tail): a shebang file is Python for the parse check
and still has prose in its comments. Live instance: mod-overseer PR 1083
offered a one-click block that would have replaced a C++ line with the sentence
describing the fix. Document formats (markdown, rst, plain text) are exempt
from the word count, since a fix there is prose by nature; the sign-off is
refused anywhere.

A file that is Python by suffix or shebang is then parse-checked: it keeps its
recognizable anchor and parses with the line replaced. Every other file gets
the two rewrite tests instead: the line must have identifiers the candidate
shares (`_not_a_rewrite_of`) and start with the line's own first token
(`_replaces_the_line`), so a comment cannot take a code line's place, code
cannot take a comment's, and a statement cannot begin where the line it
replaces does not.

Words are not code (#709). The parser and the first-token test both miss an
instruction that sits where any words are legal, so these are refused in every
file, one line or several:

  * a line inside a triple-quoted string, a comment line or a document line
    that keeps under half of the words it replaces (`_rewrites_the_text`),
    since a sentence parses there whatever it says;
  * a comment of four or more words that the replaced lines do not have
    (`_adds_a_note`): "replace with the value from the ticket" beside a line
    of code speaks to the author, and no check can tell it from a remark;
  * a run of plain words in a file with no parser (`_holds_an_instruction`),
    and a string that is only `...` (`_stands_in`).

Multi-line spans (#1759). `checked_span_suggestion` extends the gate to a
bounded local rewrite: the finding's suggestion holds two to six lines and
replaces the Python statement that contains the anchored line. GitHub anchors
such a comment with `start_line` and `line` on the same side, and every line
between them must be visible in ONE diff hunk with no deleted line between two
of them, so the span is checked against the PR diff (`diff_right_side`). A
span that leaves the hunk, crosses a deleted line, is longer than six lines or
sits in a file the gate cannot parse gets no block: the finding renders as
prose, never as a malformed suggestion. One line of the replacement must also
start where the span starts, and it must not repeat the line next to the span,
or the block is code for some other lines.

Pure: no I/O, no logging. A None answer means "render the fix as prose",
which is what every finding did before this module existed.
"""
from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from personas.code_reviewer.diff_parser import DiffParseError, parse_diff
from personas.code_reviewer.persona import Finding

_PYTHON_SUFFIXES = (".py", ".pyi")
# Python with no Python suffix. infra's fleet scripts (`bin/crush-health`,
# `bin/watch-file`, `bin/stale-claims`) carry `#!/usr/bin/env python3` and no
# `.py`, so until #709's 2026-12-06 live read they were the one class of file
# whose blocks were never anchor- or parse-checked: `data = json.loads(raw)`
# was replaced by an `except (...)` clause and committed in one click.
_SHEBANG_PYTHON = re.compile(r"^#![^\n]*\bpython[0-9.]*\b")

# Single-backtick inline code spans. A double-backtick span or a fenced block
# is not a one-line replacement the message is offering, so neither counts.
_CODE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")

# `name = ...`, `obj.attr: T = ...`, `x += ...`. Captures the target only.
_ASSIGN_TARGET = re.compile(
    r"^([A-Za-z_][\w.]*(?:\[[^\]]*\])?)\s*(?::[^=]+)?(?:[-+*/%&|^@]|//|>>|<<|\*\*)?=(?!=)"
)
_LEADING_WORD = re.compile(r"^([A-Za-z_]\w*)")
_CALL_HEAD = re.compile(r"^([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)\s*\(")
# The first whitespace-delimited token of a line: `-`, `#`, `MAX_PER_DAY=24`,
# `await`, `data`.
_FIRST_TOKEN = re.compile(r"^\s*(\S+)")
_FIRST_WORD = re.compile(r"^(?:\w+|\W)")
_NO_SPACE = re.compile(r"\s+")

# Prose detection for files the gate cannot parse-check (mod-overseer PR
# 1083). The sign-off closes every review message, so it never belongs in
# code. The stopwords are common in English instructions and rare as bare
# words in code; three distinct ones outside strings and comments is prose.
_SIGN_OFF = "so speaks grug"
_PROSE_STOPWORDS = frozenset({
    "the", "and", "when", "it", "only", "should", "call", "set", "in", "of",
    "for", "then",
})
_PROSE_STOPWORD_MIN = 3
# Document formats, where a one-line fix is itself prose. Not .txt:
# CMakeLists.txt is build code (same call as verify._PROSE_SUFFIXES).
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")
_STRING_LITERAL = re.compile(
    r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`[^`\n]*`"""
)
_COMMENT_TAIL = re.compile(r"(?://|/\*|#).*$")
# A bare word: not part of a dotted name and not the name of a call, so
# `set(item)` and `obj.then` stay code.
_BARE_WORD = re.compile(r"(?<![\w.])([A-Za-z]+)(?![\w(])")


def checked_suggestion(
    finding: Finding, anchored_line: int, file_text: str,
    *, expected_line: str | None = None, hunks: tuple[HunkView, ...] | None = None,
) -> str | None:
    """The exact replacement for `anchored_line` (1-based) in `file_text`,
    or None when no fix survives the checks. See the module docstring."""
    lines = file_text.splitlines()
    if not 1 <= anchored_line <= len(lines):
        return None
    original = lines[anchored_line - 1]
    if expected_line is not None and original != expected_line:
        return None
    if hunks is not None and not any(
        view.matches(anchored_line, [original]) for view in hunks
    ):
        return None
    # A filled field, even blank or fenced, is the model's own answer; the
    # prose span is read only when the field is None. A span that merely
    # quotes the anchored line is dropped by the unchanged-line check below.
    if finding.suggestion is not None:
        candidate = _single_line(finding.suggestion)
    else:
        candidate = _promoted_from_prose(finding.message, original)
    if candidate is None:
        return None
    candidate = _with_indent_of(candidate, original)
    if candidate.rstrip() == original.rstrip():
        return None
    if _reads_as_prose(candidate, finding.file):
        # The sign-off and English sentences belong in the prose Fix, never in
        # a block, in any file: a shebang file is Python for the parse check
        # and still has prose in its comments.
        return None
    return candidate if _is_code_for_the_line(finding.file, lines, anchored_line, candidate) else None


def _is_code_for_the_line(path: str, lines: list[str], number: int, candidate: str) -> bool:
    """The rewrite tests for one line: Python by its parser, any other file by
    where the line starts and what it keeps."""
    original = lines[number - 1]
    python = _is_python(path, lines[0])
    if _speaks_to_the_author([original], [candidate], path, python=python):
        return False
    if not python:
        return not _not_a_rewrite_of(original, candidate, path) and _replaces_the_line(
            original, candidate,
        )
    if not (_same_python_anchor(original, candidate) and _still_parses(lines, number, candidate)):
        return False
    return number not in _string_text_lines(lines) or (
        _replaces_the_line(original, candidate) and _rewrites_the_text(original, candidate)
    )


def _is_python(path: str, first_line: str) -> bool:
    """Python by suffix, else by the shebang the file itself carries."""
    return path.endswith(_PYTHON_SUFFIXES) or bool(_SHEBANG_PYTHON.match(first_line))


def _replaces_the_line(original: str, candidate: str) -> bool:
    """True when the block starts where the line it replaces starts: the same
    first whitespace-delimited token, or the line's own call wrapped in a new
    statement (`GearReadOneEquipSpell(...)` -> `if (!GearRead...) return;`).

    Every other file the gate cannot parse-check relies on this and on the
    prose and identifier tests. Live 2026-12-06 (#709), after #1971: of the
    44 blocks on files with no Python suffix, 34 did not rewrite their line
    at all - `MAX_PER_DAY=24` became a comment about itself, a `#` comment
    became the instruction to verify instead, and a mapping key became a list
    entry. What survives this test is the residual the gate cannot see: a
    block that keeps the first token and changes its meaning."""
    before, after = original.strip(), candidate.strip()
    if not before or not after:
        return False
    left, right = _FIRST_TOKEN.match(before), _FIRST_TOKEN.match(after)
    if left is not None and right is not None and left.group(1) == right.group(1):
        return True
    # A no-space assignment is one whole token, so a value change changes
    # that token: `MAX_PER_DAY=24` to `MAX_PER_DAY=48` starts with the same
    # target and operator, which is where the line starts (#2128).
    head = _assignment_head(before)
    if head is not None and head == _assignment_head(after):
        return True
    # The wrap case: the line's own call, called whole, inside a new
    # statement. A substring test would let `log(msg)` be replaced by
    # `catalog(msg)`, a different call that one click would commit.
    call = _CALL_HEAD.match(_NO_SPACE.sub("", before))
    if call is None:
        return False
    return re.search(
        rf"(?<![\w.]){re.escape(call[1])}\(", _NO_SPACE.sub("", after)
    ) is not None


def _assignment_head(line: str) -> str | None:
    """The target and operator an assignment opens with, spaces removed, or
    None when the line is not an assignment. Keeping the operator in the
    head means `count+=1;` is not replaced by a plain `count=2;`, and the
    target pattern already refuses a comparison (`==`)."""
    match = _ASSIGN_TARGET.match(line)
    return _NO_SPACE.sub("", line[:match.end()]) if match else None


# Live 2026-11-28 to 12-03 (#709), after #1880: on non-Python files 55 of
# 116 posted blocks replaced a line with something that was not a rewrite of
# it. A blank line became a statement, `#!/bin/bash` became
# `curl --max-time 600 ...`, a YAML mount became `t=`, and a namespace label
# became "remove the comment lines entirely". One click commits any of them.
_PLACEHOLDER = re.compile(r"\.\.\.|\u2026")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def _not_a_rewrite_of(original: str, candidate: str, path: str) -> bool:
    """True when a candidate for a file the gate cannot parse cannot be a
    one-line rewrite of `original`: the anchored line is blank (the block
    would insert, not replace), the candidate elides code with `...` outside
    a string or opens or closes other brackets than the line does (code files
    only; both are prose in a document), or the line has identifiers and the
    candidate shares none of them."""
    if not original.strip():
        return True
    if not path.lower().endswith(_DOC_SUFFIXES) and (
        _PLACEHOLDER.search(_STRING_LITERAL.sub('""', candidate))
        or _net_brackets(original) != _net_brackets(candidate)
    ):
        return True
    before = set(_IDENTIFIER.findall(original))
    return bool(before) and not before & set(_IDENTIFIER.findall(candidate))


# What opens a comment, at the start of the line or after a space, so a URL, a
# shell `${name#prefix}` and `#` in a color do not. `//` divides in Python.
_COMMENT = re.compile(r"(?:^|(?<=\s))(?://|/\*|<!--|#(?!!))")
_PYTHON_COMMENT = re.compile(r"#(?!!)")
_COMMENT_LINE = re.compile(r"^\s*(?://|/\*|<!--|#(?!!))")
# A comment a tool reads. It belongs to the code, reason included.
_DIRECTIVE = re.compile(
    r"^\W*(?:noqa|nosec|type:|pragma|pylint|pyright|mypy|ruff|fmt:|isort|"
    r"eslint|prettier|ts-|shellcheck|yamllint|nolint|nosemgrep|codespell)",
    re.IGNORECASE,
)
_WORD = re.compile(r"[a-z][a-z0-9_]*")
_NOTE_MIN_WORDS = 4
# Four or more plain words in a row, one of them a word code does not use.
# `and`, `of` and `to` are left out: SQL and `for (const x of y)` use them.
_WORD_RUN = re.compile(r"(?<![\w.$-])[A-Za-z][A-Za-z']*(?: +[A-Za-z][A-Za-z']*){3,}")
_INSTRUCTION_WORDS = frozenset({
    "the", "an", "that", "so", "instead", "should", "must", "which", "your",
})
_STAND_IN = re.compile(r"""(["'`])\s*(?:\.\.\.|\u2026)\s*\1""")


def _speaks_to_the_author(
    original: Sequence[str], candidate: Sequence[str], path: str, *, python: bool,
) -> bool:
    """True when the candidate holds words for a reader, not a replacement
    for the original lines (see "Words are not code" in the module docstring)."""
    if path.lower().endswith(_DOC_SUFFIXES):
        return not _rewrites_the_text(" ".join(original), " ".join(candidate))
    if len(original) == len(candidate) == 1 and _COMMENT_LINE.match(original[0]):
        return not _rewrites_the_text(original[0], candidate[0])
    return (
        _adds_a_note(original, candidate, _PYTHON_COMMENT if python else _COMMENT)
        or _stands_in(original, candidate)
        or (
            not python and any(map(_holds_an_instruction, candidate))
            and not any(map(_holds_an_instruction, original))
        )
    )


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def _rewrites_the_text(original: str, candidate: str) -> bool:
    """True when free text keeps at least half of the words it replaces."""
    before = _words(original)
    return 2 * len(before & _words(candidate)) >= len(before)


def _code_and_comment(line: str, opener: re.Pattern[str]) -> tuple[str, str]:
    """`line` with its strings emptied, split where its comment opens."""
    bare = _STRING_LITERAL.sub('""', line)
    match = opener.search(bare)
    return (bare[:match.start()], bare[match.start():]) if match else (bare, "")


def _adds_a_note(
    original: Sequence[str], candidate: Sequence[str], opener: re.Pattern[str],
) -> bool:
    """True when a comment of four or more words is not a rewrite of one the
    original lines carry. A directive such as `noqa` is never a note."""
    before = [_code_and_comment(line, opener)[1] for line in original]
    return any(
        len(_words(note)) >= _NOTE_MIN_WORDS
        and not _DIRECTIVE.match(note)
        and not any(_words(old) and _rewrites_the_text(old, note) for old in before)
        for note in (_code_and_comment(line, opener)[1] for line in candidate)
    )


def _stands_in(original: Sequence[str], candidate: Sequence[str]) -> bool:
    """True when a string that is only `...` takes the place of a real one."""
    return any(map(_STAND_IN.search, candidate)) and not any(map(_STAND_IN.search, original))


def _holds_an_instruction(line: str) -> bool:
    """True when English runs through the code of `line`, outside its strings
    and comments: `exit once the lock is free`."""
    code, _ = _code_and_comment(line, _COMMENT)
    return any(
        _INSTRUCTION_WORDS & set(run.lower().split()) for run in _WORD_RUN.findall(code)
    )


def _string_text_lines(lines: list[str]) -> set[int]:
    """The lines of a Python file that a triple-quoted string covers."""
    covered: set[int] = set()
    opened: list[int] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
            if token.type == tokenize.STRING and token.string.endswith(('"""', "'''")):
                covered.update(range(token.start[0], token.end[0] + 1))
            elif token.type == tokenize.FSTRING_START:
                opened.append(token.start[0] if token.string.endswith(('"""', "'''")) else 0)
            elif token.type == tokenize.FSTRING_END and (first := opened.pop()):
                covered.update(range(first, token.end[0] + 1))
    except (tokenize.TokenError, SyntaxError, ValueError):
        # The caller parsed this file, so this is a tokenizer limit. What was
        # read up to it still counts.
        return covered
    return covered


def _net_brackets(line: str) -> tuple[int, ...]:
    code, _ = _code_and_comment(line, _COMMENT)
    return tuple(code.count(a) - code.count(b) for a, b in ("()", "[]", "{}"))


def _reads_as_prose(candidate: str, path: str) -> bool:
    """True when a candidate for a file the gate cannot parse is English
    prose rather than code (see the module docstring)."""
    if _SIGN_OFF in candidate.lower():
        return True
    if path.lower().endswith(_DOC_SUFFIXES):
        return False
    code = _COMMENT_TAIL.sub("", _STRING_LITERAL.sub('""', candidate))
    words = {w.lower() for w in _BARE_WORD.findall(code)}
    return len(words & _PROSE_STOPWORDS) >= _PROSE_STOPWORD_MIN


def ruff_fix_line(fix: Any, row: int, line_text: str) -> str | None:
    """Apply ruff's reported fix to the one line it was reported on.

    None unless the fix is marked `safe` and every edit starts and ends on
    `row` without inserting a newline: an unsafe fix can change behaviour,
    and an edit that spans lines cannot be a one-line suggestion. Tolerant of
    shape drift in ruff's JSON, like lint._map_results."""
    if not isinstance(fix, dict) or fix.get("applicability") != "safe":
        return None
    edits = fix.get("edits")
    if not isinstance(edits, list) or not edits:
        return None
    spans: list[tuple[int, int, str]] = []
    for edit in edits:
        span = _edit_span(edit, row)
        if span is None:
            return None
        spans.append(span)
    spans.sort(reverse=True)
    out = line_text
    floor = len(line_text)
    for start, end, content in spans:
        # Overlapping edits have no single well-defined result.
        if not 0 <= start <= end <= floor:
            return None
        out = out[:start] + content + out[end:]
        floor = start
    return out


def _edit_span(edit: Any, row: int) -> tuple[int, int, str] | None:
    """(start, end, content) as 0-based columns, or None when the edit is
    malformed or touches any row other than `row`, before or after it."""
    if not isinstance(edit, dict):
        return None
    start, end = edit.get("location"), edit.get("end_location")
    content = edit.get("content")
    if not isinstance(start, dict) or not isinstance(end, dict):
        return None
    if not isinstance(content, str) or "\n" in content or "\r" in content:
        return None
    if start.get("row") != row or end.get("row") != row:
        return None
    start_col, end_col = start.get("column"), end.get("column")
    if not isinstance(start_col, int) or not isinstance(end_col, int):
        return None
    # ruff columns are 1-based.
    return start_col - 1, end_col - 1, content


def _single_line(suggestion: str) -> str | None:
    """The suggestion as one line, or None for a multi-line, fence-bearing
    or blank one. Same rule as dispatch._inline_comment_body: strip wrapping
    newlines only, because leading indentation is part of the line."""
    stripped = suggestion.strip("\n\r")
    if not stripped.strip() or "\n" in stripped or "\r" in stripped:
        return None
    if "```" in stripped:
        return None
    return stripped


def _promoted_from_prose(message: str, original: str) -> str | None:
    """The message's single inline code span, when it reads as a rewrite of
    `original`: it opens with the same assignment target or the same leading
    statement keyword. Two or more spans is ambiguous, so None."""
    spans = _CODE_SPAN.findall(message)
    if len(spans) != 1:
        return None
    span = spans[0].strip()
    anchor = _line_anchor(original.strip())
    if not anchor or not span.startswith(anchor):
        return None
    rest = span[len(anchor):]
    # `option` must not match `optional = ...`.
    if rest and (rest[0].isalnum() or rest[0] == "_"):
        return None
    return span


def _line_anchor(stripped_line: str) -> str | None:
    """Assignment target, else the leading keyword, of one source line."""
    target = _ASSIGN_TARGET.match(stripped_line)
    if target:
        return target.group(1)
    word = _LEADING_WORD.match(stripped_line)
    if word and keyword.iskeyword(word.group(1)):
        return word.group(1)
    return None


def _same_python_anchor(original: str, candidate: str) -> bool:
    """Keep a recognizable statement or call anchor, and keep code as code.

    A fragment with no such anchor, such as a dictionary entry or a decorator,
    keeps its first word or symbol: `none` does not replace `@cache`.
    """
    original, candidate = original.strip(), candidate.strip()
    if not original or not candidate or original.startswith("#") != candidate.startswith("#"):
        return False
    anchor = _python_anchor(original)
    if anchor is None and _FIRST_WORD.findall(original) != _FIRST_WORD.findall(candidate):
        return False
    return anchor == _python_anchor(candidate)


def _python_anchor(line: str) -> tuple[str, str] | None:
    if anchor := _line_anchor(line):
        return "statement", anchor
    if call := _CALL_HEAD.match(line):
        return "call", "".join(call[1].split())
    return None


def _with_indent_of(candidate: str, original: str) -> str:
    """Give an unindented candidate the anchored line's indentation. Models
    and prose drop it; GitHub commits the block verbatim as the whole line."""
    if candidate[:1] in (" ", "\t"):
        return candidate
    indent = original[: len(original) - len(original.lstrip())]
    return indent + candidate


def _still_parses(lines: list[str], anchored_line: int, candidate: str) -> bool:
    """True when the file parses both as it stands and with the line
    replaced. A file that does not parse today gives no evidence either way,
    so it offers no block."""
    if lines[anchored_line - 1].rstrip().endswith("\\"):
        # The line continues into the next one. Swapping only this line can
        # leave the tail parsing as a separate, different statement.
        return False
    if _leaves_open(candidate) and not _leaves_open(lines[anchored_line - 1]):
        # A trailing backslash, unclosed bracket or unclosed triple quote
        # joins the next line. The result can still parse, but the commit
        # then rewrites two statements while the block shows one line.
        return False
    try:
        ast.parse("\n".join(lines))
        replaced = lines[: anchored_line - 1] + [candidate] + lines[anchored_line:]
        ast.parse("\n".join(replaced))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _leaves_open(line: str) -> bool:
    """True when `line` ends inside a multi-line construct: a backslash
    continuation, an unclosed bracket or an unclosed triple-quoted string."""
    try:
        for _ in tokenize.generate_tokens(io.StringIO(line.lstrip()).readline):
            pass
    except tokenize.TokenError:
        return True
    except (SyntaxError, ValueError):
        # Unbalanced closer, bad token, or a lone surrogate the tokenizer
        # cannot encode (UnicodeEncodeError); the parse check decides those.
        return False
    return False


# --- multi-line spans (#1759) ------------------------------------------------

# Both the replaced span and the replacement stay this short: a rewrite longer
# than a handful of lines is a refactor, which stays prose.
MAX_SPAN_LINES = 6

_HUNK_START = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


@dataclass(frozen=True, slots=True)
class HunkView:
    """The right (new) side of one hunk, as GitHub lets a comment anchor to it.

    `right_lines` holds the text of the visible added and context lines.
    `cuts` holds each visible line that a deleted line follows, so a span that
    would run from that line to the next crosses the deletion."""

    right_lines: dict[int, str]
    cuts: frozenset[int]

    def matches(self, start: int, lines: Sequence[str]) -> bool:
        """Check the exact new-side text with no deletion within the span."""
        if not all(
            self.right_lines.get(number) == text for number, text in enumerate(lines, start)
        ):
            return False
        return not any(n in self.cuts for n in range(start, start + len(lines) - 1))


@dataclass(frozen=True, slots=True)
class SpanSuggestion:
    """A checked multi-line replacement of `start_line`..`end_line` (1-based,
    inclusive, new side). `text` is the exact block content."""

    start_line: int
    end_line: int
    text: str


def diff_right_side(diff_text: str) -> dict[str, tuple[HunkView, ...]]:
    """`{path: hunk views}` for the unified diff. Empty for no diff or one
    the parser refuses, which leaves every multi-line fix as prose."""
    try:
        hunks = parse_diff(diff_text)
    except DiffParseError:
        return {}
    out: dict[str, list[HunkView]] = {}
    for hunk in hunks:
        view = _hunk_view(hunk.body)
        if view is not None:
            out.setdefault(hunk.file_path, []).append(view)
    return {path: tuple(views) for path, views in out.items()}


def _hunk_view(body: str) -> HunkView | None:
    rows = body.split("\n")
    header = _HUNK_START.match(rows[0]) if rows else None
    if header is None:
        return None
    cursor = int(header.group(1))
    right_lines: dict[int, str] = {}
    cuts: set[int] = set()
    for raw in rows[1:]:
        if raw.startswith("\\"):
            continue
        if raw.startswith("-"):
            if cursor - 1 in right_lines:
                cuts.add(cursor - 1)
            continue
        # Added, context, or an empty context line some tools trim.
        right_lines[cursor] = raw[1:]
        cursor += 1
    return HunkView(right_lines, frozenset(cuts))


def checked_span_suggestion(
    finding: Finding,
    file_text: str,
    hunks: tuple[HunkView, ...],
) -> SpanSuggestion | None:
    """The multi-line replacement for the statement holding the finding's
    line, or None when no such fix survives the checks.

    Only a Python file is offered one: the span is the innermost statement
    containing `finding.line`, and the gate needs it to be exact. The span
    must fit one hunk of `hunks`, hold at most `MAX_SPAN_LINES` lines, and
    the replacement must be two to `MAX_SPAN_LINES` lines that change the
    span and leave the file parsing."""
    if finding.suggestion is None or not finding.file.endswith(_PYTHON_SUFFIXES):
        return None
    replacement = _lines_of(finding.suggestion)
    if replacement is None or not 2 <= len(replacement) <= MAX_SPAN_LINES:
        return None
    lines = file_text.splitlines()
    span = _statement_span(file_text, finding.line)
    if span is None or span[1] > len(lines):
        return None
    start, end = span
    if end - start + 1 > MAX_SPAN_LINES:
        return None
    original = lines[start - 1:end]
    if not any(view.matches(start, original) for view in hunks):
        return None
    replacement = _indented_like(replacement, original[0])
    if not (
        _replaces_the_span(lines, start, end, replacement)
        and _span_is_code(finding.file, lines, start, end, replacement)
        and _span_still_parses(lines, start, end, replacement)
    ):
        return None
    return SpanSuggestion(start, end, "\n".join(replacement))


def _span_is_code(
    path: str, lines: list[str], start: int, end: int, replacement: list[str],
) -> bool:
    """False when the replacement holds words for the author, by the same
    rules as one line."""
    original = lines[start - 1:end]
    if _SIGN_OFF in "\n".join(replacement).lower():
        return False
    if _speaks_to_the_author(original, replacement, path, python=True):
        return False
    return not {start, end} <= _string_text_lines(lines) or _rewrites_the_text(
        " ".join(original), " ".join(replacement),
    )


def _span_still_parses(
    lines: list[str], start: int, end: int, replacement: list[str],
) -> bool:
    """`_still_parses` for a span: no join with the line after it, and a file
    that parses as it stands and with the span replaced."""
    original = lines[start - 1:end]
    if original[-1].rstrip().endswith("\\"):
        return False
    if _leaves_open("\n".join(replacement)) and not _leaves_open("\n".join(original)):
        return False
    try:
        ast.parse("\n".join(lines))
        ast.parse("\n".join(lines[: start - 1] + replacement + lines[end:]))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _replaces_the_span(
    lines: list[str], start: int, end: int, replacement: list[str],
) -> bool:
    """True when the replacement is code for lines `start`..`end`: one of its
    lines starts where the span starts, as it is or inside a new `if` or `try`,
    and neither end repeats the line next to the span, which would then stand
    in the file twice. An unchanged span is no replacement."""
    if [r.rstrip() for r in replacement] == [o.rstrip() for o in lines[start - 1:end]]:
        return False
    if not any(_replaces_the_line(lines[start - 1], row) for row in replacement):
        return False
    first, last = replacement[0].strip(), replacement[-1].strip()
    above = lines[start - 2].strip() if start > 1 else ""
    below = lines[end].strip() if end < len(lines) else ""
    return not (
        first == above != lines[start - 1].strip()
        or last == below != lines[end - 1].strip()
    )


def _lines_of(suggestion: str) -> list[str] | None:
    """The suggestion split into lines, or None for a blank one, one that
    carries a fence, or one with a bare carriage return. Leading indentation
    is kept: GitHub commits the block verbatim."""
    text = suggestion.replace("\r\n", "\n").strip("\n")
    if not text.strip() or "\r" in text or "```" in text:
        return None
    return text.split("\n")


def _indented_like(replacement: list[str], first_original: str) -> list[str]:
    """Give a replacement written without indentation the indentation of the
    first replaced line. One that already starts indented is left verbatim."""
    if replacement[0][:1] in (" ", "\t"):
        return replacement
    indent = first_original[: len(first_original) - len(first_original.lstrip())]
    return [indent + r if r.strip() else r for r in replacement]


def _statement_span(file_text: str, line: int) -> tuple[int, int] | None:
    """(first, last) line of the innermost statement containing `line`."""
    try:
        tree = ast.parse(file_text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    best: tuple[int, int] | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        first, last = node.lineno, node.end_lineno
        if last is None or not first <= line <= last:
            continue
        if best is None or last - first < best[1] - best[0]:
            best = (first, last)
    return best
