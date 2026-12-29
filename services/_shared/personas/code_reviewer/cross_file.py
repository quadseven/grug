"""Cross-file review context - 1-hop symbol resolution (#468, epic #464
slice 4 = PRD #346 P1.1, the repo-graph review capability tracer).

The Elder sees changed files (whole-file since #336) but nothing else in
the repo. The highest-value review questions are cross-file: "does the
CALLER of this changed function handle the new signature?". This module
resolves the diff's interesting symbols to the UNCHANGED files that
define or call them, so those files ride into the review prompt as extra
context (rendered by `review_evidence`'s reviewer and judge views, flagged never - the
paired `caller-not-updated` rule anchors findings on the DIFF line).

PREMISE NOTE (recorded in DESIGN.md): GitHub's `/search/code` indexes the
DEFAULT BRANCH only, so search is used solely for PATH discovery; each
discovered file's CONTENT is then fetched at the PR's head SHA via the
contents API (SHA-accurate). A caller that exists only on the PR branch
is invisible to search - accepted for the tracer (callers needing update
live on the default branch).

TRACER SCOPE: symbol extraction uses regex for Python, JavaScript,
TypeScript, Go, and C/C++. Content lookup includes Python sources and,
when the diff touches JS or TS, JS/TS definitions of searched identifiers.
The lazy tree-sitter repo index is deferred.

FAIL-SAFE contract: every error path degrades to `{}` - today's
diff-only review - and logs `cross_file_context_degraded`. No cache:
The durable snapshot claim already guarantees one completed review per exact
base/head/intent input, so a per-head cache would rarely hit and could return
context for the wrong base or intent.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum
from urllib.parse import quote

import httpx

from personas import review_publish
from personas.code_reviewer.code_search import CodeSearch
from personas.code_reviewer.diff_parser import DiffHunk

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.cross_file")

# Hard budgets. GitHub code search allows 10 requests/min per installation -
# one search per symbol means _MAX_SYMBOLS bounds the rate-limit exposure per
# review (`code_search` waits the limit out once). _MAX_FILE_BYTES bounds what
# one file may cost to scan, not the prompt: only an excerpt is sent, and
# _MAX_CROSS_FILE_TOTAL_CHARS bounds that.
_MAX_SYMBOLS = 5
_MAX_FILES = 5
_MAX_FILE_BYTES = 512 * 1024
_SEARCH_TIMEOUT = 10  # seconds, per call
_SEARCH_MAX_WORKERS = 4
_CONTENT_MAX_WORKERS = 5
# GLOBAL wall-clock budget for the WHOLE cross-file phase (codex
# peer-review HIGH, PR #480): per-call timeouts alone allow up to
# (_MAX_SYMBOLS + _MAX_FILES) x _SEARCH_TIMEOUT ~= 100s of slow-but-not-
# failing responses before the review even starts. The #468 acceptance
# bound is <10s p95 added latency; stop BOTH search and content fetching
# the moment the deadline passes and degrade to whatever was collected.
_TOTAL_BUDGET_SECONDS = 8.0

# Added-line function definition: `+def foo(` / `+    def foo(`.
_PY_DEF = re.compile(r"^\+\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.MULTILINE)
# ENCLOSING function of a body-only change (codex round 3, PR #480): a
# function that gains a new raise/return inside its body without touching
# its `def` line still changes its CONTRACT - its callers matter. The
# enclosing def shows up as a CONTEXT line (` def foo(`) near the hunk
# start and/or in the hunk section header (`@@ -a,b +c,d @@ def foo(...)`).
_PY_CONTEXT_DEF = re.compile(r"^[ -]\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.MULTILINE)
_PY_SECTION_DEF = re.compile(r"^@@[^@]*@@\s.*?\b(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.MULTILINE)
# A call on an added line: `name(` not preceded by `.` (method calls on
# unknown receivers are noise for a 1-hop tracer) or `def `.
_PY_CALL = re.compile(r"^\+.*?(?<![\w.])([A-Za-z_]\w*)\s*\(", re.MULTILINE)

# Python builtins + stdlib-common noise a 1-hop lookup would waste budget
# on. Not exhaustive - just the high-frequency call targets.
_STOP_NAMES = frozenset({
    "print", "len", "str", "int", "float", "bool", "list", "dict", "set",
    "tuple", "frozenset", "range", "enumerate", "zip", "map", "filter",
    "sorted", "reversed", "sum", "min", "max", "abs", "round", "open",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "type",
    "super", "repr", "hash", "id", "iter", "next", "vars", "format",
    "def", "if", "elif", "while", "for", "return", "yield", "raise",
    "assert", "with", "lambda", "not", "and", "or", "in", "is",
    "async", "await",
})


@dataclass(frozen=True, slots=True)
class _BraceLanguage:
    definition: re.Pattern[str]
    call: re.Pattern[str]
    stop_names: frozenset[str]


_NAME = r"[A-Za-z_]\w*"
_IDENTIFIER_CALL = re.compile(rf"\b({_NAME})\s*\(")
_JS_NAME = r"[A-Za-z_$][\w$]*"
_JS_TYPE_PARAMS = r"(?:<[^>\n]+>)?"
_JS = _BraceLanguage(
    re.compile(
        rf"\s*(?:(?:(?:export|default|async)\s+)*function(?:\s+|\s*\*\s*)"
        rf"({_JS_NAME}){_JS_TYPE_PARAMS}\s*\("
        rf"|(?:export\s+)?const\s+({_JS_NAME})(?:\s*:[^=]+)?\s*=\s*"
        rf"(?:async\s+)?{_JS_TYPE_PARAMS}\s*(?:\([^;]*\)|{_JS_NAME})\s*(?::[^=]+)?=>"
        rf"|(?:(?:public|private|protected|static|async|override|get|set)\s+)*"
        rf"({_JS_NAME}){_JS_TYPE_PARAMS}\s*\([^;]*\)\s*(?::[^;{{]+)?\s*\{{)"
    ),
    re.compile(rf"(?<![\w$])({_JS_NAME})\s*\("),
    frozenset({
        "if", "for", "while", "switch", "catch", "with", "return", "throw", "typeof",
        "void", "delete", "new", "super", "import", "async", "await", "function", "require",
        "eval", "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURI", "decodeURI",
        "encodeURIComponent", "decodeURIComponent", "setTimeout", "setInterval",
        "clearTimeout", "clearInterval", "Array", "BigInt", "Boolean", "Date", "Error",
        "Map", "Number", "Object", "Promise", "RegExp", "Set", "String", "Symbol", "WeakMap",
        "WeakSet", "log", "stringify",
    }),
)
_GO = _BraceLanguage(
    re.compile(rf"\s*func\s+(?:\([^)]*\)\s*)?({_NAME})(?:\[[^\]]+\])?\s*\("),
    _IDENTIFIER_CALL,
    frozenset({
        "if", "for", "switch", "select", "return", "defer", "go", "func", "append", "cap",
        "clear", "close", "complex", "copy", "delete", "imag", "len", "make", "max", "min",
        "new", "panic", "print", "println", "real", "recover", "bool", "byte", "complex64",
        "complex128", "float32", "float64", "int", "int8", "int16", "int32", "int64", "rune",
        "string", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr", "Print", "Printf",
        "Println",
    }),
)
_CXX_TYPE = rf"{_NAME}(?:::{_NAME})*(?:<[^<>;{{}}]*>)?"
_CXX = _BraceLanguage(
    re.compile(
        rf"\s*(?:{_CXX_TYPE}\s+)*{_CXX_TYPE}(?:\s*[*&]+\s*|\s+)"
        rf"(?:{_NAME}::)*({_NAME})\s*\([^;{{}}]*\)\s*"
        r"(?:(?:const|volatile|noexcept|override|final)\b\s*|&\s*)*"
        # The opening brace can be on the next line or outside the hunk.
        r"(?:->\s*[^;{}]+)?(?:\{|$)"
    ),
    _IDENTIFIER_CALL,
    frozenset({
        "if", "for", "while", "switch", "catch", "return", "throw", "new", "delete", "sizeof",
        "alignof", "_Alignof", "typeid", "decltype", "defined", "static_assert", "_Static_assert",
        "constexpr", "noexcept", "static_cast", "dynamic_cast", "const_cast", "reinterpret_cast",
        "assert", "printf", "fprintf", "snprintf", "sprintf", "scanf", "puts", "putchar", "malloc",
        "calloc", "realloc", "free", "memcpy", "memmove", "memset", "strlen", "strcmp", "exit",
        "abort", "bool", "char", "double", "float", "int", "long", "short", "unsigned", "void",
        "size_t", "move", "forward",
    }),
)
_BRACE_LANGUAGES = {
    **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"), _JS),
    ".go": _GO,
    **dict.fromkeys((".c", ".cc", ".cpp", ".h", ".hpp"), _CXX),
}


def _is_javascript_path(path: str) -> bool:
    return _BRACE_LANGUAGES.get(os.path.splitext(path)[1].lower()) is _JS


# A quoted string literal on a changed line. No quote characters inside, so
# the value can ride into a code-search phrase query unescaped. Only
# natural-language text qualifies (a word character AND whitespace, 4+ chars):
# short literals ("a", "--", "ok") match everywhere, and a whitespace-free
# literal is as likely a removed token or key as a message - it must never
# be sent to code search or logged as a symbol.
_STRING_LITERAL = re.compile(r"""(?:"([^"\\\n]{4,})"|'([^'"\\\n]{4,})')""")
_MAX_LITERALS = 2

