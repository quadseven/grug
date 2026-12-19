"""Deterministic check for a state and concurrency race in a changed file (grug#2150).

Elder reads a diff one hunk at a time, so a check-then-act race shows up in
the code's shape rather than in any single line. This scan fires on that shape
in added TypeScript, Rust, Swift and Kotlin files and on no other language.

The shape, per function or handler body, in line order:

- a read of shared state: a store read call (`get`, `one`, `findOne`,
  `streak`, `contains` and the like) on a subject, a `.lock()` read, or a
  guard or condition that reads a field the body later writes;
- an interleaving point after that read: an `await`, a `yield`, or, in a Kotlin
  `suspend fun`, any call on a dependency, because it may suspend;
- a write to the same subject after the interleaving point, where the write
  depends on the read: it names the bound value, a name derived from it, or a
  key the read was keyed by.

A read inside a `withLock { }` or `synchronized (...) { }` block is not
judged. A read whose first same-subject write comes before the interleaving
point is not judged either: no other caller can interleave there.

One medium `state-concurrency-race` finding per race, at the write line, naming
the state, the interleaving point and the overlapping call. Advisory: medium
never blocks, and the suggestion carries the pass-1 model-test prompt.

Pure: hunks and file contents in; findings out.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from personas.code_reviewer.diff_parser import DiffHunk, added_lines
from personas.code_reviewer.persona import Finding

RULE = "state-concurrency-race"
COVERED_SUFFIXES = (".ts", ".tsx", ".rs", ".swift", ".kt")
# Bounds, so one crafted file cannot make the scan costly.
MAX_FILE_BYTES = 512_000
MAX_LINES = 5_000
MAX_CALL_LINES = 12

_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_FUNC_RE = re.compile(r"\b(?:fn|func|fun|function)\s+(\w+)")
_ARROW_OPEN_RE = re.compile(r"=>\s*\{\s*$")
_READ_CALL_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*\??\.\s*"
    r"((?:get|one|findOne|find|select|load|fetch|read|query|lookup|contains|has"
    r"|streak|nextPending|peek|count)\w*)\s*\("
)
_LOCK_READ_RE = re.compile(r"\b([A-Za-z_]\w*)\.lock\(\)")
_WRITE_CALL_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*\??\.\s*"
    r"((?:set|put|insert|update|upsert|save|store|add|remove|delete|mark|grant"
    r"|append|push|write)\w*)\s*\("
)
_ASSIGN_RE = re.compile(r"^\s*(?:(?:this|self)\.)?([A-Za-z_]\w*)(?:\.[A-Za-z_]\w*)?\s*[-+*]?=(?!=)")
_BINDING_RE = re.compile(
    r"^\s*(?:let|const|var|val)\s+(?:mut\s+)?([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(.+)$"
)
_GUARD_BINDING_RE = re.compile(r"=\s*([A-Za-z_]\w*)\.lock\(\)\.unwrap\(\)\s*;?\s*$")
_SQL_READ_RE = re.compile(r"(?i)\bFROM\s+([A-Za-z_]\w*)")
_SQL_WRITE_RE = re.compile(r"(?i)\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+([A-Za-z_]\w*)")
_SUSPEND_RE = re.compile(r"\bawait\b|\byield\b")
_CALL_RE = re.compile(r"\b\w+\s*\??\.\s*\w+\s*\(")
_CONDITION_RE = re.compile(r"^\s*(?:if|guard|while)\b")
_LOCK_OPEN_RE = re.compile(r"\bwithLock\s*\{|\bsynchronized\s*\(.*\)\s*\{")
# A falsifier refutation of a race finding counts only when its reasoning names
# a guard the code shows: a lock, a transaction, a compare-and-set, an atomic
# step. That no test shows the race is not a guard.
_GUARD_RE = re.compile(
    r"\b(?:lock|mutex|transaction|tx|atomic|compare-and-set|compare and set|"
    r"conditional|put_if_absent|for update|actor|withlock|synchronized|"
    r"serializ\w*|lease|isolation|idempoten\w*)\b",
    re.IGNORECASE,
)
_KEYWORDS = frozenset({
    "if", "else", "guard", "let", "const", "var", "val", "return", "true", "false",
    "nil", "null", "not", "await", "async", "new", "in", "is", "mut", "try", "throw",
    "self", "this", "Ok", "Err", "Some", "None", "and", "or",
})

PROMPT = (
    "Prove or clear this race with a pass-1 model test before you change the code.\n"
    "1. One target: the function `{fn}` in `{path}`, where the write at line {write} "
    "acts on the value read at line {read}.\n"
    "2. Two to four actions: two overlapping calls to `{fn}` with the same key, plus at "
    "most two setup or read actions.\n"
    "3. One or two invariants that must hold after both calls, for example the stored "
    "value never drops below what the calls allow, or one holder at a time.\n"
    "4. Plant the bug in a scratch copy: remove the guard or the atomic step at line "
    "{write}. The test must fail with the planted bug and show the invariant broken.\n"
    "5. Record the replay command and its token, and run it once with the planted bug "
    "(it fails) and once without it (it passes).\n"
    "6. Revert the planted bug, keep the test in the repo's own test command, and stop "
    "at pass 1 unless it finds nothing and a deeper run is justified.\n"
    "Check the finding first: if the code already serializes these calls, record why "
    "and close it."
)


@dataclass(frozen=True, slots=True)
class _Read:
    line: int
    subjects: frozenset[str]
    keys: frozenset[str]
    bound: str | None


@dataclass(frozen=True, slots=True)
class _Write:
    line: int
    subjects: frozenset[str]
    names: frozenset[str]


def refutation_names_guard(reasoning: str) -> bool:
    """True when a refutation's reasoning names a guard the code shows."""
    return _GUARD_RE.search(reasoning) is not None


