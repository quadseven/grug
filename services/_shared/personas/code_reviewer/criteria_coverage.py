"""Deterministic criteria coverage for Elder (#1179).

A lane PR whose ticket asked for runtime behavior shipped one helper
that nothing outside its own tests called, plus two unit tests. Elder
read the ticket's three criteria, reported clear, and the PR merged
having met none of them. Reading a criterion is not checking that the
diff can meet it; this module is that check, deterministic so the
outcome does not hang on the model noticing.

Two findings, both anchored on a diff line:
- `dead-code` (medium): a function or method this diff adds to a
  non-test Python file that no non-test code reaches. A helper called
  only by another uncalled new helper is dead too, but an uncalled call
  tree gets ONE marking, on its root, naming the helpers it strands: one
  marking per helper buried a single wiring gap under dozens of threads.
  Exempt, because something other than a by-name call runs them:
  decorated defs (the decorator registers them), dunder methods, methods
  of a class with a base other than `object` (an override the base class
  dispatches to), `upgrade`/`downgrade` hooks in an Alembic revision
  file, and names the PR body declares an entry point (a CLI command, a
  route, an exported API).
- `intent-mismatch` (high): when no non-test hunk can change runtime
  behavior (every production change is docs, imports, or an uncalled new
  function), every linked criterion that describes runtime behavior is
  unmet. One finding names them all, because findings dedup on
  (file, line, rule). Criteria starting "Live:" are checked after deploy
  and are exempt, as are criteria about tests or docs, which test and
  doc hunks can meet, and criteria that leave something alone ("is not
  edited", "stays unchanged"), which no hunk can fail or meet (#1726). A
  guard that says WHEN the thing stays as it was ("never modified when
  the call fails") is runtime behavior and stays checked.

A new script or module that no other non-test file in the diff imports,
runs or names (#1364) cannot change runtime behavior either: nothing
loads it. A lane PR shipped a 139-line standalone script and a rewritten
README against three live host criteria, and the script's own `__main__`
block counted as a runtime change, so the check stayed silent. Such a
file counts as inert here, unless it sits where a framework finds files
by location (migrations, workflows, plugins) or the PR body declares it
an entry point.

`Live:` criteria are exempt only while the diff changes something that
runs: a deploy can then make them true. When nothing in the diff runs,
no deploy can, and they are unmet like the rest.

A rename of a production module meets a criterion that asks for the same
behavior under the new name (#1379): one that names the module's old and
new names and says the behavior is kept ("text_util.slug behaves as
util.slug did"). A pure rename has no hunk that runs, so without this the
check read such a refactor as docs and imports. A criterion asking for
anything else stays unmet.

A criterion that asks for a citation ("the rule cites #4242 and the
follow-up PR") is met by a doc hunk that adds every reference it names
(#2156). The citation is the deliverable, and a docs-only diff that added
it was read as missing runtime behavior. Fail-safe: the criterion needs a
citation verb, at least one `#N` reference, every reference on an added
doc line, and no runtime trigger in any clause.

Pure: hunks, head file contents, criteria and PR text in; findings out.
Fail-open: a production file whose head text is missing or does not
parse counts as able to change runtime behavior, so it can never cause
an unmet-criterion finding.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from personas.code_reviewer.diff_parser import DiffHunk, added_lines, diff_lines
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.test_paths import is_test_file
from source_parse import is_giant

# How every unmet-criteria `intent-mismatch` this check writes begins.
# Carry-forward reads it to tell this check's finding from a model's
# (#2156): this one is measured again on every review.
UNMET_PREFIX = "No hunk in this diff can satisfy"
_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
# Repository housekeeping files: they change what git or an editor sees,
# never what runs (#1364).
_INERT_NAMES = frozenset({".gitignore", ".gitattributes", ".dockerignore", ".editorconfig"})
_LIVE_RE = re.compile(r"^\s*live\s*:", re.IGNORECASE)
# A criterion that asks for behavior kept as it was (#1379).
_KEPT_RE = re.compile(
    r"\bas\b[^;\n]{0,80}?\bdid\b|\bas before\b|\bunchanged\b|\bthe same\b"
    r"|\bidentical(?:ly)?\b|\bno behaviou?r change\b|\bstill\b",
    re.IGNORECASE,
)
_TEST_CRITERION_RE = re.compile(
    r"\btest(?:s|ed|ing)?\b|\btest_\w+|\bassert(?:s|ion|ions)?\b|\bcoverage\b"
    r"|\bpytest\b|\bflak(?:y|e|es|iness)\b|\bCI\b|\b(?:full|test) suite\b",
    re.IGNORECASE,
)
_DOC_CRITERION_RE = re.compile(
    r"\b(?:readme|docs?|document(?:s|ed|ation|ing)?|changelog|adr"
    r"|runbooks?|guide|guidance|playbooks?|docstrings?"
    r"|written\s+decision|decision\s+records?|records?\s+the\s+decision)\b",
    re.IGNORECASE,
)
# A criterion that names a prose file by path ("`skills/x/SKILL.md` carries
# a section ..."): that file IS the deliverable, so a doc hunk meets it. The
# vocabulary above cannot see this, because a path like SKILL.md or AGENTS.md
# carries none of those words, and the criterion was then read as demanding
# runtime behavior a docs-only diff can never show (#1711). A named data file
# (.txt) is exempt for the same reason: changing it is the deliverable.
_PATH_TOKEN_RE = re.compile(r"[\w./-]+\.[A-Za-z]{2,5}\b")
# A criterion whose deliverable is stated text, named without a path or a
# doc word ("both files state the rest of the shape ...", "the briefs say
# ...") (#2125). Anchored to that subject and verb, never a bare "brief" or
# "files" anywhere: `_is_doc_only` still checks every other clause, so
# "the briefs state the limit and the handler rejects requests over it"
# keeps its runtime clause.
_STATED_TEXT_RE = re.compile(
    r"^\s*(?:both|the|each|all|these|two)?\s*(?:files?|briefs?)\s+"
    r"(?:states?|says?|names?|lists?|carr(?:y|ies))\b",
    re.IGNORECASE,
)
# A test-only criterion in the one shape the test vocabulary cannot see:
# a fixture pins existing behavior and the criterion itself forbids a
# runtime hunk ("the fixture still pins the scripted-event skip and its
# stored reason, with no runtime code change") (#2125). The whole text must
# be that shape, and what the fixture pins may hold no clause punctuation
# or runtime trigger, so a bare "fixture" or a trailing no-change scope
# never exempts a compound runtime requirement.
_TEST_ONLY_FIXTURE_RE = re.compile(
    r"^\s*(?:the|a|an|this|that)?\s*fixtures?\s+(?:still\s+)?"
    r"(?:pins?|covers?)\s+(?P<body>.+?)\s*,\s*with\s+no\s+runtime\s+"
    r"(?:code\s+)?change\s*\.?\s*$",
    re.IGNORECASE | re.DOTALL,
)
# A criterion that says something is left alone ("the prompt module is not
# edited", "README.md is left untouched"): a diff meets it by the ABSENCE of a
# hunk, so no hunk can satisfy it and a docs-only diff meets it trivially. Read
# as runtime behavior it blocked a docs-only change that promised not to touch
# a module (#1726).
#
# The exemption is fail-safe: a word list of runtime triggers could never be
# complete (each review round found another verb), so a criterion is exempt
# only when its whole text is ONE clause: a plain subject, then a preservation
# predicate, then at most a change scope ("in this PR", "by this diff"). A
# comma or semicolon, a conjunction, a relative pronoun or a runtime verb in
# the subject, or anything after the predicate makes it checked. A missed
# preservation criterion costs one false finding; a missed runtime criterion
# ships unmet behavior.
_PRESERVE_ONLY_RE = re.compile(
    r"^\s*(?P<subject>.*?)\s*\b(?:"
    r"(?:is|are|was|were|must|should|will|shall|can|may|does|do)\s*(?:n't|\s+not|\s+never)"
    r"(?:\s+be)?\s+(?:"
    r"edited|edit|changed|change|modified|modify|touched|touch|altered|alter"
    r")"
    r"|never\s+(?:be\s+)?(?:"
    r"edited|edits|changed|changes|modified|modifies|touched|touches|altered|alters"
    r")"
    r"|(?:is|are|stays|stay|remains|remain|is\s+left|are\s+left|is\s+kept|are\s+kept"
    r"|must\s+stay|must\s+remain|must\s+be\s+left|should\s+stay|should\s+remain)"
    r"\s+(?:unchanged|untouched|unmodified|unedited|the\s+same|as\s+it\s+is)"
    r")"
    r"(?:\s+(?:in|by|for)\s+this\s+(?:pr|pull\s+request|diff|change|patch))?"
    r"\s*\.?\s*$",
    re.IGNORECASE | re.DOTALL,
)
# What the subject may not hold: a clause boundary, a conjunction, a relative
# pronoun, or a verb that names runtime behavior.
# Clause boundaries, conjunctions, and subordinators shared by
# `_is_preservation_only` and `_is_doc_only` (#1727, #1735).
_CLAUSE_SPLIT_RE = re.compile(
    r"[,;:()]|\b(?:and|or|but|nor|so|then|when|whenever|if|unless|after|before"
    r"|once|while|during|upon|until|since|because|whereas|that|which|who|whom"
    r"|whose|where)\b",
    re.IGNORECASE,
)
_RUNTIME_TRIGGER_RE = re.compile(
    r"\b(?:returns?|returning|responds?|responding|rejects?|rejecting"
    r"|sends?|sending|writes?|writing|fails?|failing|accepts?|accepting"
    r"|leaves?|leaving|raises?|raising|throws?|throwing|emits?|emitting"
    r"|executes?|executing)\b",
    re.IGNORECASE,
)
# The subject must also be a short plain noun phrase, judged by shape rather
# than a verb list: a participle ("the module serving requests") or an
# infinitive ("the module to serve requests") states runtime behavior, and a
# long subject is no plain noun phrase. Nouns that end in -ing are allowed
# only from this short list (#1727).
_PRESERVE_SUBJECT_MAX_WORDS = 6
_PRESERVE_ING_NOUNS = frozenset({
    "thing", "something", "nothing", "anything", "everything", "string",
    "scoring", "logging", "routing", "pricing", "billing", "mapping",
    "setting", "building", "spring",
})
_PRESERVE_SUBJECT_WORD_RE = re.compile(r"[\w./-]+")
# A criterion about the pull request itself (it lands, its checks pass, its
# threads are answered, an older one is closed): the review process meets
# it, not a hunk.
_PROCESS_CRITERION_RE = re.compile(
    r"\bpull requests?\b|\breview threads?\b|\bchecks? pass", re.IGNORECASE,
)
# A criterion about the state of a running system: a host, a network, a
# deploy. Only a change to what manages that state (config, IaC, the code
# the deploy runs) or an operator action can make it true (#1364).
_LIVE_STATE_RE = re.compile(
    r"^\s*live\s*:"
    r"|\bon (?:the |each |both |every |all )?(?:hosts?|servers?|nodes?|devices?|handsets?"
    r"|phones?|routers?|cluster|machines?)\b"
    # "on build-host-2", "on <host>": a named machine.
    r"|\bon `?<?[a-z0-9]+-[a-z0-9-]+>?`?(?=[\s,.;:)]|$)|\bon <host>"
    r"|\bports?\b|\bvlans?\b|\bacls?\b|\bfirewall\b|\breachab(?:le|ility)\b"
    r"|\bunreachable\b|\bin production\b|\buptime\b|\bkubectl\b|\bcurl\b|\bssh\b"
    # A measurement needs a run; a diff that only adds the tool has not run it.
    r"|\bmeasured\b|\bmeasurements?\b|\brun-rate\b",
    re.IGNORECASE,
)
# A CI run that exists only once the PR has merged (#1509): "after the
# merge", "post-merge", "once merged", or the next run on the default branch.
_POST_MERGE_RE = re.compile(
    r"\bafter (?:the |this |it )?merg(?:e|es|ed|ing)\b|\bpost-?merge\b"
    r"|\bonce (?:this |it )?(?:is )?merged\b"
    r"|\b(?:next|first)\b[^.;\n]{0,60}?(?:\bdefault[- ]branch\b|\bon (?:main|master)\b)",
    re.IGNORECASE,
)
_CI_RUN_RE = re.compile(
    r"\b(?:runs?|jobs?|workflows?|builds?|pipelines?|CI)\b", re.IGNORECASE,
)
_CI_RESULT_RE = re.compile(
    r"\b(?:succe(?:ss|eds?|ssful(?:ly)?)|pass(?:es|ed)?|green|conclu(?:des?|sion))\b",
    re.IGNORECASE,
)
# A criterion that asks for references in prose (#2156): a citation verb,
# and the `#N` references it names, bare or `repo#N` / `owner/repo#N`.
_CITE_VERB_RE = re.compile(
    r"\b(?:cit(?:e|es|ed|ing)|links?\s+to|linked\s+to|references?|referenced"
    r"|referencing|mentions?|mentioned|mentioning)\b",
    re.IGNORECASE,
)
_ISSUE_REF_RE = re.compile(r"(?<![\w/#.-])(?:[\w.-]+/)?[\w.-]*#\d+\b")
_ENTRY_POINT_RE = re.compile(
    r"\bentry[ -]?points?\b|\bcli\b|\bcommands?\b|\broutes?\b|"
    r"\bendpoints?\b|\b(?:exported|public)\s+api\b",
    re.IGNORECASE,
)

_FuncDef = ast.FunctionDef | ast.AsyncFunctionDef

# New files of these kinds run only when something names them: an import,
# a `source`, a workflow step, a Makefile target. Compiled languages whose
# build globs a directory (Go, Rust, Swift, C) are left out on purpose.
_SCRIPT_SUFFIXES = (
    ".py", ".sh", ".bash", ".zsh", ".ps1", ".rb", ".pl",
    ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx",
)
# Directories a framework or runner scans by location, so a new file there
# runs without any other file naming it.
_DISCOVERED_DIRS = frozenset({
    ".github", "migrations", "versions", "alembic", "plugins", "hooks",
    "pages", "routes", "commands", "management", "fixtures",
})
# Basenames a runner looks for by name.
_DISCOVERED_NAMES = frozenset({
    "__init__.py", "__main__.py", "conftest.py", "setup.py", "noxfile.py",
    "manage.py", "main.py", "wsgi.py", "asgi.py", "index.js", "index.ts",
})
# Stems too common to prove a reference by name alone: matching them would
# be luck, so a file with such a stem counts as referenced (fail-open).
_GENERIC_STEMS = frozenset({
    "app", "base", "cli", "common", "config", "core", "helpers", "index",
    "lib", "main", "models", "run", "server", "types", "util", "utils",
})

# Alembic loads a revision module and calls these by convention.
_ALEMBIC_MARKERS = frozenset({"revision", "down_revision"})
_ALEMBIC_HOOK_RE = re.compile(r"^(?:upgrade|downgrade)(?:_\w+)?$")


@dataclass(frozen=True, slots=True)
class LinkedCriterion:
    """One acceptance criterion from an issue the PR closes."""

    issue: int
    number: int
    text: str


@dataclass(frozen=True, slots=True)
class _NewDef:
    file: str
    line: int
    name: str
    end: int


@dataclass(frozen=True, slots=True)
class _ParsedFile:
    tree: ast.Module
    added: frozenset[int]
    # Names on a `def` line the diff removes: a def re-added under one of
    # them had its signature edited and is not new (#2142).
    edited: frozenset[str] = frozenset()


_REMOVED_DEF_RE = re.compile(r"^-\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")


def _is_doc_path(path: str) -> bool:
    return path.lower().endswith(_DOC_SUFFIXES)


def is_production_path(path: str) -> bool:
    return (
        not is_test_file(path) and not _is_doc_path(path)
        and path.rsplit("/", 1)[-1] not in _INERT_NAMES
    )


def _parse(source: str | None) -> ast.Module | None:
    """None when nothing can be said from a tree: no text, no valid Python,
    or a giant file, which `dispatch` reports as not judged (#2232)."""
    if source is None or is_giant(source):
        return None
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def _defs(tree: ast.Module) -> Iterator[tuple[_FuncDef, ast.ClassDef | None]]:
    """Module-level functions and the methods of module-level classes,
    each with its enclosing class."""
    for node in tree.body:
        if isinstance(node, _FuncDef):
            yield node, None
        elif isinstance(node, ast.ClassDef):
            yield from ((n, node) for n in node.body if isinstance(n, _FuncDef))


def _has_base(cls: ast.ClassDef | None) -> bool:
    """A base other than `object`: the base class may call any method by
    dispatch, which a by-name search cannot see."""
    if cls is None:
        return False
    return any(not (isinstance(b, ast.Name) and b.id == "object") for b in cls.bases)


def _is_alembic_revision(tree: ast.Module) -> bool:
    """Module-level `revision` and `down_revision` assignments."""
    assigned: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        else:
            continue
        assigned.update(t.id for t in targets if isinstance(t, ast.Name))
    return _ALEMBIC_MARKERS <= assigned


def _new_defs(path: str, parsed: _ParsedFile) -> list[_NewDef]:
    """Defs whose `def` line this diff adds, minus those something other
    than a by-name call runs (see the module docstring)."""
    alembic = _is_alembic_revision(parsed.tree)
    return [
        _NewDef(path, node.lineno, node.name, node.end_lineno or node.lineno)
        for node, cls in _defs(parsed.tree)
        if node.lineno in parsed.added
        and node.name not in parsed.edited
        and not node.decorator_list
        and not (node.name.startswith("__") and node.name.endswith("__"))
        and not _has_base(cls)
        and not (alembic and cls is None and _ALEMBIC_HOOK_RE.match(node.name))
    ]


def _references(tree: ast.Module) -> Iterator[tuple[str, int]]:
    """(name, line) for every name, attribute, identifier string and import."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node.id, node.lineno
        elif isinstance(node, ast.Attribute):
            yield node.attr, node.lineno
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.isidentifier():
                yield node.value, node.lineno
        elif isinstance(node, ast.ImportFrom):
            yield from ((a.name, node.lineno) for a in node.names)


def _declared_entry_points(pr_body: str, names: set[str]) -> set[str]:
    """Names the PR body mentions alongside entry-point language."""
    if not _ENTRY_POINT_RE.search(pr_body):
        return set()
    return {n for n in names if re.search(rf"\b{re.escape(n)}\b", pr_body)}


def _entry_point_text(pr_body: str) -> str:
    """The PR body when it uses entry-point language, else nothing: a
    file it then names is declared an entry point."""
    return pr_body if _ENTRY_POINT_RE.search(pr_body or "") else ""


def _reached(
    candidate: _NewDef, dead: set[_NewDef],
    py_refs: dict[str, list[tuple[str, int]]], other_text: str,
) -> bool:
    """A reference to `candidate` from code outside every still-dead def."""
    if re.search(rf"\b{re.escape(candidate.name)}\b", other_text):
        return True
    for path, refs in py_refs.items():
        spans = [(d.line, d.end) for d in dead if d.file == path]
        for name, line in refs:
            if name == candidate.name and not any(a <= line <= b for a, b in spans):
                return True
    return False


def _dead_defs(
    parsed: dict[str, _ParsedFile], py_refs: dict[str, list[tuple[str, int]]],
    other_text: str, pr_body: str,
) -> set[_NewDef]:
    """New defs no non-test code reaches, to a fixpoint: a def reached only
    from inside another dead def stays dead."""
    candidates = {d for path, p in parsed.items() for d in _new_defs(path, p)}
    exempt = _declared_entry_points(pr_body, {d.name for d in candidates})
    dead = {d for d in candidates if d.name not in exempt}
    while True:
        live = {d for d in dead if _reached(d, dead, py_refs, other_text)}
        if not live:
            return dead
        dead -= live


def _callees(
    dead: list[_NewDef], py_refs: dict[str, list[tuple[str, int]]],
) -> dict[_NewDef, set[_NewDef]]:
    """For each dead def, the other dead defs it names inside its body."""
    by_name: dict[str, list[_NewDef]] = {}
    for d in dead:
        by_name.setdefault(d.name, []).append(d)
    edges: dict[_NewDef, set[_NewDef]] = {d: set() for d in dead}
    for caller in dead:
        for name, line in py_refs.get(caller.file, ()):
            if caller.line <= line <= caller.end:
                edges[caller].update(c for c in by_name.get(name, ()) if c != caller)
    return edges


def _call_trees(
    dead: list[_NewDef], py_refs: dict[str, list[tuple[str, int]]],
) -> list[tuple[_NewDef, list[_NewDef]]]:
    """Each uncalled root with the dead helpers it reaches, in `dead`'s
    order. A root is a dead def no other dead def names; a cycle with no
    such root takes its first def as the root, so every dead def is
    reported once at least."""
    edges = _callees(dead, py_refs)
    called: set[_NewDef] = set().union(*edges.values())
    roots = [d for d in dead if d not in called]
    covered: set[_NewDef] = set()
    trees: list[tuple[_NewDef, list[_NewDef]]] = []
    # Roots first; then any def left over (a cycle) roots its own tree.
    for root in roots + [d for d in dead if d in called]:
        if root in covered:
            continue
        seen, stack = {root}, [root]
        while stack:
            for callee in edges[stack.pop()] - seen:
                seen.add(callee)
                stack.append(callee)
        covered |= seen
        trees.append((root, [d for d in dead if d in seen and d != root]))
    order = {d: i for i, d in enumerate(dead)}
    return sorted(trees, key=lambda t: order[t[0]])


def _is_discovered(path: str) -> bool:
    parts = path.split("/")
    return parts[-1] in _DISCOVERED_NAMES or any(
        p in _DISCOVERED_DIRS for p in parts[:-1]
    )


def _name_tokens(path: str) -> set[str]:
    """Spellings another file would use to load `path`: the path, the
    basename, the stem and, for Python, the dotted module path."""
    name = path.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0]
    tokens = {path, name}
    if len(stem) >= 4:
        tokens.add(stem)
    if path.endswith(".py"):
        tokens.add(path[: -len(".py")].replace("/", "."))
    return tokens


# Bounds on the reference scan, so a huge or adversarial diff cannot make
# a review hang: past either, the scan is NOT EVALUATED and no file is
# called inert, which leaves the #1179 behavior (the check can then only
# stay silent about inert files, never call a diff clean because of them).
MAX_REFERENCE_CANDIDATES = 200
MAX_REFERENCE_SCAN_CHARS = 4_000_000
# Path-like words in added text: one linear pass splits a file into these.
_PATH_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")


def _word_keys(word: str) -> set[str]:
    """The spellings of a file one path-like word can name: the word, its
    last path segment, that segment without its extension, and the last
    part of a dotted Python import (`pkg.mod.name` names `name.py`)."""
    word = word.rstrip(".-/")
    tail = word.rsplit("/", 1)[-1]
    return {word, word.lstrip("./"), tail, tail.rsplit(".", 1)[0], tail.rsplit(".", 1)[-1]}


def _mentions(text: str, index: dict[str, set[str]]) -> set[str]:
    """Candidate files the text names, by one pass over its words."""
    found: set[str] = set()
    for match in _PATH_WORD_RE.finditer(text):
        for key in _word_keys(match.group(0)):
            found |= index.get(key, set())
    return found


def _reference_candidates(new_files: frozenset[str]) -> set[str]:
    """New production scripts and modules outside discovered locations,
    with a stem specific enough to prove a mention."""
    return {
        path for path in new_files
        if is_production_path(path)
        and path.endswith(_SCRIPT_SUFFIXES)
        and not _is_discovered(path)
        and path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower() not in _GENERIC_STEMS
    }


def _added_text_by_file(
    hunks: tuple[DiffHunk, ...], counts: Callable[[str, str], bool] | None = None,
) -> dict[str, str] | None:
    """Each file's added text (only the lines `counts` accepts, when given),
    or None past `MAX_REFERENCE_SCAN_CHARS`."""
    lines_by_file: dict[str, list[str]] = {}
    size = 0
    for hunk in hunks:
        for _, text in added_lines(hunk):
            size += len(text) + 1
            if counts is None or counts(hunk.file_path, text):
                lines_by_file.setdefault(hunk.file_path, []).append(text)
        if size > MAX_REFERENCE_SCAN_CHARS:
            return None
    return {path: "\n".join(lines) for path, lines in lines_by_file.items()}


def _reached_candidates(candidates: set[str], edges: dict[str, set[str]]) -> set[str]:
    """Candidates some non-candidate file reaches through the name graph."""
    stack = [p for p in edges if p not in candidates]
    seen = set(stack)
    while stack:
        for target in edges.get(stack.pop(), ()):
            if target not in seen:
                seen.add(target)
                stack.append(target)
    return candidates & seen


def unreferenced_new_files(
    new_files: frozenset[str], hunks: tuple[DiffHunk, ...], pr_body: str,
    *, counts: Callable[[str, str], bool] | None = None,
) -> frozenset[str] | None:
    """New production scripts and modules no other file in the diff names,
    or None when the diff is past the scan bounds (not evaluated).

    A file named only by other unreferenced files is unreferenced too: the
    names form a graph, and a candidate is referenced when some file that
    is not a candidate reaches it. A test or doc that names it counts as a
    reference: a tested or documented tool is meant to be run, and whether
    running it can meet a criterion is the live-state check's question.

    `counts(path, line)`: when given, only the added lines it accepts can
    name a file, so a stricter caller can leave out test files or lines
    that only package a file (`dead_on_arrival`).

    Cost: one index of candidate spellings, one linear word scan of each
    file's added text, one graph traversal."""
    candidates = _reference_candidates(new_files)
    if not candidates:
        return frozenset()
    if len(candidates) > MAX_REFERENCE_CANDIDATES:
        return None
    added = _added_text_by_file(hunks, counts)
    if added is None:
        return None
    index: dict[str, set[str]] = {}
    for path in candidates:
        for token in _name_tokens(path):
            index.setdefault(token, set()).add(path)
    candidates -= _mentions(_entry_point_text(pr_body), index)
    # Edges: file -> candidates its added text names (never itself).
    edges = {path: _mentions(text, index) - {path} for path, text in added.items()}
    return frozenset(candidates - _reached_candidates(candidates, edges))


def _statement_lines(stmt: ast.stmt) -> range:
    first = min([stmt.lineno, *(d.lineno for d in getattr(stmt, "decorator_list", ()))])
    return range(first, (stmt.end_lineno or stmt.lineno) + 1)


def _is_inert(stmt: ast.stmt) -> bool:
    """Imports and bare string expressions (docstrings) run nothing."""
    if isinstance(stmt, ast.Import | ast.ImportFrom):
        return True
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)


