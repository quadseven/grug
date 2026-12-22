"""A one-click block is code for the lines it names, never words (#709).

The shapes come from the live reads recorded on #709 and from the blocks
posted after them; the code here is made up. Each refused case is a block that
one click would have committed as English, or as code for some other lines.
Each kept case is the nearest real rewrite, so the gate does not simply refuse
everything.
"""
from __future__ import annotations

import pytest

from personas.code_reviewer.markings import build_review_result
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.suggestion import (
    checked_span_suggestion,
    checked_suggestion,
    diff_right_side,
)

PY = '''\
"""Count the parcels on a shelf.

A parcel counts once, and a parcel with no label is
skipped. The count never waits for the scanner.
"""
import functools

LIMITS = {
    "shelf_seconds": 30,
}


@functools.cache
def count(shelf):
    total = len(shelf.parcels)
    # The scanner holds the shelf lock while it reads.
    seen = shelf.scan()
    shelf.close()
    return total


def report(shelf):
    return f"""Shelf report
    for the morning count
    """
'''


def _line_of(text: str, start: str) -> int:
    return next(n for n, row in enumerate(text.splitlines(), 1) if row.strip().startswith(start))


def _finding(path: str, line: int, suggestion: str) -> Finding:
    return Finding(
        file=path, line=line, severity="high", rule_name="null-deref",
        message="m", suggestion=suggestion,
    )


def _diff(path: str, text: str) -> str:
    rows = text.splitlines()
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(rows)} @@\n" + "\n".join("+" + row for row in rows)
    )


def _one_line(text: str, start: str, fix: str, path: str = "app/shelf.py") -> str | None:
    line = _line_of(text, start)
    return checked_suggestion(_finding(path, line, fix), line, text)


def _span(start: str, fix: str) -> str | None:
    path = "app/shelf.py"
    found = checked_span_suggestion(
        _finding(path, _line_of(PY, start), fix), PY,
        diff_right_side(_diff(path, PY))[path],
    )
    return found.text if found else None


# --- one line of a Python file ----------------------------------------------


@pytest.mark.parametrize("start, fix", [
    # Any words parse inside a docstring or a triple-quoted f-string.
    ("A parcel counts", "Add a test with a parcel that has no label, asserting the count skips it."),
    ("skipped. The", "After the count, raise when the scanner is busy; otherwise keep the total."),
    ("for the morning", "Move the title into a constant and test the report without a parcel."),
    # The same first word is not enough: the sentence says something else.
    ("A parcel counts", "A test should cover two shelves scanned at the same moment."),
    # `none` parses as a name in place of a decorator.
    ("@functools.cache", "none"),
    # A dictionary entry that lost its quotes parses as an annotation.
    ('"shelf_seconds"', "shelf_seconds: 30"),
    # A comment replaced by an instruction to the author.
    ("# The scanner holds", "# Call close() in a finally block and add a test for it."),
    # Code with a note to the author beside it.
    ("total = len", "total = 0  # replace with the count named in the ticket"),
    ("total = len", "total = len(shelf.parcels)  # or compute it from the test data"),
    # The code was left out of the string.
    ("seen = shelf", "seen = shelf.scan('...')"),
])
def test_words_do_not_replace_a_python_line(start, fix):
    assert _one_line(PY, start, fix) is None


@pytest.mark.parametrize("start, fix", [
    ("A parcel counts", "A parcel counts twice, and a parcel with no label is"),
    ("for the morning", "    for the evening count"),
    ("@functools.cache", "@functools.lru_cache(maxsize=8)"),
    ('"shelf_seconds"', '    "shelf_seconds": 60,'),
    ("# The scanner holds", "    # The scanner takes the shelf lock while it reads."),
    # A directive is code, its reason included; so is a remark of a few words.
    ("seen = shelf", "    seen = shelf.scan()  # noqa: F841 - kept so the scanner logs the read"),
    ("seen = shelf", "    seen = shelf.scan(wait=True)  # seconds, not ms"),
    # Words inside a string are the string's own.
    ("total = len", '    total = count_or_raise(shelf, "add the label so the shelf can be read")'),
])
def test_a_real_rewrite_of_a_python_line_is_still_offered(start, fix):
    out = _one_line(PY, start, fix)
    assert out is not None and out.strip() == fix.strip()


# --- one line of a file with no parser --------------------------------------

SHELL = (
    "#!/bin/sh\n"
    "exit 1\n"
    "if ! seal '{\"parcel\":\"small\"}' | check; then\n"
    "SHELF=\"$name\" \"$tool\" ${args[@]+\"${args[@]}\"}\n"
    "# The lock is held until the shelf is closed.\n"
)
YAML = (
    "volumes:\n"
    "  - {name: labels, mountPath: /labels, readOnly: true}\n"
    "  about: labels for the shelf\n"
)