_PY_LINE_DEF = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")

# Snippet bounds (codex round 7, PR #480): ship only windows AROUND the
# symbol matches, never the whole unchanged file - less data leaves the
# boundary and the prompt stays cheap. Line numbers are ORIGINAL (the
# caller-not-updated rule cites caller path:line).
_SNIPPET_RADIUS = 10
_MAX_SNIPPET_WINDOWS = 3
_MAX_SNIPPET_LINES = 80

# Cross-file context character budget (T1756): total characters across all
# cross-file snippets. Replaces the fixed _MAX_FILES count with a budget
# that fits the prompt window. A file that does not fit is dropped whole.
_MAX_CROSS_FILE_TOTAL_CHARS = 40_000

class FileTag(Enum):
    """Priority order for cross-file context: callers matter most (they
    may break), then tests (they pin contracts), then definitions (for
    understanding the callee)."""
    CALLER = 0
    TEST = 1
    DEFINITION = 2


@dataclass(frozen=True, slots=True)
class CrossFileCandidate:
    """A candidate cross-file context file with its classification and
    matched symbols. Used for pure ranking before budget trimming."""
    path: str
    content: str
    matched_symbols: tuple[str, ...]
    tag: FileTag


def is_test_file(path: str) -> bool:
    """Return True if `path` looks like a test file: under a tests/
    directory, or named test_*.py or *_test.py. Pure."""
    name = path.split("/")[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py"):
        return True
    parts = path.split("/")
    return any(p == "tests" for p in parts)


def _defines_symbol(content: str, symbol: str) -> bool:
    """Check if `content` defines `symbol` as a function or class. Pure."""
    # Content may have line numbers prefixed (e.g., "1: def foo():")
    # Match optional line number prefix: ^\d+:\s*
    line_prefix = r"(?:\d+:\s*)?"
    # Function definition: def symbol( or async def symbol(
    if re.search(
        rf"^{line_prefix}\s*(?:async\s+)?def\s+{re.escape(symbol)}\s*\(",
        content,
        re.MULTILINE,
    ):
        return True
    # Class definition: class symbol( or class symbol:
    if re.search(
        rf"^{line_prefix}\s*class\s+{re.escape(symbol)}\s*[\(:]",
        content,
        re.MULTILINE,
    ):
        return True
    return False


def tag_candidate(candidate: CrossFileCandidate) -> CrossFileCandidate:
    """Classify a candidate as CALLER, TEST, or DEFINITION based on path
    and content. Pure; returns a new candidate with the tag set."""
    # Test files always tag as TEST (highest priority after caller)
    if is_test_file(candidate.path):
        return replace(candidate, tag=FileTag.TEST)

    # The JavaScript lookup already found the definition in its snippet.
    if candidate.tag is FileTag.DEFINITION:
        return candidate

    # If the content defines any of the matched symbols, it's a DEFINITION
    for sym in candidate.matched_symbols:
        if _defines_symbol(candidate.content, sym):
            return replace(candidate, tag=FileTag.DEFINITION)

    # Otherwise it's a CALLER (references the symbol without defining it)
    return replace(candidate, tag=FileTag.CALLER)


def rank_cross_file_candidates(
    candidates: list[CrossFileCandidate],
    char_budget: int = _MAX_CROSS_FILE_TOTAL_CHARS,
) -> list[CrossFileCandidate]:
    """Rank candidates by tag priority (CALLER > TEST > DEFINITION), then
    by number of matched symbols descending, then trim to `char_budget`
    by dropping the lowest-ranked whole file first. Pure; no I/O."""
    if not candidates:
        return []

    # Tag each candidate first
    tagged = [tag_candidate(c) for c in candidates]

    # Sort by: tag priority (lower enum value = higher priority), then
    # by matched symbol count descending, then by path for determinism.
    tagged.sort(
        key=lambda c: (c.tag.value, -len(c.matched_symbols), c.path)
    )

    # Trim to character budget by keeping highest-ranked files that fit.
    # A file that doesn't fit is dropped entirely (never cut mid-snippet).
    kept: list[CrossFileCandidate] = []
    total = 0
    for c in tagged:
        c_len = len(c.content)
        if total + c_len <= char_budget:
            kept.append(c)
            total += c_len
        else:
            # Drop this file and all lower-ranked ones (they're larger or equal)
            break
    return kept


def _symbol_snippet(
    content: str, symbols: tuple[str, ...], *, javascript_definition: bool = False,
) -> tuple[str, tuple[str, ...]] | None:
    """Bounded, original-line-numbered windows around mentions of `symbols`
    or their definitions for JS/TS, with the names witnessed in those windows.
    Return None on an unrelated search hit."""
    lines = content.splitlines()
    definitions: dict[int, str] = {}
    if javascript_definition:
        for i, line in enumerate(lines):
            name = _definition_name(_JS.definition, line, _JS.stop_names)
            if name is not None and name in symbols:
                definitions[i] = name
        hits = list(definitions)
    else:
        hits = [i for i, line in enumerate(lines) if any(s in line for s in symbols)]
    if not hits:
        return None
    windows: list[tuple[int, int]] = []
    for i in hits:
        lo = max(0, i - _SNIPPET_RADIUS)
        hi = min(len(lines), i + _SNIPPET_RADIUS + 1)
        if windows and lo <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(hi, windows[-1][1]))
        elif len(windows) < _MAX_SNIPPET_WINDOWS:
            windows.append((lo, hi))
        else:
            break
    out: list[str] = []
    shown_definitions: set[str] = set()
    total = 0
    for lo, hi in windows:
        if out:
            out.append("...")
        for j in range(lo, hi):
            if total >= _MAX_SNIPPET_LINES:
                break
            out.append(f"{j + 1}: {lines[j]}")
            if j in definitions:
                shown_definitions.add(definitions[j])
            total += 1
    snippet = "\n".join(out)
    if javascript_definition:
        matched = tuple(s for s in dict.fromkeys(symbols) if s in shown_definitions)
    else:
        matched = tuple(s for s in symbols if s in snippet)
    return (snippet, matched) if matched else None