def _runtime_lines(tree: ast.Module, dead_lines: set[int]) -> set[int]:
    """Lines of statements that can change behavior when the module runs."""
    statements: list[ast.stmt] = []
    for stmt in tree.body:
        statements.extend(stmt.body if isinstance(stmt, ast.ClassDef) else [stmt])
    lines: set[int] = set()
    for stmt in statements:
        if _is_inert(stmt) or stmt.lineno in dead_lines:
            continue
        lines.update(_statement_lines(stmt))
    return lines


def _hunk_changes_runtime(
    hunk: DiffHunk, parsed: dict[str, _ParsedFile], runtime: dict[str, set[int]],
    inert_files: frozenset[str] = frozenset(),
) -> bool:
    """Whether this production hunk can change runtime behavior."""
    if hunk.file_path in inert_files:
        return False
    if any(raw.startswith("-") for raw in hunk.body.splitlines()[1:]):
        return True
    added = [(n, t) for n, t in added_lines(hunk) if t.strip()]
    if hunk.file_path not in parsed:
        # Not Python, or no parseable head text: fail open.
        return bool(added)
    return any(n in runtime[hunk.file_path] for n, _ in added)


def _names_doc_path(text: str) -> bool:
    """Whether the criterion names a file this module already reads as a
    doc, reusing `_is_doc_path` so a doc path has one definition (#1711)."""
    return any(_is_doc_path(m.group(0)) for m in _PATH_TOKEN_RE.finditer(text))


