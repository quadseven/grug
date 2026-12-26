"""A finding that says a name is still in its file, when it is not (#2348).

Live instance 2026-12-26: a high `caller-not-updated` finding said two names
"stay in `resourceNames`". Both stood only in the removed line of the diff. The
quote checks in `verify.py` read a span only when it has code shape or is a
snake_case name, so names with hyphens went unjudged.

The proof is the head file alone, never a model's answer, and the result is a
note, never a drop. Anything short of proof keeps the finding: one of its names
is there under any spelling or as part of a longer name, the file builds such a
name from parts, the claim may be about another file, or the finding quotes
other code that is at its anchor.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from personas.code_reviewer.persona import Finding
from personas.code_reviewer.verify import (
    _BLOCKING,
    _DOWNGRADED_SEVERITY,
    _IDENT_RE,
    _quote_window,
    _quoted_code_spans,
)

_SPAN = r"`[^`\n]+`"
_SPAN_RE = re.compile(r"`([^`\n]+)`")
# "`a`, `b` and `c` stay in ...", "`a` is still listed in ...".
_LEFTOVER_RE = re.compile(
    rf"(?P<names>{_SPAN}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_SPAN})*)\s+(?:both\s+)?"
    r"(?:(?:still\s+)?(?:stays?|remains?)|(?:is|are)\s+still|still\s+(?:appears?|stands?|sits?))"
    r"(?:\s+(?:listed|named|present|declared|granted))?\s+(?:in|inside|within|on)\s+",
)
# Where a clause ends. A comma that leads to another place does not end it.
_CLAUSE_END_RE = re.compile(r"[.;:!?](?=\s|$)|,(?!\s+(?:in|inside|within|on|at|of)\b)|\n")
_SENTENCE_END_RE = re.compile(r"[.;!?](?=\s|$)|\n")
_NAME_RE = re.compile(r"[\w.:/@-]{4,120}")
_PATH_RE = re.compile(r"[\w./-]+\.(?:pyi?|jsx?|tsx?|go|rs|ya?ml|json|toml|md|sh|txt|cfg|ini|tf|sql)\b")
# The claim may be about code outside the file, or be a condition.
_ELSEWHERE_RE = re.compile(
    r"\b(?:other|another|elsewhere|callers?|consumers?|siblings?|if|when|unless)\b", re.IGNORECASE,
)
# Text a name is built from: `old-{{ plan }}-key`, `old-$PLAN`, `old-%s`.
_BUILT_RE = re.compile(r"([a-z0-9]+-)[\"']?\s*[{$%+]|(?:\}|%s|\+)\s*[\"']?(-[a-z0-9]+)")

_ABSENT_NOTE = (
    " [Unverified: {names} not in the reviewed head of this file, so this is a "
    "note and does not block.]"
)


@dataclass(frozen=True, slots=True)
class AbsentName:
    finding: Finding  # the finding as it arrived
    names: tuple[str, ...]  # the names its file does not hold


def _plain(text: str) -> str:
    return text.lower().replace("_", "-")


def _may_hold(source: str, name: str) -> bool:
    """Whether `source` holds `name` in any spelling, inside a longer name, by
    its last part, or in pieces it puts together."""
    text, wanted = _plain(source), _plain(name)
    last = re.split(r"[/:.@]", wanted)[-1]
    if wanted in text or (len(last) >= 4 and last in text):
        return True
    return any(
        piece in wanted for match in _BUILT_RE.finditer(text) for piece in match.groups() if piece
    )


def _is_about(path: str, source: str, before: str, place: str) -> bool:
    """Whether a claim, with the text `before` it in its sentence and the
    `place` it names, can only be about the file at `path`."""
    if _ELSEWHERE_RE.search(before) or _ELSEWHERE_RE.search(place):
        return False
    paths = _PATH_RE.findall(f"{before} {place}")
    if paths:
        return all(path == p or path.endswith(f"/{p}") for p in paths)
    if place.startswith("this file"):
        return True
    container = _SPAN_RE.match(place.removeprefix("the "))
    return container is not None and container.group(1) in source


def _absent_names(finding: Finding, source: str) -> tuple[str, ...]:
    """The names of every leftover claim in the message when the file holds
    none of them; empty when one claim is true or cannot be judged."""
    message = finding.message
    names: list[str] = []
    rest = message
    for claim in _LEFTOVER_RE.finditer(message):
        before = _SENTENCE_END_RE.split(message[: claim.start()])[-1]
        place = _CLAUSE_END_RE.split(message[claim.end():])[0]
        if not _is_about(finding.file, source, before, place):
            return ()
        claimed = _SPAN_RE.findall(claim["names"])
        if any(_PATH_RE.search(n) or not _NAME_RE.fullmatch(n) for n in claimed):
            return ()
        if any(_may_hold(source, n) for n in claimed):
            return ()
        names += claimed
        rest = rest.replace(claim.group(0) + place, "")
    if not names or _quotes_the_anchor(replace(finding, message=rest), source):
        return ()
    return tuple(dict.fromkeys(names))


def _quotes_the_anchor(finding: Finding, source: str) -> bool:
    """Whether the message quotes code that is at its anchor."""
    words = set(_IDENT_RE.findall(_quote_window(source, finding.line) or ""))
    return any(
        words.issuperset(_IDENT_RE.findall(span)) for span in _quoted_code_spans(finding.message)
    )


def downgrade_absent_names(
    findings: tuple[Finding, ...], file_contents: dict[str, str],
) -> tuple[tuple[Finding, ...], tuple[AbsentName, ...]]:
    """Turn each blocking finding that says a name is still in its file, when
    the head file does not hold it, into a note.

    Returns (findings, rows). Order is kept and an untouched finding is the
    same object. Never raises: an error keeps the finding."""
    out: list[Finding] = []
    rows: list[AbsentName] = []
    for finding in findings:
        source = file_contents.get(finding.file)
        names: tuple[str, ...] = ()
        if finding.severity in _BLOCKING and source is not None:
            try:
                names = _absent_names(finding, source)
            except Exception:  # noqa: BLE001 - verification must never abort a review
                names = ()
        if not names:
            out.append(finding)
            continue
        shown = ", ".join(f"`{n}`" for n in names)
        verb = "is" if len(names) == 1 else "are"
        note = _ABSENT_NOTE.format(names=f"{shown} {verb}")
        out.append(replace(finding, severity=_DOWNGRADED_SEVERITY, message=finding.message + note))
        rows.append(AbsentName(finding, names))
    return tuple(out), tuple(rows)