def _definition_name(
    pattern: re.Pattern[str], line: str, stop_names: frozenset[str],
) -> str | None:
    match = pattern.match(line)
    # The JavaScript alternatives each capture the name in a separate group.
    if match:
        return next((name for name in match.groups() if name and name not in stop_names), None)
    return None


def _brace_hunk_symbols(
    body: str, language: _BraceLanguage,
) -> tuple[list[str], list[str], list[str]]:
    added: list[str] = []
    enclosing: list[str] = []
    calls: list[str] = []
    header, *lines = body.splitlines()
    for line in lines:
        if not line or line[0] not in "+ -" or line[1:].lstrip().startswith("//"):
            continue
        name = _definition_name(language.definition, line[1:], language.stop_names)
        if name:
            (added if line[0] == "+" else enclosing).append(name)
        if line[0] == "+":
            calls.extend(language.call.findall(line[1:]))
    section = header.split("@@", 2)[-1]
    name = _definition_name(language.definition, section, language.stop_names)
    if name:
        enclosing.append(name)
    return added, enclosing, calls


def _enclosing_def_from_content(
    content: str, first_added_line: int, pattern: re.Pattern[str], stop_names: frozenset[str],
) -> str | None:
    """Nearest `def` at or above `first_added_line` (1-based) in the full
    file content - the enclosing function of a body-only change whose def
    line sits OUTSIDE the diff context window (codex round 4, PR #480).
    Pure; None when no def precedes the line (module-level change)."""
    lines = content.splitlines()
    for i in range(min(first_added_line, len(lines)) - 1, -1, -1):
        name = _definition_name(pattern, lines[i], stop_names)
        if name:
            return name
    return None