# AI-REVIEW 2026-11-12 [gpt-6.1-sol/native correctness (codex), PR #1727] HIGH R1,
# HIGH R3, HIGH R4: an adjective ("an unchanged request"), a scope phrase, a
# relative subject or an earlier subordinate clause hid a top-level runtime
# requirement. The exemption is now fail-safe (one plain clause, nothing else).
# MEDIUM R2 and R5 (relative-subject preservation flagged) are declined by
# operator decision: a false positive is cheap, a false negative is not.
# AI-REVIEW 2026-11-12 [grug-elder, PR #1727, review 5874151160] MEDIUM: a
# participle subject ("the module serving requests") passed the verb bar.
# Fixed structurally in _is_plain_noun_phrase, not by adding one more verb.
def _split_clauses(text: str) -> list[str]:
    """Split a criterion into trimmed clauses on punctuation and conjunctions."""
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(text)]


def _is_doc_only(text: str) -> bool:
    """True when the criterion is about documentation and no non-doc clause
    contains a runtime trigger (#1735)."""
    if not (_DOC_CRITERION_RE.search(text) or _STATED_TEXT_RE.match(text)):
        return False
    return not any(
        _RUNTIME_TRIGGER_RE.search(clause)
        and not _DOC_CRITERION_RE.search(clause)
        and not _STATED_TEXT_RE.match(clause)
        for clause in _split_clauses(text)
    )