@pytest.mark.parametrize("path, text, start, fix", [
    ("bin/shelf", SHELL, "exit 1", "exit once the lock is free"),
    ("bin/shelf", SHELL, "if ! seal", "if ! seal '...' | check '...'; then"),
    # Cut off inside an expansion.
    ("bin/shelf", SHELL, "SHELF=", "SHELF=1 exec $tool ${args[@]+"),
    ("bin/shelf", SHELL, "# The lock", "# Remove this comment and close it in a trap instead."),
    ("k8s/shelf.yaml", YAML, "- {name", "- name: labels  # required at first start; fail when the file is empty"),
    ("docs/shelf.md", "- `count`: parcels on one shelf, read once.\n", "- `count`",
     "- Say which scanner wrote the number and when it was last checked."),
])
def test_words_do_not_replace_a_line_of_another_file(path, text, start, fix):
    assert _one_line(text, start, fix, path) is None


@pytest.mark.parametrize("path, text, start, fix", [
    ("bin/shelf", SHELL, "exit 1", "exit 3"),
    ("bin/shelf", SHELL, "if ! seal", "if ! seal '{\"parcel\":\"large\"}' | check; then"),
    ("bin/shelf", SHELL, "# The lock", "# The lock is held until the shelf and its tray are closed."),
    ("k8s/shelf.yaml", YAML, "- {name", "- {name: labels, mountPath: /etc/labels, readOnly: true}"),
    # A value that is already prose can be rewritten as prose.
    ("k8s/shelf.yaml", "about: raises an alert so the shelf is read\n", "about",
     "about: raises an alert so the shelf is locked"),
    ("db/shelf.sql", "SELECT id FROM shelf WHERE open AND full;\n", "SELECT",
     "SELECT id FROM shelf WHERE open AND NOT full;"),
    ("web/shelf.js", "for (const p of parcels) {\n", "for", "for (const p of parcels ?? []) {"),
    ("web/shelf.js", 'load("https://example.com/shelf");\n', "load",
     'load("https://example.com/shelf", { retry: true });'),
    ("docs/shelf.md", "- `count`: parcels on one shelf, read once.\n", "- `count`",
     "- `count`: parcels on one shelf, read twice."),
])
def test_a_real_rewrite_of_another_file_is_still_offered(path, text, start, fix):
    out = _one_line(text, start, fix, path)
    assert out is not None and out.strip() == fix


# --- several lines ----------------------------------------------------------


@pytest.mark.parametrize("start, fix", [
    # Only notes to the author.
    ("seen = shelf", "# keep the result out of the log\n# if debugging, log only its length"),
    # Code for other lines: the scan would be gone.
    ("seen = shelf", "if shelf.locked:\n    raise ValueError(shelf)"),
    # The line after the span comes back a second time.
    ("seen = shelf", "seen = shelf.scan(wait=True)\nshelf.close()"),
    # The line before it, too.
    ("shelf.close()", "seen = shelf.scan()\nshelf.close(force=True)"),
    ("total = len", "total = 0\ntotal += 1  # replace with the count named in the ticket"),
    # A docstring that became an instruction.
    ("A parcel counts", '"""Count every tray.\n\nAdd a test for two scanners.\n"""'),
])
def test_a_block_for_other_lines_is_not_offered(start, fix):
    assert _span(start, fix) is None


@pytest.mark.parametrize("start, fix", [
    # The replaced line, inside a new statement.
    ("seen = shelf", "    try:\n        seen = shelf.scan()\n    except OSError:\n        seen = []"),
    ("shelf.close()", "    if not shelf.closed:\n        shelf.close()"),
    ("return total", "    if total < 0:\n        raise ValueError(total)\n    return total"),
    ("total = len", "    parcels = shelf.parcels or ()\n    total = len(parcels)"),
    ("A parcel counts",
     '"""Count the parcels on a shelf.\n\nA parcel counts once, and a parcel with no label is\n'
     'skipped. The count waits for the scanner.\n"""'),
])
def test_a_real_rewrite_of_several_lines_is_still_offered(start, fix):
    assert _span(start, fix) == fix


# --- what the author sees ---------------------------------------------------


@pytest.mark.parametrize("start, fix", [
    ("A parcel counts", "Add a test with a parcel that has no label, asserting the count skips it."),
    ("seen = shelf", "# keep the result out of the log\n# if debugging, log only its length"),
])
def test_a_refused_block_gives_the_same_text_as_plain_advice(start, fix):
    path = "app/shelf.py"
    review, _ = build_review_result(
        CodeReviewEvaluation(
            findings=(_finding(path, _line_of(PY, start), fix),),
            conclusion="failure", degraded_reason=None,
        ),
        head_sha="a" * 40, event="COMMENT",
        file_contents={path: PY}, diff_text=_diff(path, PY),
    )
    assert review is not None
    body = review.comments[0].body
    assert "```suggestion" not in body
    assert f"**Fix** (anchored at line {_line_of(PY, start)} - verify scope before applying):\n```\n{fix}\n```" in body