def _is_prose(lit: str) -> bool:
    return bool(re.search(r"\w", lit) and re.search(r"\s", lit))


def _removed_literals(hunks: Iterable[DiffHunk]) -> list[str]:
    """String literals a hunk REMOVES and does not re-add (#847). A changed
    user-facing value has no def or call symbol, so these are the only handle
    for finding an UNCHANGED test that still asserts the old value (the
    `stale-test-assertion` rule). Pure; first-seen order, capped."""
    out: list[str] = []
    for h in hunks:
        lines = h.body.splitlines()
        added = set(_line_literals(ln for ln in lines if ln.startswith("+")))
        for lit in _line_literals(ln for ln in lines if ln.startswith("-")):
            if _is_prose(lit) and lit not in added and lit not in out:
                out.append(lit)
    return out[:_MAX_LITERALS]


def _line_literals(diff_lines: Iterable[str]) -> list[str]:
    """Every whole string literal on `diff_lines` (the +/- marker dropped).
    Whole literals, not substrings: a removed "Welcome back" that only
    survives inside an added "Welcome back, friend" is still gone."""
    return [
        m.group(1) or m.group(2)
        for ln in diff_lines
        for m in _STRING_LITERAL.finditer(ln[1:])
    ]


def extract_symbols(
    hunks: tuple[DiffHunk, ...],
    file_contents: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """Pull cross-file-interesting symbols from supported source files:

    1. Function defs the diff adds/changes on a `+` line (their CALLERS
       elsewhere may break on the new signature) - listed first, they
       are the highest-value lookups.
    2. ENCLOSING functions of body-only changes: a new raise or changed
       return inside an untouched `def` line still changes the contract
       its callers rely on. Found via context-line / hunk section-header
       defs (codex round 3) and - when `file_contents` (the #336
       full-file fetch) is available - by walking UP from the first
       added line to the nearest preceding def, covering defs entirely
       outside the diff context window (codex round 4).
    3. String literals the diff removes (#847): an untouched test may
       still assert the old value.
    4. Called names the diff adds that are NOT defined in-diff (their
       DEFINITION elsewhere tells the reviewer what the call does).

    Pure; capped at `_MAX_SYMBOLS`; dedup preserves first-seen order.
    """
    contents = file_contents or {}
    defs: list[str] = []
    calls: list[str] = []
    defined_here: set[str] = set()
    supported_hunks: list[DiffHunk] = []
    for h in hunks:
        extension = os.path.splitext(h.file_path)[1].lower()
        language = _BRACE_LANGUAGES.get(extension)
        if language:
            added, enclosing, called = _brace_hunk_symbols(h.body, language)
            line_def = language.definition
            stop_names = language.stop_names
        elif extension in {".py", ".pyi", ".pyw"}:
            added = _PY_DEF.findall(h.body)
            enclosing = _PY_CONTEXT_DEF.findall(h.body) + _PY_SECTION_DEF.findall(h.body)
            called = _PY_CALL.findall(h.body)
            line_def = _PY_LINE_DEF
            stop_names = _STOP_NAMES
        else:
            continue
        supported_hunks.append(h)
        content = contents.get(h.file_path)
        if content and h.new_lines:
            name = _enclosing_def_from_content(
                content, min(h.new_lines), line_def, stop_names if language else frozenset(),
            )
            if name:
                enclosing.append(name)
        for name in added + enclosing:
            defined_here.add(name)
            if name not in defs:
                defs.append(name)
        for name in called:
            if name not in stop_names and name not in calls:
                calls.append(name)

    literals = [lit for lit in _removed_literals(supported_hunks) if lit not in defs]
    out: list[str] = list(defs) + literals
    for name in calls:
        # A name defined in-diff needs no definition lookup; as a DEF it
        # is already queued above (callers elsewhere still matter).
        if name not in defined_here and name not in out:
            out.append(name)
    if len(out) > _MAX_SYMBOLS:
        # The removed literals keep their slots (#847): a diff that adds
        # many defs would otherwise push out the only symbol that finds an
        # untouched test still asserting the old value. Order is kept.
        room = _MAX_SYMBOLS - len(literals)
        kept = set([name for name in out if name not in literals][:room])
        out = [name for name in out if name in literals or name in kept]
    return tuple(out)


def _remaining_budget(deadline: float, code_search: CodeSearch) -> float:
    return deadline + code_search.waited - time.monotonic()


def _search_symbol_paths(
    code_search: CodeSearch,
    sym: str,
    deadline: float,
    stop_event: threading.Event,
) -> list[str]:
    if stop_event.is_set():
        return []
    remaining = _remaining_budget(deadline, code_search)
    if remaining <= 0:
        stop_event.set()
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "budget", "phase": "search"},
        )
        return []
    try:
        resp = code_search.search(sym, timeout=min(_SEARCH_TIMEOUT, remaining))
        items = (resp.json() or {}).get("items", [])
    except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (403, 429):
            stop_event.set()
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "search", "symbol": sym, "error": str(e)},
        )
        return []
    return [p for item in items if (p := item.get("path"))]