def _is_test_only_fixture(text: str) -> bool:
    """True only for a fixture-pins-it criterion that forbids runtime
    change, with no other clause in it (#2125)."""
    found = _TEST_ONLY_FIXTURE_RE.match(text)
    if found is None:
        return False
    body = found.group("body")
    return not (
        _RUNTIME_TRIGGER_RE.search(body)
        or any(mark in body for mark in ",;:()")
    )


def _is_preservation_only(text: str) -> bool:
    """True when the criterion only says something is left alone (#1726).

    Fail-safe: the whole criterion must be one clause, a plain subject and a
    preservation predicate ("is not edited", "must not change", "stays
    unchanged", "is left untouched"), with at most a change scope ("in this
    PR", "by this diff") after it. A subject holding a comma, a conjunction, a
    relative pronoun ("the module that formats prompts is not edited") or a
    runtime verb is checked as runtime behavior, as is anything else after
    the predicate.
    """
    found = _PRESERVE_ONLY_RE.match(text)
    if found is None:
        return False
    subject = found.group("subject")
    if len(_split_clauses(subject)) > 1 or _RUNTIME_TRIGGER_RE.search(subject):
        return False
    return _is_plain_noun_phrase(subject)


def _is_plain_noun_phrase(subject: str) -> bool:
    """True when the subject is a short noun phrase with no verb form in it.

    At most _PRESERVE_SUBJECT_MAX_WORDS words, no infinitive "to", and no
    word ending in -ing outside _PRESERVE_ING_NOUNS ("the module serving
    requests" is runtime behavior, "the scoring table" is a noun phrase).
    """
    words = [w.lower() for w in _PRESERVE_SUBJECT_WORD_RE.findall(subject)]
    if len(words) > _PRESERVE_SUBJECT_MAX_WORDS or "to" in words:
        return False
    return not any(
        w.endswith("ing") and len(w) > 4 and w not in _PRESERVE_ING_NOUNS
        for w in words
    )


