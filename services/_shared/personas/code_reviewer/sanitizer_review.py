"""Deterministic check for a text sanitiser that eats ordinary words (#1497).

A lane PR added a chat sanitiser that stripped the client's link and colour
markup.  Its tests covered the well-formed markup only, so nothing asserted
that ordinary text comes back unchanged.  The fallback that removed a bare
link opener matched any `|H` or `|h`, so "|Hello there, friend" became an
empty string, "a |hop" became "a op", and "the help|hint" became
"the helpint".  Elder passed the PR.

Two rules, anchored on a new-side line of the sanitiser:

- `sanitizer-eats-plain-text` (high): a regex the function uses changes a
  probe of ordinary text that carries a literal pipe.  The finding names
  the function, the pattern, the input and what the input became.
- `sanitizer-missing-negative-test` (medium): the diff adds or changes a
  text sanitiser and no added test asserts that an ordinary string comes
  back unchanged (the same string appears as the call argument and as the
  expected value).

A sanitiser is a function whose name carries a scrubbing verb and whose
name, body or regex carries a text/markup word (or a markup delimiter).
The check reads the new side of the diff, so it needs no file fetch.
Patterns are compiled with Python's `re`; a pattern it cannot compile is
not evaluated.  Probes are short, so a pattern cannot backtrack far.

Pure: file changes and hunks in; findings out.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Iterable
from dataclasses import dataclass, field

from personas.code_reviewer.diff_parser import DiffHunk, FileChange
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.test_paths import is_test_file

RULE_EATS_TEXT = "sanitizer-eats-plain-text"
RULE_MISSING_TEST = "sanitizer-missing-negative-test"
RULE_CATEGORIES = {
    RULE_EATS_TEXT: "correctness",
    RULE_MISSING_TEST: "test fidelity",
}

# Ordinary text with a literal pipe.  A sanitiser that knows the client
# markup leaves every one of these alone; one that treats a bare `|h` or
# `|H` as an opener eats the word behind it.
_PROBES: tuple[str, ...] = (
    "a |hop",
    "|Hello there, friend",
    "the help|hint",
)

_SANITIZER_VERB_RE = re.compile(
    r"(?:saniti[sz]|strip|scrub|clean|redact|neutrali[sz]|escape|unescape|deescape)",
    re.IGNORECASE,
)
_TEXT_HINT_RE = re.compile(
    r"(?:markup|tag|html|chat|message|text|color|colour|link|font|pipe"
    r"|[|<>\[\]])",
    re.IGNORECASE,
)
# "escape" is also a noun: `sweep_escape_rows` sweeps rows about escapes.  In
# the middle of a name it counts as a verb only beside a text operation.
_ESCAPE_INSIDE_RE = re.compile(r"[a-z0-9]_escape_[a-z0-9]", re.IGNORECASE)
_OTHER_VERB_RE = re.compile(
    r"(?:saniti[sz]|strip|scrub|clean|redact|neutrali[sz]|unescape|deescape)",
    re.IGNORECASE,
)
_TEXT_OPERATION_RE = re.compile(
    r"\bre\.\w+\s*\(|\.(?:sub|subn|replace|translate|strip|join|encode)\s*\(|escape\w*\s*\(",
)
_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(")
_HEADER_DEF_RE = re.compile(
    r"^@@[^@]*@@\s*(?:async\s+)?def\s+(\w+)\s*\(",
)
_REGEX_CALL_RE = re.compile(
    r"\bre\.(?:subn?|compile|search|match|fullmatch|findall|finditer)\s*\(",
)
_ASSERT_RE = re.compile(r"\b(?:assert|assertEqual|assertEquals)\b")
_ASSERT_EQUAL_CALL_RE = re.compile(r"\bassertEquals?\s*\(")
_COMPARE_RE = re.compile(r"==")

# A sanitiser with more functions than this in one diff is not evaluated.
MAX_FUNCTIONS = 200
# Longest pattern or probe the check feeds to `re` (bounds backtracking).
_MAX_PATTERN = 400


@dataclass
class _Function:
    """One function read from the new side of a diff."""

    path: str
    name: str
    def_line: int
    indent: int
    def_added: bool
    lines: list[str] = field(default_factory=list)
    added: list[tuple[int, str]] = field(default_factory=list)

    @property
    def first_added_line(self) -> int | None:
        return min((line for line, _ in self.added), default=None)

    @property
    def body(self) -> str:
        return "\n".join(self.lines)


def _new_side_lines(hunk: DiffHunk) -> Iterable[tuple[int, str, bool]]:
    """(new-side line number, text, added) for each line of one hunk."""
    new_line = hunk.new_start
    for raw in hunk.body.splitlines()[1:]:
        if raw.startswith("\\"):
            continue
        if raw.startswith("-"):
            continue
        added = raw.startswith("+")
        text = raw[1:] if raw.startswith(("+", " ")) else raw
        yield new_line, text, added
        new_line += 1


def _string_literals(text: str) -> list[tuple[int, str]]:
    """(offset, source text) of each string literal on a line.

    The value is the SOURCE between the quotes, so a raw regex keeps its
    backslashes.  A literal with no closing quote is ignored.
    """
    found: list[tuple[int, str]] = []
    i = 0
    while i < len(text):
        quote = text[i]
        if quote not in "'\"":
            i += 1
            continue
        triple = text.startswith(quote * 3, i)
        width = 3 if triple else 1
        end = i + width
        while end < len(text):
            if text[end] == "\\" and not triple:
                end += 2
                continue
            if triple:
                if text.startswith(quote * 3, end):
                    break
            elif text[end] == quote:
                break
            end += 1
        if end >= len(text) or (not triple and text[end] != quote):
            i += width
            continue
        value = text[i + width:end]
        found.append((i, value))
        i = end + width
    return found


def _first_string_after(text: str, offset: int) -> tuple[str, int] | None:
    """The first string literal at or after `offset`."""
    for at, value in _string_literals(text[offset:]):
        return value, offset + at
    return None


def _line_of(text: str, offset: int, start_line: int) -> int:
    return start_line + text.count("\n", 0, offset)


def _patterns_in(body: str, start_line: int) -> list[tuple[str, int]]:
    """(pattern, line) for each `re.*(` call in `body` whose first arg is a
    string literal.  Calls whose first arg is a name are left to the file's
    constants (see `_constant_patterns`)."""
    out: list[tuple[str, int]] = []
    for match in _REGEX_CALL_RE.finditer(body):
        first = _first_string_after(body, match.end())
        if first is None:
            continue
        pattern, at = first
        if len(pattern) > _MAX_PATTERN:
            continue
        out.append((pattern, _line_of(body, at, start_line)))
    return out


def _constant_patterns(lines: Iterable[tuple[int, str, bool]]) -> dict[str, str]:
    """Name -> pattern for a `NAME = re.compile(...)` added or context line."""
    out: dict[str, str] = {}
    for _line, text, _added in lines:
        match = re.match(
            r"^\s*(\w+)\s*=\s*re\.compile\s*\(\s*(r?['\"])", text,
        )
        if not match:
            continue
        first = _first_string_after(text, match.end() - len(match.group(2)))
        if first and len(first[0]) <= _MAX_PATTERN:
            out[match.group(1)] = first[0]
    return out


def _read_functions(
    path: str, hunks: list[DiffHunk],
) -> tuple[list[_Function], dict[str, str]]:
    """Functions on the new side of one file, plus its regex constants."""
    functions: list[_Function] = []
    current: _Function | None = None
    constants: dict[str, str] = {}
    for hunk in hunks:
        header = _HEADER_DEF_RE.match(hunk.body.splitlines()[0] if hunk.body else "")
        current = None
        if header:
            current = _Function(
                path=path, name=header.group(1), def_line=hunk.new_start,
                indent=0, def_added=False,
            )
            functions.append(current)
        for line, text, added in _new_side_lines(hunk):
            def_match = _DEF_RE.match(text)
            if def_match:
                indent = len(def_match.group(1))
                if current is None or indent <= current.indent:
                    current = _Function(
                        path=path, name=def_match.group(2), def_line=line,
                        indent=indent, def_added=added,
                    )
                    functions.append(current)
            if current is not None:
                current.lines.append(text)
                if added:
                    current.added.append((line, text))
        constants.update(_constant_patterns(_new_side_lines(hunk)))
    return functions, constants


def _names_escape_as_noun(function: _Function) -> bool:
    """`escape` stands inside the name, no other scrubbing verb or text word
    is in it, and no visible body line works on text."""
    name = function.name
    if not _ESCAPE_INSIDE_RE.search(name):
        return False
    if _OTHER_VERB_RE.search(name) or _TEXT_HINT_RE.search(name):
        return False
    body = "\n".join(
        line for line in function.lines if not _DEF_RE.match(line)
    )
    return not _TEXT_OPERATION_RE.search(body)


def _is_sanitizer(function: _Function, constants: dict[str, str]) -> bool:
    """A scrubbing verb plus a text/markup signal in its name, body or
    patterns."""
    if not _SANITIZER_VERB_RE.search(function.name):
        return False
    if _names_escape_as_noun(function):
        return False
    patterns = [pattern for pattern, _line in _patterns_in(
        function.body, function.def_line,
    )]
    for name, pattern in constants.items():
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", function.body):
            patterns.append(pattern)
    if _TEXT_HINT_RE.search(function.name):
        return True
    return bool(_TEXT_HINT_RE.search(function.body)) or any(
        _TEXT_HINT_RE.search(pattern) for pattern in patterns
    )


def _is_whitespace_only(pattern: str) -> bool:
    """True if the pattern is a simple whitespace matcher like \\s+ or [\\s]+."""
    # Match patterns that only contain whitespace escapes and quantifiers
    # e.g., \s+, \s*, [\s]+, [\s]*, \s+|\s+ (alternation of whitespace)
    if not pattern:
        return False
    # Check if pattern consists only of \s, [\s], quantifiers, parentheses, alternation
    # Simple heuristic: after removing quantifiers +*?{} and grouping ()|, only \s and [\s] remain
    simplified = re.sub(r"[\+\*\?\{\}\(\)\|]", "", pattern)
    # Now simplified should only contain \s and [\s] constructs
    return bool(re.fullmatch(r"(\\\s|\[\s\])+", simplified))


def _is_negated_char_class(pattern: str) -> bool:
    """True if the pattern is a single negated character class like [^...]."""
    return bool(re.fullmatch(r"\[\^[^\]]+\]", pattern))


class _Undecodable:
    """Marks a replacement literal that cannot be evaluated safely."""


UNDECODABLE = _Undecodable()


def _decode_literal(source: str, raw: bool) -> str | _Undecodable:
    """The value Python gives the string literal whose text between the
    quotes is `source`, or UNDECODABLE when it does not evaluate to a plain
    string.  The reviewed text is only ever parsed by `ast.literal_eval`;
    it is never handed to `re` as a template (#1834)."""
    prefix = "r" if raw else ""
    for quote in ('"', "'", '\"\"\"', "'''"):
        try:
            with warnings.catch_warnings():
                # A literal with an invalid escape only warns when parsed.
                warnings.simplefilter("ignore")
                value = ast.literal_eval(f"{prefix}{quote}{source}{quote}")
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            continue
        if isinstance(value, str):
            return value
    return UNDECODABLE


def _prefix_is_raw(text: str, quote_at: int) -> bool:
    """True when the string literal opening at `quote_at` is an r-string."""
    return quote_at > 0 and text[quote_at - 1] in "rR"


def _plain_text_change(
    pattern: str, replacement: str = "",
) -> tuple[str, str] | None:
    """(probe, result) for the first ordinary probe the pattern changes.

    `replacement` is the decoded value, applied literally: a function
    replacement means no escape or group reference in it is processed.

    Patterns that match only whitespace or are a single negated character
    class (an allow-list) are never reported.
    """
    if _is_whitespace_only(pattern) or _is_negated_char_class(pattern):
        return None
    try:
        compiled = re.compile(pattern)
    except re.error:
        return None
    for probe in _PROBES:
        result = compiled.sub(lambda _m: replacement, probe)
        if result != probe:
            return probe, result
    return None


def _anchor(function: _Function) -> tuple[str, int] | None:
    line = function.first_added_line
    if line is None:
        return None
    return function.path, line


_PATTERN_TO_REPLACEMENT_GAP_RE = re.compile(r"[\"']*\s*,\s*[rRuU]?")
_LEADING_PREFIX_RE = re.compile(r"\s*[rRuU]?")


def _replacement_for_call(body: str, match: re.Match) -> str | _Undecodable:
    """The replacement string literal of a re.sub/re.subn call, decoded.

    Only the argument directly after the pattern counts. When it is a name
    or any other expression, no literal is known and the result is "". A
    literal that does not decode is UNDECODABLE.
    """
    after = body[match.end():]
    literals = _string_literals(after)
    if len(literals) < 2:
        return ""
    (first_at, first_value), (second_at, second_value) = literals[0], literals[1]
    gap = after[first_at + 1 + len(first_value):second_at]
    if _PATTERN_TO_REPLACEMENT_GAP_RE.fullmatch(gap) is None:
        return ""
    return _decode_literal(second_value, _prefix_is_raw(after, second_at))


def _replacement_for_constant_sub(
    body: str, const_name: str,
) -> str | _Undecodable | None:
    """The replacement string literal of a CONST.sub(...) call, decoded, or
    None when there is no such call or its first argument is not a string
    literal.  A literal that does not decode is UNDECODABLE."""
    pattern = rf"(?<!\w){re.escape(const_name)}\.subn?\s*\("
    for match in re.finditer(pattern, body):
        after = body[match.end():]
        first = _first_string_after(after, 0)
        if first is not None and _LEADING_PREFIX_RE.fullmatch(after[:first[1]]):
            return _decode_literal(first[0], _prefix_is_raw(after, first[1]))
    return None


def _pattern_for(function: _Function, constants: dict[str, str]) -> tuple[str, int, str, str, str] | None:
    """The first pattern used by `function` that changes ordinary text.

    Returns (pattern, line, replacement, probe, result) or None.
    Only considers re.sub/re.subn calls and constant.sub/constant.subn calls,
    since other re.* calls (compile, search, match, etc.) don't perform substitution.
    """
    body = function.body
    start_line = function.def_line
    candidates: list[tuple[str, int, str | _Undecodable]] = []
    for match in _REGEX_CALL_RE.finditer(body):
        first = _first_string_after(body, match.end())
        if first is None:
            continue
        pattern, at = first
        if len(pattern) > _MAX_PATTERN:
            continue
        # Only consider re.sub/re.subn calls for text-eating patterns
        matched_text = match.group(0)
        if matched_text.startswith("re.sub"):
            replacement = _replacement_for_call(body, match)
            candidates.append((pattern, _line_of(body, at, start_line), replacement))
        # Skip re.compile, re.search, re.match, etc. - they don't substitute
    for name, pattern in constants.items():
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", body):
            # Find the replacement used in const_name.sub(...) calls
            replacement = _replacement_for_constant_sub(body, name)
            if replacement is not None:  # A .sub call with a literal, "" included
                candidates.append((pattern, start_line, replacement))
    for pattern, line, replacement in candidates:
        if isinstance(replacement, _Undecodable):
            continue
        change = _plain_text_change(pattern, replacement)
        if change is not None:
            probe, result = change
            return pattern, line, replacement, probe, result
    return None


def _eats_text_findings(
    functions: Iterable[_Function], constants: dict[str, str],
) -> list[Finding]:
    out: list[Finding] = []
    for function in functions:
        if not function.added:
            continue
        found = _pattern_for(function, constants)
        if found is None:
            continue
        pattern, pattern_line, replacement, probe, result = found
        anchor = _anchor(function)
        if anchor is None:
            continue
        out.append(Finding(
            file=anchor[0], line=anchor[1], severity="high",
            rule_name=RULE_EATS_TEXT,
            message=(
                f"`{function.name}` uses the regex `{pattern}` (line "
                f"{pattern_line}), which changes ordinary text: `{probe}` "
                f"becomes `{result}`. An alternative that matches a bare "
                "pipe and letter is not link markup. Match only a complete "
                "markup construct, or the client's escaped literal, and "
                "assert ordinary text comes back unchanged."
            ),
            suggestion=None, effort="quick-win",
        ))
    return out


def _test_side(hunks: Iterable[DiffHunk]) -> dict[str, list[tuple[int, str]]]:
    """Added lines per test file."""
    out: dict[str, list[tuple[int, str]]] = {}
    for hunk in hunks:
        if not is_test_file(hunk.file_path):
            continue
        for line, text, added in _new_side_lines(hunk):
            if added:
                out.setdefault(hunk.file_path, []).append((line, text))
    return out


# Matches (raw, want) pairs with possibly different quote styles and across lines
# Uses two separate quote capture groups to allow mixed quotes
_TABLE_PAIR_RE = re.compile(
    r"\(\s*([\"'])(.*?)\1\s*,\s*([\"'])(.*?)\3\s*\)",
    re.DOTALL,
)


def _has_table_driven_passthrough(lines: list[tuple[int, str]]) -> bool:
    """True when a table-driven test has at least one (raw, want) with raw == want."""
    # Group lines by test function to scope the "for ... in cases:" check
    test_functions: list[tuple[int, int, list[tuple[int, str]]]] = []  # (start_line, end_line, lines)
    current_func: list[tuple[int, str]] = []
    func_start = None
    base_indent = None
    
    for line_num, text in lines:
        stripped = text.lstrip()
        indent = len(text) - len(stripped)
        if stripped.startswith("def test_"):
            if current_func and func_start is not None:
                test_functions.append((func_start, line_num - 1, current_func))
            current_func = [(line_num, text)]
            func_start = line_num
            base_indent = indent
        elif func_start is not None:  # Only process if we're inside a test function
            if stripped and indent <= base_indent and not stripped.startswith(("#", "@")):
                # End of function
                test_functions.append((func_start, line_num - 1, current_func))
                current_func = []
                func_start = None
                base_indent = None
            else:
                current_func.append((line_num, text))
    
    if current_func and func_start is not None:
        test_functions.append((func_start, lines[-1][0], current_func))
    
    # Check each test function for a table-driven passthrough
    for _start, _end, func_lines in test_functions:
        full = "\n".join(text for _line, text in func_lines)
        # Look for table-driven test patterns: a loop over cases with (raw, want) pairs
        for pair_match in _TABLE_PAIR_RE.finditer(full):
            raw, want = pair_match.group(2), pair_match.group(4)
            if raw == want:
                # Verify this is in a table-driven context within THIS function
                if "for " in full and " in cases:" in full:
                    return True
    return False


def _string_end(text: str, start: int) -> int | None:
    """Index right after the closing quote of the literal at `start`, or None."""
    quote = text[start]
    triple = text.startswith(quote * 3, start)
    width = 3 if triple else 1
    end = start + width
    while end < len(text):
        if text[end] == "\\":
            end += 2
            continue
        if triple and text.startswith(quote * 3, end):
            return end + 3
        if not triple and text[end] == quote:
            return end + 1
        end += 1
    return None


def _split_call_args(text: str, open_paren_end: int) -> list[str] | None:
    """Top-level arguments of a call whose `(` ends at `open_paren_end`."""
    args: list[str] = []
    depth = 1
    arg_start = open_paren_end
    i = open_paren_end
    while i < len(text):
        ch = text[i]
        if ch in "'\"":
            end = _string_end(text, i)
            i = end if end is not None else i + 1
            continue
        if ch == "#":
            nl = text.find("\n", i)
            i = len(text) if nl == -1 else nl + 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                tail = text[arg_start:i].strip()
                if tail:
                    args.append(tail)
                return args
        elif ch == "," and depth == 1:
            args.append(text[arg_start:i].strip())
            arg_start = i + 1
        i += 1
    return None


def _call_string_args(call_re: re.Pattern[str], expr: str) -> set[str]:
    """String literals passed to `call_re` inside `expr`."""
    found: set[str] = set()
    for match in call_re.finditer(expr):
        inner = _split_call_args(expr, match.end())
        if inner is None:
            continue
        for arg in inner:
            found.update(value for _at, value in _string_literals(arg))
    return found


def _has_assert_equal_passthrough(
    call_re: re.Pattern[str], lines: list[tuple[int, str]],
) -> bool:
    """True when an added `assertEqual`/`assertEquals` compares a call's string
    argument against the same string literal in either argument position."""
    full = "\n".join(text for _line, text in lines)
    for match in _ASSERT_EQUAL_CALL_RE.finditer(full):
        args = _split_call_args(full, match.end())
        if args is None or len(args) < 2:
            continue
        first, second = args[0], args[1]
        if _call_string_args(call_re, first) & {v for _, v in _string_literals(second)}:
            return True
        if _call_string_args(call_re, second) & {v for _, v in _string_literals(first)}:
            return True
    return False


def _has_passthrough_test(
    function_name: str, tests: dict[str, list[tuple[int, str]]],
) -> bool:
    """True when an added test calls `function_name` with a string and its
    expected value is the same string, including table-driven tests."""
    call_re = re.compile(rf"(?<!\w){re.escape(function_name)}\s*\(")
    inputs: set[str] = set()
    expected: set[str] = set()
    for lines in tests.values():
        if _has_table_driven_passthrough(lines):
            return True
        if _has_assert_equal_passthrough(call_re, lines):
            return True
        for _line, text in lines:
            compares = list(_COMPARE_RE.finditer(text))
            if compares:
                left, right = text[:compares[0].start()], text[compares[0].end():]
            else:
                left, right = text, ""
            if call_re.search(left):
                inputs.update(value for _at, value in _string_literals(left))
            if _ASSERT_RE.search(text) and right:
                expected.update(value for _at, value in _string_literals(right))
    return bool(inputs & expected)


def _missing_test_findings(
    functions: Iterable[_Function], tests: dict[str, list[tuple[int, str]]],
) -> list[Finding]:
    out: list[Finding] = []
    for function in functions:
        if not function.added:
            continue
        if _has_passthrough_test(function.name, tests):
            continue
        anchor = _anchor(function)
        if anchor is None:
            continue
        out.append(Finding(
            file=anchor[0], line=anchor[1], severity="medium",
            rule_name=RULE_MISSING_TEST,
            message=(
                f"`{function.name}` strips text and this diff adds no test "
                "that asserts ordinary text comes back unchanged. A "
                "sanitiser can eat words it did not mean to (a bare pipe and "
                "letter are not markup); add the negative case beside the "
                "well-formed ones."
            ),
            suggestion=None, effort="quick-win",
        ))
    return out


def scan_sanitizers(
    changes: Iterable[FileChange], hunks: tuple[DiffHunk, ...],
) -> tuple[Finding, ...]:
    """The sanitiser findings, or none when the diff has no candidate."""
    by_file: dict[str, list[DiffHunk]] = {}
    for hunk in hunks:
        if not is_test_file(hunk.file_path):
            by_file.setdefault(hunk.file_path, []).append(hunk)
    if not by_file:
        return ()
    tests = _test_side(hunks)
    findings: list[Finding] = []
    seen = 0
    for path, own in by_file.items():
        functions, constants = _read_functions(path, own)
        sanitizers = [f for f in functions if f.added and _is_sanitizer(f, constants)]
        if not sanitizers:
            continue
        seen += len(sanitizers)
        if seen > MAX_FUNCTIONS:
            return ()
        findings.extend(_eats_text_findings(sanitizers, constants))
        findings.extend(_missing_test_findings(sanitizers, tests))
    return tuple(findings)