def _discover_candidate_paths(
    code_search: CodeSearch,
    target_symbols: tuple[str, ...],
    deadline: float,
    exclude_paths: frozenset[str],
) -> tuple[list[str], dict[str, list[str]]]:
    stop_event = threading.Event()
    workers = min(_SEARCH_MAX_WORKERS, len(target_symbols))
    if workers <= 1:
        results = [
            (sym, _search_symbol_paths(code_search, sym, deadline, stop_event))
            for sym in target_symbols
        ]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                (sym, pool.submit(_search_symbol_paths, code_search, sym, deadline, stop_event))
                for sym in target_symbols
            ]
            results = [(sym, fut.result()) for sym, fut in futures]

    candidate_paths: list[str] = []
    javascript_paths: dict[str, list[str]] = {}
    search_javascript = any(_is_javascript_path(path) for path in exclude_paths)
    for sym, paths in results:
        for p in paths:
            if p in exclude_paths:
                continue
            if p.endswith(".py") and p not in candidate_paths:
                candidate_paths.append(p)
            elif search_javascript and _is_javascript_path(p) and re.fullmatch(_JS_NAME, sym):
                javascript_paths.setdefault(p, []).append(sym)
    return candidate_paths, javascript_paths


def _fetch_content_rest(
    client: httpx.Client,
    install_token: str,
    owner: str,
    repo: str,
    path: str,
    head_sha: str,
    deadline: float,
    code_search: CodeSearch,
    stop_event: threading.Event,
) -> tuple[str, str | None]:
    if stop_event.is_set():
        return path, None
    remaining = _remaining_budget(deadline, code_search)
    if remaining <= 0:
        stop_event.set()
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "budget", "phase": "content"},
        )
        return path, None
    try:
        resp = client.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
            params={"ref": head_sha},
            headers={
                "Authorization": f"Bearer {install_token}",
                "Accept": "application/vnd.github.raw",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=min(_SEARCH_TIMEOUT, remaining),
        )
        resp.raise_for_status()
        if len(resp.content) > _MAX_FILE_BYTES:
            log.info(
                "cross_file_context_degraded",
                extra={"stage": "size", "path": path, "bytes": len(resp.content)},
            )
            return path, None
        return path, resp.text
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "content", "path": path, "error": str(e)},
        )
        return path, None