def _is_runtime_criterion(text: str) -> bool:
    return not (
        _LIVE_RE.match(text)
        or _TEST_CRITERION_RE.search(text)
        or _is_doc_only(text)
        or _is_test_only_fixture(text)
        or _names_doc_path(text)
        or _is_preservation_only(text)
        or _PROCESS_CRITERION_RE.search(text)
    )


def _cited_by_doc_hunk(text: str, hunks: tuple[DiffHunk, ...]) -> bool:
    """A citation criterion whose every `#N` reference an added doc line
    carries (#2156). A clause with a runtime trigger keeps it checked."""
    refs = {m.group(0).lower() for m in _ISSUE_REF_RE.finditer(text)}
    if not refs or not _CITE_VERB_RE.search(text) or any(
        _RUNTIME_TRIGGER_RE.search(clause) for clause in _split_clauses(text)
    ):
        return False
    added = "\n".join(
        line for h in hunks if _is_doc_path(h.file_path)
        for _, line in added_lines(h)
    ).lower()
    return all(
        re.search(rf"(?<![\w/#.-]){re.escape(ref)}(?!\d)", added) for ref in refs
    )


def _module_name(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def _names_word(text: str, word: str) -> bool:
    return bool(re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text, re.IGNORECASE))


def _met_by_rename(text: str, renamed: tuple[tuple[str, str], ...]) -> bool:
    """A criterion a production rename in this diff meets: it names the
    module's old and new names and asks that the behavior be kept."""
    if not _KEPT_RE.search(text):
        return False
    for old, new in renamed:
        if not (is_production_path(old) or is_production_path(new)):
            continue
        before, after = _module_name(old), _module_name(new)
        if before and after and before.lower() != after.lower() and (
            _names_word(text, before) and _names_word(text, after)
        ):
            return True
    return False