def _is_comment(text: str) -> bool:
    return text.lstrip().startswith(("//", "/*", "*", "#"))


def _block_end(lines: list[str], start: int) -> int | None:
    """1-based line of the close of the block opened on `start`, or None."""
    depth = 0
    opened = False
    for n in range(start, len(lines) + 1):
        text = lines[n - 1]
        depth += text.count("{") - text.count("}")
        opened = opened or "{" in text
        if opened and depth <= 0:
            return n
    return None


def _units(lines: list[str]) -> Iterator[tuple[int, int, str, bool]]:
    """Each function or handler body: (first line, last line, name, suspend fn)."""
    for n, text in enumerate(lines, start=1):
        if _is_comment(text):
            continue
        func = _FUNC_RE.search(text)
        if not ((func and "{" in text) or _ARROW_OPEN_RE.search(text)):
            continue
        end = _block_end(lines, n)
        if end is None:
            continue
        name = func.group(1) if func else "handler"
        yield n, end, name, "suspend fun" in text


def _scope_end(lines: list[str], start: int, hi: int) -> int:
    """Last line of the block that holds line `start`, capped at `hi`."""
    depth = 0
    for n in range(start, hi + 1):
        depth += lines[n - 1].count("{") - lines[n - 1].count("}")
        if depth < 0:
            return n
    return hi


def _guard_scope(lines: list[str], n: int, hi: int) -> range | None:
    """Lines a lock guard bound on line `n` is held: to the end of its block, or
    to a `drop(guard)` that releases it first. None when `n` binds no guard."""
    bind = _BINDING_RE.match(lines[n - 1])
    if not bind or not _GUARD_BINDING_RE.search(lines[n - 1]):
        return None
    end = _scope_end(lines, n, hi)
    drop = re.compile(rf"\bdrop\(\s*{re.escape(bind.group(1))}\s*\)")
    for k in range(n + 1, end + 1):
        if drop.search(lines[k - 1]):
            return range(n, k)
    return range(n, end + 1)


def _locked_lines(lines: list[str], lo: int, hi: int) -> set[int]:
    """Lines inside a `withLock` or `synchronized` block."""
    locked: set[int] = set()
    for n in range(lo, hi + 1):
        if not _is_comment(lines[n - 1]) and _LOCK_OPEN_RE.search(lines[n - 1]):
            end = _block_end(lines, n) or n
            locked.update(range(n, end + 1))
    return locked