def _fetch_rest_fallback(
    client: httpx.Client,
    install_token: str,
    owner: str,
    repo: str,
    rest_paths: list[str],
    head_sha: str,
    deadline: float,
    code_search: CodeSearch,
) -> dict[str, str]:
    stop_event = threading.Event()
    workers = min(_CONTENT_MAX_WORKERS, len(rest_paths))
    if workers <= 1:
        fetched = [
            _fetch_content_rest(
                client, install_token, owner, repo, p, head_sha,
                deadline, code_search, stop_event,
            )
            for p in rest_paths
        ]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _fetch_content_rest,
                    client, install_token, owner, repo, p, head_sha,
                    deadline, code_search, stop_event,
                )
                for p in rest_paths
            ]
            fetched = [fut.result() for fut in futures]
    return {path: text for path, text in fetched if text is not None}


def _fetch_candidate_texts(
    client: httpx.Client,
    install_token: str,
    owner: str,
    repo: str,
    paths: tuple[str, ...],
    head_sha: str,
    deadline: float,
    code_search: CodeSearch,
) -> dict[str, str]:
    if not paths:
        return {}
    remaining = _remaining_budget(deadline, code_search)
    if remaining <= 0:
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "budget", "phase": "content", "collected": 0},
        )
        return {}
    try:
        texts, absent = review_publish._read_blobs_graphql(
            install_token, owner, repo, paths, head_sha,
            timeout=min(_SEARCH_TIMEOUT, remaining),
        )
    except (httpx.HTTPError, review_publish.GraphQLBlobsError, ValueError) as e:
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "graphql", "files": len(paths), "error": str(e)[:200]},
        )
        texts, absent = {}, set()

    collected: dict[str, str] = {}
    for path, text in texts.items():
        size = len(text.encode("utf-8"))
        if size > _MAX_FILE_BYTES:
            log.info(
                "cross_file_context_degraded",
                extra={"stage": "size", "path": path, "bytes": size},
            )
            continue
        collected[path] = text

    rest_paths = [p for p in paths if p not in texts and p not in absent]
    if not rest_paths:
        return collected
    if _remaining_budget(deadline, code_search) <= 0:
        log.info(
            "cross_file_context_degraded",
            extra={"stage": "budget", "phase": "content", "collected": len(collected)},
        )
        return collected
    collected.update(
        _fetch_rest_fallback(
            client, install_token, owner, repo, rest_paths, head_sha,
            deadline, code_search,
        )
    )
    return collected