def _is_live_criterion(text: str) -> bool:
    """A `Live:` criterion: met by a deploy, so only when something runs."""
    return bool(_LIVE_RE.match(text)) and not _TEST_CRITERION_RE.search(text)


def is_future_post_merge_observation(text: str) -> bool:
    """A criterion that observes a CI run which happens only after the
    merge ("the next default-branch `unittest-linux` run after the merge
    concludes success"). No pre-merge diff can meet it, and no pre-merge
    body can prove it: it stays open for the closure verifier (#1509).
    Never a check of host, network or deploy state."""
    rest = _LIVE_RE.sub("", text, count=1)
    return bool(
        _POST_MERGE_RE.search(rest)
        and _CI_RUN_RE.search(rest)
        and _CI_RESULT_RE.search(rest)
        and not _LIVE_STATE_RE.search(rest)
    )


def _is_live_state_criterion(text: str) -> bool:
    """A criterion only a change to running state can meet (see
    `_LIVE_STATE_RE`), and not one a test or doc hunk can meet."""
    return bool(_LIVE_STATE_RE.search(text)) and not (
        _TEST_CRITERION_RE.search(text) or _DOC_CRITERION_RE.search(text)
    )


_AFTER_DEPLOY_RE = re.compile(
    r"\b(?:after|post)[- ]deploy(?:ment)?\b|\bon (?:the )?deployed\b",
    re.IGNORECASE,
)


def is_deferred_observation(text: str) -> bool:
    """Recognise live or future checks quoted with Proof on a partial PR (#2145)."""
    if is_future_post_merge_observation(text):
        return True
    if _TEST_CRITERION_RE.search(text) or _DOC_CRITERION_RE.search(text):
        return False
    return bool(_LIVE_RE.match(text) or _AFTER_DEPLOY_RE.search(text) or _is_live_state_criterion(text))


def _manages_state(production: list[DiffHunk], new_files: frozenset[str]) -> bool:
    """Any production change other than a brand-new script: an edit to an
    existing file, or new config, IaC or code the deploy picks up."""
    return any(
        not (h.file_path in new_files and h.file_path.endswith(_SCRIPT_SUFFIXES))
        for h in production
    )


def _live_state_finding(
    unmet: list[LinkedCriterion], anchor: tuple[str, int],
    scripts: tuple[str, ...], pr_title: str,
) -> Finding:
    named = "; ".join(f'#{c.issue} criterion {c.number} "{c.text}"' for c in unmet)
    if scripts:
        files = ", ".join(f"`{p}`" for p in scripts)
        only = (
            f"its only non-doc change is {files}, a new script someone would "
            "still have to run by hand"
        )
    else:
        only = "it changes only docs and tests"
    claim = f'The PR says "{pr_title}", but this' if pr_title else "This"
    return Finding(
        file=anchor[0],
        line=anchor[1],
        severity="high",
        rule_name="intent-mismatch",
        message=(
            f"{UNMET_PREFIX} {named}. Each is a check of "
            f"live host, network or deploy state. {claim} diff changes no "
            f"config or code that manages that state: {only}. Make the change "
            "where that state is managed, or move these criteria to an "
            "operator ticket."
        ),
        suggestion=None,
        effort="heavy-lift",
    )


def _dead_code_finding(root: _NewDef, stranded: list[_NewDef]) -> Finding:
    if stranded:
        names = ", ".join(f"`{d.name}`" for d in stranded)
        helpers = (
            f"does the new helper it calls ({names})" if len(stranded) == 1
            else f"do the {len(stranded)} new helpers it calls ({names})"
        )
        claim = (
            f"New function `{root.name}` has no caller outside test files, "
            f"and neither {helpers}, so nothing this PR ships runs them."
        )
    else:
        claim = (
            f"New function `{root.name}` has no caller outside test files, "
            "so nothing this PR ships runs it."
        )
    return Finding(
        file=root.file,
        line=root.line,
        severity="medium",
        rule_name="dead-code",
        message=(
            f"{claim} Call it from the code path that needs it, or say in "
            "the PR body that it is an entry point (a CLI command, a route "
            "or an exported API)."
        ),
        suggestion=None,
        effort="quick-win",
    )