def _guard_scopes(lines: list[str], lo: int, hi: int) -> list[range]:
    """The span each lock guard bound from `.lock().unwrap()` is held."""
    scopes = (_guard_scope(lines, n, hi) for n in range(lo, hi + 1))
    return [r for r in scopes if r]


def _args(lines: list[str], n: int, open_at: int) -> str:
    """The call's text from its `(` to the matching `)`, which may sit on a later
    line; bounded to MAX_CALL_LINES so one unclosed call stays cheap."""
    depth = 0
    parts: list[str] = []
    for k in range(n, min(len(lines), n + MAX_CALL_LINES - 1) + 1):
        text = lines[k - 1]
        start = open_at if k == n else 0
        for i in range(start, len(text)):
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
                if depth == 0:
                    parts.append(text[start:i + 1])
                    return "\n".join(parts)
        parts.append(text[start:])
    return "\n".join(parts)


def _names(text: str) -> frozenset[str]:
    return frozenset(w for w in _IDENT_RE.findall(text) if w not in _KEYWORDS)


@dataclass(slots=True)
class _Facts:
    """What one function or handler body reads, writes and yields on."""

    aliases: dict[str, str] = field(default_factory=dict)
    bindings: list[tuple[int, str, frozenset[str]]] = field(default_factory=list)
    reads: list[_Read] = field(default_factory=list)
    cond_reads: list[tuple[int, frozenset[str]]] = field(default_factory=list)
    writes: list[_Write] = field(default_factory=list)
    assigned: set[str] = field(default_factory=set)
    suspends: list[int] = field(default_factory=list)


def _collect_reads(facts: _Facts, lines: list[str], n: int, bound: str | None) -> bool:
    """Record the reads on line `n`; True when it holds any."""
    text = lines[n - 1]
    found = False
    for m in _READ_CALL_RE.finditer(text):
        args = _args(lines, n, m.end() - 1)
        tables = frozenset(_SQL_READ_RE.findall(args))
        subjects = tables or frozenset({m.group(1)})
        facts.reads.append(_Read(n, subjects, _names(args), bound))
        found = True
    for m in _LOCK_READ_RE.finditer(text):
        facts.reads.append(_Read(n, frozenset({m.group(1)}), frozenset(), bound))
        found = True
    return found


def _collect_writes(facts: _Facts, lines: list[str], n: int, is_binding: bool) -> None:
    """Record the writes on line `n`: store calls, SQL writes, assignments."""
    text = lines[n - 1]
    sql_tables = frozenset(_SQL_WRITE_RE.findall(text))
    for m in _WRITE_CALL_RE.finditer(text):
        subject = facts.aliases.get(m.group(1), m.group(1))
        call = _args(lines, n, m.end() - 1)
        facts.writes.append(_Write(
            n, sql_tables or frozenset({subject}), _names(text) | _names(call),
        ))
    if sql_tables and not _WRITE_CALL_RE.search(text):
        facts.writes.append(_Write(n, sql_tables, _names(text)))
    assign = None if is_binding else _ASSIGN_RE.match(text)
    if assign:
        target = facts.aliases.get(assign.group(1), assign.group(1))
        facts.assigned.add(target)
        facts.writes.append(_Write(n, frozenset({target}), _names(text)))


def _collect_line(facts: _Facts, lines: list[str], n: int, suspend_fn: bool) -> None:
    text = lines[n - 1]
    bind = _BINDING_RE.match(text)
    if bind:
        facts.bindings.append((n, bind.group(1), _names(bind.group(2))))
        guard = _GUARD_BINDING_RE.search(text)
        if guard:
            facts.aliases[bind.group(1)] = guard.group(1)
    read_here = _collect_reads(facts, lines, n, bind.group(1) if bind else None)
    if _CONDITION_RE.match(text) and not read_here:
        facts.cond_reads.append((n, _names(text)))
    _collect_writes(facts, lines, n, bind is not None)
    if _SUSPEND_RE.search(text) or (suspend_fn and _CALL_RE.search(text)):
        facts.suspends.append(n)