def _build_candidates(
    ordered_paths: tuple[str, ...],
    texts: dict[str, str],
    symbols: tuple[str, ...],
    javascript_paths: dict[str, list[str]],
) -> list[CrossFileCandidate]:
    candidates: list[CrossFileCandidate] = []
    for path in ordered_paths:
        text = texts.get(path)
        if text is None:
            continue
        js_symbols = javascript_paths.get(path)
        candidate_symbols = tuple(js_symbols) if js_symbols else symbols
        evidence = _symbol_snippet(
            text, candidate_symbols, javascript_definition=js_symbols is not None,
        )
        if evidence is None:
            log.info(
                "cross_file_context_degraded",
                extra={"stage": "no_symbol_match", "path": path},
            )
            continue
        snippet, matched = evidence
        if len(snippet) > _MAX_CROSS_FILE_TOTAL_CHARS:
            # Very long lines: it can never fit, and the ranking stops at the
            # first excerpt that does not, so it would hide every one after it.
            log.info(
                "cross_file_context_degraded",
                extra={"stage": "excerpt_size", "path": path, "chars": len(snippet)},
            )
            continue
        candidates.append(
            CrossFileCandidate(
                path=path,
                content=snippet,
                matched_symbols=matched,
                tag=FileTag.DEFINITION if js_symbols is not None else FileTag.CALLER,
            )
        )
    return candidates


def fetch_cross_file_context(
    install_token: str,
    owner: str,
    repo: str,
    symbols: tuple[str, ...],
    *,
    head_sha: str,
    exclude_paths: frozenset[str],
) -> dict[str, str]:
    """Resolve `symbols` to UNCHANGED files via code-search (path discovery
    on the default-branch index) and fetch each file's content AT
    `head_sha` (GraphQL batch with REST fallback - SHA-accurate). Returns
    {path: content}; `exclude_paths` (the diff's own files, already in #336
    context) are skipped. Results are ranked (CALLER > TEST > DEFINITION,
    then by matched symbol count) and trimmed to a character budget.
    FAIL-SAFE: any error degrades to partial-or-empty, logged.
    """
    if not symbols:
        return {}

    # Elapsed-time deadline (a comparison of monotonic DELTAS, not a
    # zero-sentinel): the whole phase - searches AND content fetches -
    # must finish inside _TOTAL_BUDGET_SECONDS. The one wait for GitHub's
    # code-search limit is not counted: without it the step finds nothing.
    deadline = time.monotonic() + _TOTAL_BUDGET_SECONDS

    with httpx.Client() as client:
        code_search = CodeSearch(
            install_token, owner, repo, per_page=_MAX_FILES, client=client,
        )
        candidate_paths, javascript_paths = _discover_candidate_paths(
            code_search, symbols[:_MAX_SYMBOLS], deadline, exclude_paths,
        )
        # Preserve the legacy Python fetch order under the shared wall-clock cap.
        ordered_paths = (*candidate_paths, *javascript_paths)
        texts = _fetch_candidate_texts(
            client, install_token, owner, repo, ordered_paths, head_sha,
            deadline, code_search,
        )

    candidates = _build_candidates(ordered_paths, texts, symbols, javascript_paths)
    ranked = rank_cross_file_candidates(candidates)
    log.info(
        "cross_file_context_built",
        extra={
            "candidates": len(candidates),
            "source_chars": {c.path: len(texts[c.path]) for c in ranked},
            "excerpt_chars": sum(len(c.content) for c in ranked),
        },
    )
    return {c.path: c.content for c in ranked}