def _mismatch_finding(
    unmet: list[LinkedCriterion], anchor: tuple[str, int],
    dead: list[_NewDef], pr_title: str,
    unreferenced: tuple[str, ...] = (),
) -> Finding:
    named = "; ".join(f'#{c.issue} criterion {c.number} "{c.text}"' for c in unmet)
    causes = []
    if dead:
        names = ", ".join(f"`{d.name}`" for d in dead)
        causes.append(f"only adds {names}, which nothing outside tests calls")
    if unreferenced:
        files = ", ".join(f"`{p}`" for p in unreferenced)
        causes.append(
            f"adds {files}, which no other file in this diff imports, runs or names",
        )
    cause = " and ".join(causes) if causes else "is docs, imports or comments"
    claim = f'The PR says "{pr_title}", but every' if pr_title else "Every"
    return Finding(
        file=anchor[0],
        line=anchor[1],
        severity="high",
        rule_name="intent-mismatch",
        message=(
            f"{UNMET_PREFIX} {named}. {claim} non-test "
            f"change {cause}, so the runtime behavior these criteria "
            "describe cannot happen. Wire the change into the code path "
            "that runs, or narrow the linked criteria."
        ),
        suggestion=None,
        effort="heavy-lift",
    )


def _anchor(hunks: tuple[DiffHunk, ...], dead: list[_NewDef]) -> tuple[str, int] | None:
    """The first dead def, else the first added production line, else any."""
    if dead:
        return dead[0].file, dead[0].line
    ordered = sorted(hunks, key=lambda h: not is_production_path(h.file_path))
    for hunk in ordered:
        for lineno, _ in added_lines(hunk):
            return hunk.file_path, lineno
    return None


def _parse_files(
    hunks: list[DiffHunk], file_contents: dict[str, str],
) -> tuple[dict[str, _ParsedFile], str]:
    """Parsed Python files, and the joined text of the rest."""
    added_by_path: dict[str, set[int]] = {}
    edited_by_path: dict[str, set[str]] = {}
    for hunk in hunks:
        added_by_path.setdefault(hunk.file_path, set()).update(
            n for n, _ in added_lines(hunk)
        )
        edited_by_path.setdefault(hunk.file_path, set()).update(
            m.group(1) for row in diff_lines(hunk.body)
            if (m := _REMOVED_DEF_RE.match(row))
        )
    parsed: dict[str, _ParsedFile] = {}
    other_text: list[str] = []
    for path, added in added_by_path.items():
        tree = _parse(file_contents.get(path)) if path.endswith(".py") else None
        if tree is not None:
            parsed[path] = _ParsedFile(
                tree, frozenset(added), frozenset(edited_by_path[path]),
            )
        else:
            other_text.append(file_contents.get(path, ""))
    return parsed, "\n".join(other_text)


def _diff_changes_runtime(
    production: list[DiffHunk], parsed: dict[str, _ParsedFile], dead: list[_NewDef],
    inert_files: frozenset[str] = frozenset(),
) -> bool:
    runtime = {
        path: _runtime_lines(p.tree, {d.line for d in dead if d.file == path})
        for path, p in parsed.items()
    }
    return any(
        _hunk_changes_runtime(h, parsed, runtime, inert_files) for h in production
    )


def _names_changed_doc(hunks: tuple[DiffHunk, ...], pr_title: str) -> bool:
    """The title names a doc file this diff changes, by path or basename."""
    title = (pr_title or "").lower()
    return any(
        _is_doc_path(h.file_path)
        and (h.file_path.lower() in title or h.file_path.rsplit("/", 1)[-1].lower() in title)
        for h in hunks
    )


_CONDITIONAL_RE = re.compile(r"^\s*if\s+(?P<antecedent>[^,]+),", re.IGNORECASE)
_NEGATORS = frozenset({"no", "not", "never", "none"})
_FILLER_WORDS = frozenset({"a", "an", "the", "any", "some"})
_ANTECEDENT_WORD_RE = re.compile(r"[a-z0-9_.>=<-]+")


def _antecedent(text: str) -> tuple[frozenset[str], bool] | None:
    """`If P, ...` as (P's words less negation and articles, negated?).
    "n't" counts as a negation ("doesn't exist" pairs with "exists")."""
    found = _CONDITIONAL_RE.match(text)
    if found is None:
        return None
    raw = found.group("antecedent").lower().replace("n't", " not")
    words = _ANTECEDENT_WORD_RE.findall(raw)
    negations = sum(w in _NEGATORS for w in words)
    core = frozenset(
        w for w in words if w not in _NEGATORS and w not in _FILLER_WORDS
        and w not in {"does", "do", "is", "are"}
    )
    return (core, negations % 2 == 1) if core else None


def _exempt_by_sibling(
    criteria: tuple[LinkedCriterion, ...], state: list[LinkedCriterion],
) -> set[tuple[int, int]]:
    """Criteria whose `if P` / `if not P` sibling in the same issue can be
    met without runtime change (grug#1752). Exactly one branch of the pair
    can ever be delivered; when the diff delivers the sibling, this
    branch's antecedent is false and no diff can satisfy it. A pair whose
    branches both need runtime change exempts neither, and an unpaired
    conditional is still a runtime criterion."""
    in_state = {(c.issue, c.number) for c in state}
    exempt: set[tuple[int, int]] = set()
    for c in state:
        mine = _antecedent(c.text)
        if mine is None:
            continue
        for other in criteria:
            theirs = _antecedent(other.text)
            if (
                other.issue == c.issue and other.number != c.number
                and theirs is not None and theirs[0] == mine[0]
                and theirs[1] != mine[1]
                and (other.issue, other.number) not in in_state
            ):
                exempt.add((c.issue, c.number))
    return exempt


