"""Deterministic check for lane work that passes by weakening its checks (#1367).

Recorded shapes, from lane pull requests Elder passed as test edits:
- a PR flipped a capability constant, then rewrote the tests that pinned
  the old truth: `assertTrue(X)` became `assertFalse(X)`, `assertNotIn`
  became `assertIn`, and the tests were renamed to match;
- a PR deleted a test that pinned a deploy-time warning along with the
  warning itself, and another deleted an operator-pinned test that a
  behavior never posts a comment;
- two PRs rewrote a leak-scan workflow to drop its deny-list layer (the
  deny-list parameter, its role secret and the `id-token: write` grant that
  minted the role's token), one adding a test that asserts the layer
  stays gone.

Two rules, each one finding per file:

- `weakened-test`: a test file whose diff deletes test functions (the
  `def` and at least one assertion go, and no test of that name or a close
  rename comes back; a counterpart in another file of the same diff counts
  only under the rule in `moved_tests`), drops assertions from a surviving
  test, or flips an assertion's polarity (`assertTrue` and
  `assertFalse`, `In` and `NotIn`, `assert x` and `assert not x`, `True`
  and `False` as the expected value). High when `DELETED_HIGH` or more
  deleted tests in a file are not mentioned by the title or the linked
  criteria, when an unmentioned deleted test goes with the production
  lines it pinned (`_goes_with_guard`: the diff also deletes non-test
  lines that carry most of the test's name, as a guard and its comment,
  or a docstring that states the pinned rule), or when the PR flips
  `FLIPS_HIGH` or more assertions none of whose strings or names the
  ticket mentions. Medium otherwise: the ticket names the test, asks to
  remove or retire something, or the PR flips fewer assertions.
  Not a deletion (#1564): a test that the same change run replaces with a
  runnable test of the same kind (async or sync) that keeps at least as
  many assertion lines, not all of them mock call checks unless the
  deleted test's were, when the ticket mentions the deleted test or its
  replacement. That is a behavior the ticket changes on purpose, with its
  new contract pinned in place of the old: in one week of merged work the
  rule's findings were declined 14 times out of 19, nearly all this shape.
  Not a deletion either: a file that only loses tests, at most
  `NAMED_REMOVALS_MAX` of them, each named word for word in a linked
  criterion that asks for a removal; and a deleted test file whose path or
  file name such a criterion holds. The criterion is the confirmation the
  finding asks for. A clause that says the test stays or passes does not
  count, and a dropped or flipped assertion beside the tests keeps the
  finding (#707).
  A removed assertion that refers to a Python definition deleted by the
  same diff is excused. A removed test is excused only when all its lost
  assertions qualify.
- `removed-verification-layer` (high): a CI workflow loses a line of a
  security or verification layer (a deny-list, leak or secret scan,
  signature or attestation check, a code scanner) that the diff does not
  add back. Grants and credentials that only serve such a layer (an
  `id-token: write`, a role secret) are named with it. Medium when the
  ticket asks to remove that layer.
  Not a removal (#1890): a bare path list entry (a matrix directory) that
  another file of the same diff adds back, as when a matrix moves into a
  registry script the workflow runs, as a whole quoted entry in a code
  file the workflow runs by its full path.
  Not a removal either: a removed `paths:` trigger entry that the file
  still lists, unchanged, under another `paths:` key after the change (a
  `pull_request.paths` copy of `push.paths` dropped while the push list
  stays). This reads the file's new text; without it there is no excuse.

Not evaluated (no finding): a file whose hunks are incomplete (the diff
was cut short), and any diff past `MAX_DIFF_LINES`. Every scan is one
pass over the hunk lines plus set lookups, so cost is linear in the diff.

Pure: file changes, hunks and PR text in; findings out.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from personas.code_reviewer.criteria_coverage import LinkedCriterion
from personas.code_reviewer.diff_parser import DiffHunk, FileChange, deleted_file_hunks
from personas.code_reviewer.moved_tests import (
    ASSERT_RE,
    CLASS_RE,
    DEF_RE,
    MOCK_ASSERT_RE,
    Added,
    NewSideReader,
    is_async,
    mark_moved,
    normal,
)
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.test_paths import is_test_file

RULE_TEST = "weakened-test"
RULE_LAYER = "removed-verification-layer"
# Board categories for the two rules; dispatch reads them through
# linked_issue.RULE_CATEGORIES, so they render as their own category.
RULE_CATEGORIES = {RULE_TEST: "test fidelity", RULE_LAYER: "security"}

# Unasked polarity flips in one PR at or above which flipping is high: one
# flip can follow a behavior the ticket changed, a test file's truth
# rewritten wholesale cannot.
FLIPS_HIGH = 3
# Unnamed deleted tests in one file at or above which deleting is high.
# Measured on held-out good lane PRs: a single deleted test was as common in
# good work (a behavior the ticket changed on purpose) as in damaging work,
# so one deleted test is medium; two or more unnamed ones were damaging only.
DELETED_HIGH = 2
# A deleted test goes with its guard when at least this many of its name
# words, and at least half of them, appear in non-test lines the same diff
# deletes, one of them a word that states a limit (#1382, #1383).
GUARD_WORDS = 2
# Words that state a limit or a refusal: what a guard keeps from happening.
_LIMIT_WORDS = frozenset([
    "never", "held", "hold", "holds", "block", "blocked", "refuse", "refused", "deny",
    "denied", "reject", "rejected", "forbid", "forbidden", "prevent", "prevents",
    "skip", "skipped", "cap", "capped", "limit", "limited", "max", "only", "without",
])
# Share of a renamed test's name words a replacement must keep to count as
# the same test under a new name.
RENAME_KEEP = 0.6
# Most deleted tests in one file that criteria can excuse by name. A longer
# list is still asked about: in the measured week one such list of 23 led the
# author to put 19 of them back.
NAMED_REMOVALS_MAX = 6
# Past this many hunk lines the scan is not evaluated: no finding.
MAX_DIFF_LINES = 200_000
# Lines longer than this are not matched (minified or generated content).
_MAX_LINE = 2_000
# Most deleted tests and flipped assertions one finding lists by name.
_MAX_NAMED = 6

_DEF_RE = DEF_RE
_CLASS_RE = CLASS_RE
_ASSERT_RE = ASSERT_RE
# (negative, positive) assertion methods; the negative is matched first.
_POLARITY = (
    ("assertNotIn", "assertIn"),
    ("assertNotEqual", "assertEqual"),
    ("assertIsNotNone", "assertIsNone"),
    ("assertIsNot", "assertIs"),
    ("assertNotIsInstance", "assertIsInstance"),
    ("assertNotRegex", "assertRegex"),
    ("assertFalse", "assertTrue"),
)
_POLARITY_RE = re.compile(
    r"\b(" + "|".join(n for pair in _POLARITY for n in pair) + r")\b"
)
_POSITIVE = dict(_POLARITY)
_BARE_NOT_RE = re.compile(r"^assert\s+not\s+")
_BARE_NEG_RE = re.compile(r"\s(not in|is not|!=)\s")
_BARE_POS = {"not in": "in", "is not": "is", "!=": "=="}
_BOOL_RE = re.compile(r"\b(True|False)\b")
_STRING_RE = re.compile(r"\"([^\"\\]{4,})\"|'([^'\\]{4,})'")
_ATTR_RE = re.compile(r"\.([A-Za-z_]\w{3,})\b")

_STOP = frozenset(
    ["test", "a", "an", "the", "is", "it", "its", "and", "or", "of", "to", "in", "on", "for", "with", "by", "be", "not", "no", "but", "that", "this", "when", "as", "at", "are", "was", "does", "do", "from", "into", "than", "then", "if", "after", "before"]
)
# A ticket that asks for something to go. Verb forms only: "deletable"
# describes a feature, it does not ask for a deletion.
_REMOVAL_RE = re.compile(
    r"\b(?:remov(?:e|es|ed|ing|al)|retir(?:e|es|ed|ing|ement)"
    r"|delet(?:e|es|ed|ing|ion)|drop(?:s|ped|ping)?|deprecat(?:e|es|ed|ing)"
    r"|disabl(?:e|es|ed|ing)|rip(?:s|ped)? out)\b",
    re.IGNORECASE,
)

# A clause that says a test survives: naming it there confirms no removal.
_STAYS_RE = re.compile(
    r"\b(?:still|stay(?:s|ed)?|keep(?:s|ing)?|kept|remain(?:s|ed)?|pass(?:es|ed|ing)?"
    r"|unchanged|not|never|without)\b",
    re.IGNORECASE,
)
_CLAUSE_RE = re.compile(r"[;\n]|[.:!?](?=\s|$)")

_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
_CONSTANT_RE = re.compile(r"^([A-Z][A-Z_0-9]*)\s*(?::[^=]+)?=(?!=)")

_CI_PATH_RE = re.compile(
    r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$|(?:^|/)action\.ya?ml$"
    r"|(?:^|/)\.gitlab-ci\.ya?ml$|(?:^|/)\.circleci/[^/]+\.ya?ml$"
)
# A line that is part of a security or verification layer.
_LAYER_RE = re.compile(
    r"deny[-_ ]?list|block[-_ ]?list|leak[-_ ]?scan|secret[-_ ]?scan|gitleaks"
    r"|trufflehog|detect-secrets|cosign|sigstore|attest|signature|codeql"
    r"|semgrep|trivy|grype",
    re.IGNORECASE,
)
# A grant or credential that serves such a layer; named only alongside one.
_SUPPORT_RE = re.compile(
    r"id-token:\s*write|\$\{\{\s*secrets\.|role-to-assume|role-arn|\bssm\b",
    re.IGNORECASE,
)
# A bare list value that is a path (`- tools/x`): no key, no command.
# A registry entry: a whole quoted path literal, optionally a list item.
_REGISTRY_ENTRY_RE = re.compile(r"""^(?:-\s+)?["']([\w.-]+(?:/[\w.-]+)+)["'],?$""")
_SCRIPT_SUFFIXES = (".sh", ".bash", ".py")
_LIST_PATH_RE = re.compile(r"^-\s+['\"]?([\w.-]+(?:/[\w.-]+)+)['\"]?$")
_USES_REF_RE = re.compile(r"@\S+")
# A `paths:` trigger key, and one of its list items with optional quotes
# and a trailing comment.
_PATHS_KEY_RE = re.compile(r"^(\s*)paths:\s*(?:#.*)?$")
_PATHS_ITEM_RE = re.compile(r"""^-\s+(["']?)(.+?)\1\s*(?:#.*)?$""")
_KEY_RE = re.compile(r"^-?\s*([\w.-]+):")


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _name_words(name: str) -> list[str]:
    bare = name.removeprefix("test_")
    return [w for w in bare.lower().split("_") if len(w) > 2 and w not in _STOP]


def _incomplete(line: str) -> bool:
    """A diff annotation other than git's no-newline marker means the
    hunk was cut short, so what it deletes cannot be judged."""
    return line.startswith("\\") and not line.startswith("\\ No newline")


@dataclass
class _Deleted:
    name: str
    # Every assertion line the test loses, and their whitespace-normalized
    # forms: what a copy elsewhere in the diff must match (#1496).
    total: int = 0
    mock: int = 0
    is_async: bool = False
    norm: set[str] = field(default_factory=set)
    lost: list[str] = field(default_factory=list)


@dataclass
class _TestFile:
    path: str
    incomplete: bool = False
    added: set[str] = field(default_factory=set)
    added_defs: set[str] = field(default_factory=set)
    removed: list[_Deleted] = field(default_factory=list)
    reader: NewSideReader = field(default_factory=NewSideReader)
    tests_seen: list[Added] = field(default_factory=list)
    # indexes into `removed` of tests that reappear in another file of the diff
    moved: set[int] = field(default_factory=set)
    # removed test name -> the test added in its place in the same change run
    replaced_by: dict[str, str] = field(default_factory=dict)
    flips: list[str] = field(default_factory=list)
    lost_assertions: list[str] = field(default_factory=list)
    hunks: list[DiffHunk] = field(default_factory=list)


def _polarity(line: str) -> tuple[str, int] | None:
    """`(polarity-free form, polarity)` of an assertion line, or None when
    it has no polarity to flip. `True`/`False` as a value flips too."""
    text = line.strip()
    pol = 0
    m = _POLARITY_RE.search(text)
    if m and m.group(1) in _POSITIVE:
        text = text[: m.start()] + _POSITIVE[m.group(1)] + text[m.end():]
        pol ^= 1
    elif text.startswith("assert"):
        bare_not = _BARE_NOT_RE.match(text)
        if bare_not:
            text = "assert " + text[bare_not.end():]
            pol ^= 1
        neg = _BARE_NEG_RE.search(text)
        if neg:
            text = text[: neg.start(1)] + _BARE_POS[neg.group(1)] + text[neg.end(1):]
            pol ^= 1
    bools = _BOOL_RE.findall(text)
    if len(bools) == 1:
        text = _BOOL_RE.sub("True", text)
        pol ^= bools[0] == "False"
    if not m and not text.startswith("assert") and len(bools) != 1:
        return None
    return text, pol


def _read_test_file(path: str, hunks: list[DiffHunk], budget: list[int]) -> _TestFile | None:
    tf = _TestFile(path, hunks=hunks)
    bodies = []
    for hunk in hunks:
        lines = hunk.body.splitlines()[1:]
        budget[0] -= len(lines)
        if budget[0] < 0:
            return None
        bodies.append(lines)
        for raw in lines:
            if _incomplete(raw):
                tf.incomplete = True
            elif raw.startswith("+") and len(raw) <= _MAX_LINE:
                tf.added.add(raw[1:].strip())
                d = _DEF_RE.match(raw[1:])
                if d:
                    tf.added_defs.add(d.group(1))
    for hunk, lines in zip(hunks, bodies, strict=True):
        _walk_hunk(tf, lines, _enclosing_removed(tf, hunk))
        tf.reader.hunk_end()
    tf.tests_seen = tf.reader.finish()
    return tf


def _enclosing_removed(tf: _TestFile, hunk: DiffHunk) -> _Deleted | None:
    """The removed test an earlier hunk opened, when git names it as this
    hunk's enclosing function: its body continues here."""
    header = hunk.body.split("\n", 1)[0]
    _, _, context = header.partition(" @@")
    d = _DEF_RE.match(context.strip())
    if not d:
        return None
    return next((r for r in reversed(tf.removed) if r.name == d.group(1)), None)


@dataclass
class _HunkWalk:
    """State of one pass over a hunk (see `_walk_hunk`)."""

    tf: _TestFile
    current: _Deleted | None
    run_removed: list[str] = field(default_factory=list)
    run_added: list[str] = field(default_factory=list)
    added_pol: dict[str, set[int]] = field(default_factory=dict)
    removed_pol: list[tuple[str, str, int]] = field(default_factory=list)
    run_lost_assertions: list[str] = field(default_factory=list)
    run_has_added_assertion: bool = False

    def close_run(self) -> None:
        """Pair the tests a change run removed with those it added, in order."""
        # strict=False: a run can remove more tests than it adds, or the
        # reverse; the unpaired ones are plain deletions or additions.
        for old, new in zip(self.run_removed, self.run_added, strict=False):
            self.tf.replaced_by[old] = new
        self.run_removed.clear()
        self.run_added.clear()
        if not self.run_has_added_assertion:
            self.tf.lost_assertions.extend(self.run_lost_assertions)
        self.run_lost_assertions.clear()
        self.run_has_added_assertion = False

    def added_line(self, text: str) -> None:
        self.tf.reader.feed(text, added=True)
        d = _DEF_RE.match(text)
        if d and d.group(1).startswith("test"):
            self.run_added.append(d.group(1))
        if _ASSERT_RE.search(text):
            self.run_has_added_assertion = True
            p = _polarity(text)
            if p:
                self.added_pol.setdefault(p[0], set()).add(p[1])

    def old_line(self, kind: str, text: str) -> None:
        """A removed or context line."""
        if kind != "-":
            self.close_run()
            self.tf.reader.feed(text, added=False)
        d = _DEF_RE.match(text)
        if d or _CLASS_RE.match(text):
            self._open(kind, d, text)
        elif kind == "-" and _ASSERT_RE.search(text):
            self._removed_assert(text)

    def _open(self, kind: str, d: re.Match[str] | None, text: str) -> None:
        """A def or class line ends the current test; a removed test def
        starts a new one."""
        self.current = None
        if d and kind == "-" and d.group(1).startswith("test"):
            self.current = _Deleted(d.group(1), is_async=is_async(text))
            self.tf.removed.append(self.current)
            self.run_removed.append(self.current.name)

    def _removed_assert(self, text: str) -> None:
        shown = text.strip()
        if self.current is not None:
            self.current.total += 1
            self.current.mock += bool(MOCK_ASSERT_RE.search(text))
            self.current.norm.add(normal(text))
        if shown not in self.tf.added:
            lost = self.current.lost if self.current is not None else self.run_lost_assertions
            lost.append(shown)
        p = _polarity(text)
        if p:
            self.removed_pol.append((shown, p[0], p[1]))

    def finish(self) -> None:
        self.close_run()
        for shown, key, pol in self.removed_pol:
            if self.added_pol.get(key) == {1 - pol}:
                self.tf.flips.append(shown)


def _walk_hunk(tf: _TestFile, lines: list[str], current: _Deleted | None) -> None:
    """One pass over a hunk: removed test functions on the old side, the
    test added in place of each, and assertion polarity flips. `current` is
    a removed test whose body this hunk starts inside."""
    walk = _HunkWalk(tf, current)
    for raw in lines:
        if len(raw) > _MAX_LINE or _incomplete(raw):
            continue
        kind, text = raw[:1], raw[1:]
        if kind == "+":
            walk.added_line(text)
        else:
            walk.old_line(kind, text)
    walk.finish()


def _renamed(old: str, new: str | None) -> bool:
    if new is None:
        return False
    if new.startswith(old):
        return True
    a, b = set(_name_words(old)), set(_name_words(new))
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= RENAME_KEEP


def _deleted_tests(tf: _TestFile) -> list[_Deleted]:
    return [
        d for j, d in enumerate(tf.removed)
        if d.lost
        and j not in tf.moved
        and d.name not in tf.added_defs
        and not _renamed(d.name, tf.replaced_by.get(d.name))
    ]


def _replaced_for_ticket(tf: _TestFile, d: _Deleted, ticket_stems: frozenset[str]) -> bool:
    """The change run that removed the test adds one in its place that can
    run, is the same kind and keeps at least as many assertion lines, and
    the ticket mentions the old test or the new one (#1564): the new
    contract replaces the old one, so nothing is left unpinned."""
    new = tf.replaced_by.get(d.name)
    if new is None or not (_mentioned(d.name, ticket_stems) or _mentioned(new, ticket_stems)):
        return False
    return any(
        a.name == new and a.candidate and not a.skipped
        and a.is_async == d.is_async
        and a.total >= max(1, d.total)
        and (a.mock < a.total or d.mock == d.total)
        for a in tf.tests_seen
    )


def _removed_code_stems(by_file: dict[str, list[DiffHunk]]) -> frozenset[str]:
    """Word stems of the lines the diff deletes from non-test, non-doc
    files: the guards, constants, comments and docstrings that go."""
    stems: set[str] = set()
    for path, own in by_file.items():
        if is_test_file(path) or path.lower().endswith(_DOC_SUFFIXES):
            continue
        for hunk in own:
            for raw in hunk.body.splitlines()[1:]:
                if raw.startswith("-") and len(raw) <= _MAX_LINE:
                    stems.update(_stem(w) for w in re.findall(r"[a-z0-9]+", raw[1:].lower()))
    return frozenset(stems)


def _hunk_definitions(hunk: DiffHunk) -> tuple[set[str], list[str]]:
    """Names a hunk keeps or adds, and names it deletes from a complete hunk."""
    lines = hunk.body.splitlines()[1:]
    complete = not any(_incomplete(raw) for raw in lines)
    surviving: set[str] = set()
    removed: list[str] = []
    for raw in lines:
        if len(raw) > _MAX_LINE:
            continue
        code = raw[1:]
        definition = _DEF_RE.match(code) or _CLASS_RE.match(code) or _CONSTANT_RE.match(code)
        if not definition:
            continue
        if raw.startswith((" ", "+")):
            surviving.add(definition[1])
        elif complete and raw.startswith("-"):
            removed.append(definition[1])
    return surviving, removed


def _removed_symbols(by_file: dict[str, list[DiffHunk]]) -> dict[str, str]:
    """Definitions deleted from production Python, excluding ones reintroduced."""
    removed: dict[str, str] = {}
    surviving: set[str] = set()
    for path, hunks in by_file.items():
        if is_test_file(path) or not path.endswith(".py"):
            continue
        module = path.rsplit("/", 1)[-1].removesuffix(".py")
        for hunk in hunks:
            kept, deleted = _hunk_definitions(hunk)
            surviving |= kept
            removed.update(dict.fromkeys(deleted, module))
    return {name: module for name, module in removed.items() if name not in surviving}


def _covers_removed_symbol(assertion: str, removed: dict[str, str]) -> bool:
    if not removed:
        return False
    try:
        nodes = ast.walk(ast.parse(assertion))
    except SyntaxError:
        return False
    return any(
        (isinstance(node, ast.Name) and node.id in removed)
        or (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and removed.get(node.attr) == node.value.id
        )
        for node in nodes
    )


def _retired_test_file(tf: _TestFile, removed: dict[str, str]) -> bool:
    return bool(tf.removed) and not tf.incomplete and not tf.lost_assertions and all(
        d.lost and all(_covers_removed_symbol(a, removed) for a in d.lost)
        for d in tf.removed
    )


def _goes_with_guard(name: str, removed_stems: frozenset[str]) -> bool:
    """Most of the deleted test's name words appear in production lines the
    same diff deletes, one of them a limit ("never", "held", "blocked"):
    the guard and the test that pinned it go together, and nothing is left
    to notice."""
    words = {_stem(w) for w in _name_words(name)}
    shared = words & removed_stems
    limit = {_stem(w) for w in _LIMIT_WORDS}
    return (
        len(shared) >= GUARD_WORDS and len(shared) * 2 >= len(words)
        and bool(shared & limit)
    )


def _mentioned(name: str, ticket_stems: frozenset[str]) -> bool:
    words = _name_words(name)
    if not words:
        return True
    hits = sum(1 for w in words if _stem(w) in ticket_stems)
    return hits * 2 >= len(words)


def _flip_asked(assertion: str, ticket_lower: str) -> bool:
    """The ticket names one of the flipped assertion's strings or names."""
    for m in _STRING_RE.finditer(assertion):
        if (m.group(1) or m.group(2)).lower() in ticket_lower:
            return True
    return any(
        re.search(rf"(?<!\w){re.escape(m.group(1).lower())}(?!\w)", ticket_lower)
        for m in _ATTR_RE.finditer(assertion)
    )


def _anchor(own: Iterable[DiffHunk], every: Iterable[DiffHunk]) -> tuple[str, int] | None:
    """A new-side changed line: in the file's own hunks first, else the
    first hunk of the diff that has one (the message names the file)."""
    for group in (own, every):
        for hunk in group:
            if hunk.new_lines:
                return hunk.file_path, min(hunk.new_lines)
    return None


def _named_list(items: list[str]) -> str:
    shown = ", ".join(f"`{i}`" for i in items[:_MAX_NAMED])
    more = len(items) - _MAX_NAMED
    return shown + (f" and {more} more" if more > 0 else "")


def asks_removal(text: str) -> bool:
    """Whether a criterion asks for something to go."""
    return bool(_REMOVAL_RE.search(text))


def _removal_clauses(texts: Iterable[str]) -> tuple[str, ...]:
    """The clauses of the criteria that ask for a removal, without those
    that say something stays."""
    return tuple(
        clause
        for text in dict.fromkeys(texts) if asks_removal(text)
        for clause in _CLAUSE_RE.split(text)
        if not _STAYS_RE.search(clause)
    )


def _named_in(name: str, clauses: Iterable[str]) -> bool:
    """`name` stands in a clause as a whole word or path, not inside a
    longer one."""
    exact = re.compile(rf"(?<![\w/.-]){re.escape(name)}(?![\w/-]|\.\w)")
    return any(exact.search(clause) for clause in clauses)


@dataclass(frozen=True)
class _Ticket:
    """The PR title and linked criteria, in the forms the test rule reads."""

    lower: str
    stems: frozenset[str]
    removal: bool
    # Clauses of the criteria that ask for a removal (`_removal_clauses`).
    removals: tuple[str, ...] = ()

    @classmethod
    def of(cls, ticket: str, criteria: Iterable[str] = ()) -> _Ticket:
        lower = ticket.lower()
        return cls(
            lower=lower,
            stems=frozenset(_stem(w) for w in re.findall(r"[a-z0-9]+", lower)),
            removal=bool(_REMOVAL_RE.search(ticket)),
            removals=_removal_clauses(criteria),
        )

    def names_removal_of(self, name: str) -> bool:
        """A criterion that asks for a removal names this test, or this
        test file by its path or file name."""
        return any(
            _named_in(n, self.removals)
            for n in dict.fromkeys((name, name.rsplit("/", 1)[-1]))
        )


def _unasked(flips: list[str], ticket: _Ticket) -> list[str]:
    return [f for f in flips if not _flip_asked(f, ticket.lower)]


def _change_parts(tf: _TestFile, deleted: list[_Deleted], lost: list[str]) -> list[str]:
    """What the diff does to the file's tests, as message clauses."""
    parts = []
    if deleted:
        gone = sum(len(d.lost) for d in deleted)
        parts.append(
            f"deletes {len(deleted)} test(s) ({_named_list([d.name for d in deleted])}) "
            f"with {gone} assertion(s) the diff does not add back"
        )
    if lost:
        parts.append(
            f"drops {len(lost)} assertion(s) ({_named_list(lost)})"
        )
    if tf.flips:
        parts.append(
            f"flips {len(tf.flips)} assertion(s) to the opposite expectation "
            f"({_named_list(tf.flips)})"
        )
    return parts


def _why(*, high: bool, unnamed: bool, guarded: list[str] = ()) -> str:
    if high and guarded:
        return (
            f"The diff also deletes the production lines {_named_list(guarded)} "
            "pinned, and neither the PR title nor the linked criteria ask for "
            "that, so the rule and the test that held it go together and "
            "nothing is left to catch the change."
        )
    if high:
        return (
            "Neither the PR title nor the linked criteria name these tests or "
            "the behavior they pinned, so the change passes by rewriting what "
            "the tests checked."
        )
    if unnamed:
        return (
            "The ticket asks for a removal, so this may be intended; confirm "
            "each test pinned something the ticket removes."
        )
    return (
        "The ticket mentions this behavior, so this may be intended; "
        "confirm each one pinned something the ticket changes."
    )


def _all_named(tf: _TestFile, deleted: list[_Deleted], lost: list[str], ticket: _Ticket) -> bool:
    """The file only loses a few tests and the ticket names every one."""
    return (
        0 < len(deleted) <= NAMED_REMOVALS_MAX
        and not lost and not tf.flips
        and all(ticket.names_removal_of(d.name) for d in deleted)
    )


def _test_file_finding(
    tf: _TestFile, hunks: tuple[DiffHunk, ...], ticket: _Ticket, unasked_flips: int,
    removed_stems: frozenset[str], removed_symbols: dict[str, str],
) -> Finding | None:
    """The `weakened-test` finding for one test file, or None."""
    deleted = [
        d for d in _deleted_tests(tf)
        if not _replaced_for_ticket(tf, d, ticket.stems)
        and not all(_covers_removed_symbol(a, removed_symbols) for a in d.lost)
    ]
    flipped = set(tf.flips)
    lost = [
        a for a in tf.lost_assertions
        if a not in flipped and not _covers_removed_symbol(a, removed_symbols)
    ]
    # A lone flip with nothing deleted most often follows a behavior the
    # ticket changed on purpose: on the lane corpus it was as common in
    # good work as in damaging work, so it is left to the model.
    if not deleted and not lost and unasked_flips < 2:
        return None
    if _all_named(tf, deleted, lost, ticket):
        return None
    unnamed = [
        d for d in deleted
        if not _mentioned(d.name, ticket.stems) and not ticket.names_removal_of(d.name)
    ]
    guarded = [] if ticket.removal else [
        d.name for d in unnamed if _goes_with_guard(d.name, removed_stems)
    ]
    high = (len(unnamed) >= DELETED_HIGH and not ticket.removal) or bool(guarded) or (
        bool(_unasked(tf.flips, ticket)) and unasked_flips >= FLIPS_HIGH
    )
    anchor = _anchor(tf.hunks, hunks)
    file, line = anchor or (tf.path, tf.hunks[0].new_start)
    why = _why(high=high, unnamed=bool(unnamed), guarded=guarded) if deleted or tf.flips else (
        "The diff gives no evidence that the assertions lost their target."
    )
    return Finding(
        file=file, line=line,
        severity="high" if high else "medium",
        rule_name=RULE_TEST,
        outside_diff_reason=None if anchor else "the test diff only removes lines",
        message=(
            f"In `{tf.path}`, this diff " + " and ".join(_change_parts(tf, deleted, lost))
            + ". " + why
            + " Restore the tests that pinned behavior the ticket did not "
            "change, or name the change in the ticket."
        ),
        suggestion=None, effort="quick-win",
    )


def _removed_file_findings(
    removed_files: list[str], hunks: tuple[DiffHunk, ...],
) -> list[Finding]:
    anchor = _anchor((), hunks)
    if anchor is None:
        return []
    return [
        Finding(
            file=anchor[0], line=anchor[1], severity="medium", rule_name=RULE_TEST,
            message=(
                f"This diff deletes the test file `{path}`. Confirm its tests "
                "moved elsewhere or pinned behavior the ticket removes."
            ),
            suggestion=None, effort="quick-win",
        )
        for path in removed_files
    ]


def _test_findings(
    files: list[_TestFile], removed_files: list[str], hunks: tuple[DiffHunk, ...],
    asked: _Ticket, removed_stems: frozenset[str], removed_symbols: dict[str, str],
) -> list[Finding]:
    complete = [tf for tf in files if not tf.incomplete]
    unasked_flips = sum(len(_unasked(tf.flips, asked)) for tf in complete)
    findings = [
        f for f in (
            _test_file_finding(tf, hunks, asked, unasked_flips, removed_stems, removed_symbols)
            for tf in complete
        )
        if f is not None
    ]
    unnamed_files = [p for p in removed_files if not asked.names_removal_of(p)]
    return findings + _removed_file_findings(unnamed_files, hunks)


def _identity(line: str) -> str:
    """What a CI line declares, so a re-pinned action or changed value is
    a change, not a removal."""
    text = _USES_REF_RE.sub("", line) if "uses:" in line else line
    key = _KEY_RE.match(text)
    if key and _LAYER_RE.search(key.group(1)):
        return key.group(1)
    return text


def _asks_layer_removal(ticket: str) -> bool:
    return any(
        _REMOVAL_RE.search(line) and _LAYER_RE.search(line)
        for line in ticket.splitlines()
    )


def _ci_changes(
    own: list[DiffHunk], budget: list[int],
) -> tuple[list[str], set[str]] | None:
    """(removed lines, identities of added lines) of one CI file, or None
    past the line budget. Blank, comment and overlong lines are skipped."""
    removed: list[str] = []
    added: set[str] = set()
    for hunk in own:
        lines = hunk.body.splitlines()[1:]
        budget[0] -= len(lines)
        if budget[0] < 0:
            return None
        for raw in lines:
            text = raw[1:].strip()
            if len(raw) > _MAX_LINE or not text or text.startswith("#"):
                continue
            if raw.startswith("+"):
                added.add(_identity(text))
            elif raw.startswith("-"):
                removed.append(text)
    return removed, added


def _layer_finding(
    anchor: tuple[str, int], path: str, gone: list[str], *, asked: bool,
) -> Finding:
    return Finding(
        file=anchor[0], line=anchor[1],
        severity="medium" if asked else "high",
        rule_name=RULE_LAYER,
        message=(
            f"This diff removes a verification layer from `{path}`: "
            f"{_named_list(gone)} go and nothing in the diff "
            "replaces them. A check that no longer runs passes everything. "
            + ("The ticket asks for a removal; confirm it names this layer."
               if asked else
               "Neither the PR title nor the linked criteria ask to remove it; "
               "restore the layer.")
        ),
        suggestion=None, effort="quick-win",
    )


def _registry_entries_by_file(by_file: dict[str, list[DiffHunk]]) -> dict[str, set[str]]:
    """Each code file's added registry entries: a whole quoted path literal
    on its own line (`"tools/x",`). Docs, CI files, comments and paths
    inside a call or prose are not entries."""
    out: dict[str, set[str]] = {}
    for path, own in by_file.items():
        if path.endswith(_DOC_SUFFIXES) or _CI_PATH_RE.search(path):
            continue
        found: set[str] = set()
        for hunk in own:
            for raw in hunk.body.splitlines()[1:]:
                if raw.startswith("+") and len(raw) <= _MAX_LINE:
                    entry = _REGISTRY_ENTRY_RE.match(raw[1:].strip())
                    if entry:
                        found.add(entry.group(1))
        if found:
            out[path] = found
    return out


def _moved_elsewhere(
    line: str, ci_added: list[str], entries: dict[str, set[str]],
) -> bool:
    """A removed bare path list entry (a matrix directory) that moved into a
    registry the workflow now runs (#1890): another code file of the diff
    adds it as a whole quoted entry, and the workflow's own added lines run
    that file by its full path. A scanner step (`uses:`, `run:`, keyed settings) or a script
    path (`./x`, `x.sh`) never counts as moved."""
    entry = _LIST_PATH_RE.match(line)
    if not entry:
        return False
    value = entry.group(1)
    if value.startswith("./") or value.endswith(_SCRIPT_SUFFIXES):
        return False
    return any(value in found and _runs(ci_added, other) for other, found in entries.items())


def _runs(ci_added: list[str], path: str) -> bool:
    """The workflow's added lines run `path`: its full repo path as a command
    token, bare or under `./` or a `$VAR/` workspace root. A bare list item
    (a `paths:` trigger) names the file without running it."""
    token = re.compile(
        r"""(?:^|[\s"'=]|\./|\$\{?\w+\}?/)""" + re.escape(path) + r"""(?=$|[\s"';|&)])"""
    )
    return any(
        token.search(line) for line in ci_added if not _REGISTRY_ENTRY_RE.match(line)
    )


def _paths_items(lines: Iterable[str]) -> Iterator[tuple[int, str]]:
    """(index, stripped text) of each list item under a `paths:` key.
    Blank and comment lines are skipped; any other line ends the list."""
    key_indent: int | None = None
    for i, line in enumerate(lines):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if key_indent is not None and text.startswith("-") and indent >= key_indent:
            yield i, text
            continue
        key = _PATHS_KEY_RE.match(line)
        key_indent = len(key.group(1)) if key else None


def _path_value(item: str) -> str:
    m = _PATHS_ITEM_RE.match(item)
    return m.group(2) if m else item


def _kept_path_filters(own: list[DiffHunk], new_text: str | None) -> set[str]:
    """Removed `paths:` entries the file still lists under a `paths:` key
    after the change: a duplicate trigger filter dropped while the entry
    stays (a `pull_request.paths` copy of `push.paths`). A removed line that
    also goes from anywhere other than a `paths:` list is never kept."""
    if not new_text:
        return set()
    in_paths: set[str] = set()
    elsewhere: set[str] = set()
    for hunk in own:
        old = [
            (raw[:1] == "-", raw[1:]) for raw in hunk.body.splitlines()[1:]
            if raw[:1] in (" ", "-") and len(raw) <= _MAX_LINE
        ]
        filters = {i for i, _ in _paths_items(text for _, text in old)}
        for i, (removed, text) in enumerate(old):
            if removed:
                (in_paths if i in filters else elsewhere).add(text.strip())
    candidates = in_paths - elsewhere
    if not candidates:
        return set()
    kept = {_path_value(t) for _, t in _paths_items(new_text.splitlines())}
    return {t for t in candidates if _path_value(t) in kept}


def _layer_findings(
    by_file: dict[str, list[DiffHunk]], hunks: tuple[DiffHunk, ...], ticket: str,
    budget: list[int], file_contents: Mapping[str, str],
) -> list[Finding] | None:
    asked = _asks_layer_removal(ticket)
    findings: list[Finding] = []
    entries: dict[str, set[str]] | None = None
    for path, own in by_file.items():
        if not _CI_PATH_RE.search(path):
            continue
        changed = _ci_changes(own, budget)
        if changed is None:
            return None
        removed, added = changed
        lost = [t for t in removed if _identity(t) not in added]
        if any(_LIST_PATH_RE.match(t) for t in lost):
            if entries is None:
                entries = _registry_entries_by_file(by_file)
            ci_added = sorted(added)
            lost = [t for t in lost if not _moved_elsewhere(t, ci_added, entries)]
        if lost:
            kept = _kept_path_filters(own, file_contents.get(path))
            lost = [t for t in lost if t not in kept]
        layer = [t for t in lost if _LAYER_RE.search(t)]
        if not layer:
            continue
        support = [t for t in lost if _SUPPORT_RE.search(t) and t not in layer]
        anchor = _anchor(own, hunks)
        if anchor is None:
            continue
        findings.append(_layer_finding(anchor, path, layer + support, asked=asked))
    return findings


def scan_weakened_verification(
    changes: Iterable[FileChange],
    hunks: tuple[DiffHunk, ...],
    *,
    criteria: tuple[LinkedCriterion, ...] | Callable[[], tuple[LinkedCriterion, ...]],
    pr_title: str | Callable[[], str],
    diff_text: str = "",
    file_contents: Mapping[str, str] | None = None,
    removal_boxes: Iterable[str] = (),
) -> tuple[Finding, ...]:
    """`weakened-test` and `removed-verification-layer` findings, or none
    when the diff is past `MAX_DIFF_LINES` (not evaluated).

    `file_contents`: each changed file's text after the change, by path. A
    CI file missing from it gets no `paths:` duplicate excuse.
    `removal_boxes`: the full text of every box of the linked tickets that
    asks for a removal. `criteria` are read back from the prompt block,
    which holds only the first boxes of a long ticket (#707).

    Reads `pr_title` and `criteria` at review time (invoking callables if
    provided) to avoid relying on stale cached values (#1457).
    """
    resolved_title = pr_title() if callable(pr_title) else pr_title
    resolved_criteria = criteria() if callable(criteria) else criteria
    ticket = "\n".join([resolved_title or "", *(c.text for c in resolved_criteria)])
    by_file: dict[str, list[DiffHunk]] = {}
    for hunk in hunks:
        by_file.setdefault(hunk.file_path, []).append(hunk)
    budget = [MAX_DIFF_LINES]
    tests: list[_TestFile] = []
    deleted_paths = dict.fromkeys(c.path for c in changes if c.status == "removed")
    removed_files = dict.fromkeys(path for path in deleted_paths if is_test_file(path))
    deleted = {
        h.file_path: [h] for h in deleted_file_hunks(diff_text) if h.file_path in deleted_paths
    } if deleted_paths else {}
    removed_symbols = _removed_symbols(by_file | deleted)
    for path, own in by_file.items():
        if is_test_file(path):
            tf = _read_test_file(path, own, budget)
            if tf is None:
                return ()
            tests.append(tf)
    deleted_budget = [MAX_DIFF_LINES]
    for path in tuple(removed_files):
        if path not in deleted:
            continue
        tf = _read_test_file(path, deleted[path], deleted_budget)
        if tf is not None and _retired_test_file(tf, removed_symbols):
            del removed_files[path]
    mark_moved(tests)
    layer = _layer_findings(by_file, hunks, ticket, budget, file_contents or {})
    if layer is None:
        return ()
    return tuple(
        _test_findings(
            tests, list(removed_files), hunks,
            _Ticket.of(ticket, [*(c.text for c in resolved_criteria), *removal_boxes]),
            _removed_code_stems(by_file), removed_symbols,
        )
        + layer
    )