def _unit_races(
    path: str, lines: list[str], lo: int, hi: int, fn: str, suspend_fn: bool,
) -> Iterator[Finding]:
    locked = _locked_lines(lines, lo, hi)
    guards = _guard_scopes(lines, lo, hi)
    facts = _Facts()
    for n in range(lo, hi + 1):
        if not _is_comment(lines[n - 1]):
            _collect_line(facts, lines, n, suspend_fn)
    for n, names in facts.cond_reads:
        hit = names & facts.assigned
        if hit:
            facts.reads.append(_Read(n, frozenset(hit), names, None))
    yield from _races(
        path, lines, fn, facts.reads, facts.writes, facts.bindings, facts.suspends,
        locked, guards,
    )


def _state_name(lines: list[str], subjects: frozenset[str], write_line: int) -> str:
    """The shared subject the write names first, so the message points at the
    store the write acts on; ties break by name, so the output never varies."""
    text = lines[write_line - 1]
    return min(subjects, key=lambda s: (text.find(s) if s in text else len(text), s))


def _first_write(r: _Read, writes: list[_Write], guards: list[range]) -> _Write | None:
    """The first write to the read's state after it, unless one lock guard is
    held from the read to that write."""
    later = [w for w in writes if w.line > r.line and w.subjects & r.subjects]
    if not later:
        return None
    first = min(later, key=lambda w: w.line)
    if any(r.line in g and first.line in g for g in guards):
        return None
    return first


def _depends_on_read(
    r: _Read, first: _Write, bindings: list[tuple[int, str, frozenset[str]]],
) -> bool:
    """True when the write names the read's value, a name derived from it, or a
    key the read was keyed by."""
    tainted = set(r.keys) | ({r.bound} if r.bound else set())
    for bn, name, rhs in bindings:
        if r.line < bn < first.line and rhs & tainted:
            tainted.add(name)
    return bool(first.names & tainted)


def _races(
    path: str,
    lines: list[str],
    fn: str,
    reads: list[_Read],
    writes: list[_Write],
    bindings: list[tuple[int, str, frozenset[str]]],
    suspends: list[int],
    locked: set[int],
    guards: list[range],
) -> Iterator[Finding]:
    for r in sorted(reads, key=lambda x: x.line):
        if r.line in locked or not r.subjects:
            continue
        first = _first_write(r, writes, guards)
        if first is None:
            continue
        points = [p for p in suspends if r.line < p <= first.line]
        if not points or not _depends_on_read(r, first, bindings):
            continue
        point = points[0]
        state = _state_name(lines, r.subjects & first.subjects, first.line)
        call = lines[point - 1].strip().replace("`", "'")[:80]
        yield Finding(
            file=path,
            line=first.line,
            severity="medium",
            rule_name=RULE,
            message=(
                f"Race on `{state}`: line {r.line} reads it, line {point} yields to "
                f"another call (`{call}`), and line {first.line} writes it from the value "
                "read before that yield. Two overlapping calls can both pass the read, "
                "and the later write loses the other call's change."
            ),
            suggestion=PROMPT.format(fn=fn, path=path, write=first.line, read=r.line),
            effort="heavy-lift",
            category="correctness",
        )


def _scan_text(path: str, text: str, added: set[int]) -> list[Finding]:
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        return []
    found: dict[int, Finding] = {}
    for lo, hi, fn, suspend_fn in _units(lines):
        for finding in _unit_races(path, lines, lo, hi, fn, suspend_fn):
            if finding.line in added:
                found.setdefault(finding.line, finding)
    return list(found.values())


def scan_state_races(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str],
) -> tuple[Finding, ...]:
    """One medium `state-concurrency-race` finding per race the diff adds."""
    added: dict[str, set[int]] = {}
    for hunk in hunks:
        if hunk.file_path.lower().endswith(COVERED_SUFFIXES):
            added.setdefault(hunk.file_path, set()).update(n for n, _ in added_lines(hunk))
    out: list[Finding] = []
    for path, nums in added.items():
        text = file_contents.get(path)
        if not text or len(text) > MAX_FILE_BYTES:
            continue
        out.extend(_scan_text(path, text, nums))
    return tuple(out)