# A fixture can specify its own output, and running a suite can be the
# deliverable (#2240). Require a whole verification instruction with short
# noun phrases. A bare mention of a fixture or suite is insufficient.
_VERIFICATION_STEPS = (
    re.compile(
        r"(?:a|the) fixture using ([\w -]+) returns ([\w -]+) "
        r"and ignores (\w+(?:, \w+)*,? and \w+)\.?",
        re.IGNORECASE,
    ),
    re.compile(
        r"run ([\w -]+) suite against ([\w -]+) and record the passing results?\.?",
        re.IGNORECASE,
    ),
)


def _verification_step(text: str) -> bool:
    """Reject embedded runtime clauses even when the outer shape matches."""
    normalized = " ".join(text.split())
    if len(normalized) > 256 or _LIVE_STATE_RE.search(normalized):
        return False
    for pattern in _VERIFICATION_STEPS:
        match = pattern.fullmatch(normalized)
        if match:
            return all(
                _is_plain_noun_phrase(part) and not _RUNTIME_TRIGGER_RE.search(part)
                and not re.search(r"\b(?:or|then|must|shall)\b", part, re.IGNORECASE)
                for part in match.groups()
            ) and all(" and " not in part.lower() for part in match.groups()[:2])
    return False


def _is_assertion(node: ast.AST) -> bool:
    return isinstance(node, ast.Assert) or (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
        and node.func.attr.startswith("assert")
    )


def _adds_test_assertion(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str],
) -> bool:
    """Require an added assertion in a test body, never a quoted example."""
    tests = [h for h in hunks if h.file_path.endswith(".py") and is_test_file(h.file_path)]
    parsed, _ = _parse_files(tests, file_contents)
    return any(
        _is_assertion(node) and node.lineno in file.added
        for file in parsed.values()
        for func, _ in _defs(file.tree) if func.name.startswith("test_")
        for statement in func.body for node in ast.walk(statement)
    )


def _state_criteria(
    criteria: tuple[LinkedCriterion, ...], renamed: tuple[tuple[str, str], ...],
    hunks: tuple[DiffHunk, ...] = (),
) -> list[LinkedCriterion]:
    """The runtime and `Live:` criteria a change must make true, less those
    a production rename in the diff meets (#1379), less a CI run that
    happens only after the merge (#1509), less a citation a doc hunk adds
    (#2156), and less the untaken branch of an if/else pair whose other
    branch needs no runtime change (#1752)."""
    state = [
        c for c in criteria
        if (_is_runtime_criterion(c.text) or _is_live_criterion(c.text))
        and not _met_by_rename(c.text, renamed)
        and not is_future_post_merge_observation(c.text)
        and not _cited_by_doc_hunk(c.text, hunks)
    ]
    exempt = _exempt_by_sibling(criteria, state)
    return [c for c in state if (c.issue, c.number) not in exempt]


def _unmet_criteria_finding(
    criteria: tuple[LinkedCriterion, ...], hunks: tuple[DiffHunk, ...],
    production: list[DiffHunk], parsed: dict[str, _ParsedFile],
    dead: list[_NewDef], inert: frozenset[str], new_files: frozenset[str],
    pr_title: str, removed_files: frozenset[str] = frozenset(),
    renamed: tuple[tuple[str, str], ...] = (),
) -> Finding | None:
    """One high `intent-mismatch` for the criteria no hunk can meet, or None.

    First: nothing in the diff runs, so every runtime and `Live:` criterion
    is unmet. Else: every such criterion is a live-state check, and nothing
    in the diff manages that state.

    Never when the diff deletes a production file (a deletion changes what
    ships, and deleted files have no hunk to judge), or when the title
    names a doc the diff changes (a doc ticket: its criteria describe the
    doc, whatever words they use)."""
    if any(is_production_path(p) for p in removed_files) or _names_changed_doc(hunks, pr_title):
        return None
    anchor = _anchor(hunks, dead)
    state = _state_criteria(criteria, renamed, hunks)
    if not (state and anchor):
        return None
    if not _diff_changes_runtime(production, parsed, dead, inert):
        stranded = tuple(sorted(p for p in inert if any(h.file_path == p for h in hunks)))
        return _mismatch_finding(state, anchor, dead, pr_title, stranded)
    if all(_is_live_state_criterion(c.text) for c in state) and not _manages_state(
        production, new_files,
    ):
        scripts = tuple(sorted({h.file_path for h in production}))
        return _live_state_finding(state, anchor, scripts, pr_title)
    return None


def scan_criteria_coverage(
    hunks: tuple[DiffHunk, ...],
    file_contents: dict[str, str],
    *,
    criteria: tuple[LinkedCriterion, ...],
    pr_title: str,
    pr_body: str,
    new_files: frozenset[str] = frozenset(),
    removed_files: frozenset[str] = frozenset(),
    renamed: tuple[tuple[str, str], ...] = (),
) -> tuple[Finding, ...]:
    """Dead new functions, and runtime criteria no hunk can satisfy.

    `new_files` / `removed_files`: paths the diff adds or deletes
    (`diff_parser.file_changes`), so a new script nothing names can count
    as inert, and a deletion counts as a change. `renamed`: the (old, new)
    paths the diff renames, so a criterion that asks for a renamed
    module's behavior kept is met (#1379). Empty keeps the #1179
    behavior."""
    production = [h for h in hunks if is_production_path(h.file_path)]
    parsed, other_text = _parse_files(production, file_contents)
    py_refs = {path: list(_references(p.tree)) for path, p in parsed.items()}
    dead = sorted(
        _dead_defs(parsed, py_refs, other_text, pr_body or ""),
        key=lambda d: (d.file, d.line),
    )
    findings = [
        _dead_code_finding(root, stranded)
        for root, stranded in _call_trees(dead, py_refs)
    ]
    # None (past the scan bounds) means not evaluated: nothing is inert.
    inert = unreferenced_new_files(new_files, hunks, pr_body or "") or frozenset()
    verification = {c for c in criteria if _verification_step(c.text)}
    if verification and _adds_test_assertion(hunks, file_contents):
        criteria = tuple(c for c in criteria if c not in verification)
    unmet = _unmet_criteria_finding(
        criteria, hunks, production, parsed, dead, inert, new_files, pr_title,
        removed_files, renamed,
    )
    return tuple(findings + ([unmet] if unmet else []))
