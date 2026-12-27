"""Repo-grounded verification pass for Elder findings (#708, epic #707).

The #707 scoreboard measured 64% of Elder's classified inline markings
getting REJECTED by PR authors, and the rejected class shares one root
cause: markings are published straight from model judgment over the diff,
with no step that checks the load-bearing claim against the repository.
Every same-day rejected example (PRs #694/#698/#706) was refutable with
one cheap, deterministic repo interrogation.

This module is that interrogation. It runs AFTER the exploitability judge
and BEFORE publication, over the `file_contents` snapshot the dispatch
already fetched (zero extra network), and kills findings whose claim the
evidence contradicts:

- ``non_code_file``: a rule whose claim requires EXECUTION (injection,
  event-loop, deadlock, ...; word-boundary matched) anchored in a
  document format (markdown/rst). Docs-class rules (claim drift, typos)
  and secret/credential findings survive - prose genuinely carries
  leaked tokens.
- ``sync_context``: a rule EXPLICITLY claiming async-context execution
  (sync-io-in-async, event-loop) whose anchored line sits inside a
  plain ``def`` in a module containing zero async constructs - nothing
  in-file can put that line on an event loop.
- ``fix_already_present``: the finding's own ``suggestion`` IS the anchored
  line, apart from spaces, or it only asks for a call the line already ends
  with ("apply .strip() to the raw value") - applying it changes nothing.
  Shared names prove nothing (#2338): ``if a.end <= now:`` proposed for
  ``if a.end > now:`` names the same attribute and is a real fix. Neither
  this check nor ``fix_block_present`` drops a high or critical finding;
  those go on to the refute gate.
- ``mitigation_present``: an interpolation-injection claim (ssrf, url,
  injection, traversal) whose anchored line is an f-string in which EVERY
  interpolation is exactly one call to a canonical sanitizer that escapes
  ``/`` (``quote`` needs ``safe=''``). The name of the call proves nothing
  (#2338): ``quote(owner)`` keeps the slash. This is the
  sibling of ``fix_already_present`` for the case where the mitigation is
  present in a DIFFERENT form than the one the model proposed - the reason
  ``fix_already_present`` misses it, since that check is token-matched
  against the model's own suggestion. Live instance: PR #766 published
  three HIGH ssrf markings against
  ``f"https://api.github.com/repos/{quote(owner, safe='')}/..."``, each
  claiming the value was interpolated "without validation" while
  ``quote(..., safe='')`` sat inline on the very line cited. The
  suggestion said "validate"/"allowlist", which appears nowhere, so no
  token matched and all three shipped.
- ``collection_lockstep``: a ``caller-not-updated`` claim whose only
  evidence is that one collection grew, so a SECOND collection must grow
  in lockstep (registry gained an entry, therefore the allowlist must
  too), anchored on a line that is not a def/raise/return. The rule is
  scoped to a changed signature, return shape or raise; two lists that
  share vocabulary do not share a membership rule. Live instance (#763):
  PR #762 grew the DoR rule registry and Elder demanded the persona-purity
  call-target allowlist grow with it, while the new rule dispatches inside
  ``run_all`` and the purity attester passed on the reviewed head.
- ``return_value_used``: a "return value is discarded / ignored / never
  read" claim naming its callee, where every call site of that callee in
  the fetched files consumes the result (a condition, an assignment, a
  return, an argument) and none is a bare statement. Live instance:
  mod-overseer PR 1083 marked ``GearReadOneEquipSpell``'s result as
  discarded while its only caller read
  ``if (!GearReadOneEquipSpell(spell.effects, resolved)) ...``. Callers in
  files the dispatch did not fetch are a residual risk, accepted under the
  inconclusive-keeps bias like ``sync_context``'s cross-file callers.
- ``callee_not_async``: a missing-await claim on a Python anchor whose
  every named callee is a plain ``def`` in the fetched files, with no
  ``async def`` of that name, no awaitable return, and no rebinding.
  ``sync_context`` leaves missing-await out on purpose, so nothing checked
  the callee. Live instances: every sampled marking of this class was
  declined (one public PR got the same claim three times); each named a
  plain ``def`` from the same diff, where the ``await`` it asked for would
  raise TypeError.
- ``redaction_artifact``: a non-secret finding built on Grug's OWN input
  redaction. The ``env-secret`` pattern in ``redact.py`` matches plain
  code (``api_key: fake_achievements``, ``token = get_app_jwt()``), so
  the model sees ``[REDACTED:env-secret]`` where a name sits in the head
  file. Live instance: a test lambda
  ``lambda steam_id, app_id, api_key: fake_achievements.get(...)`` drew
  two high markings (a NameError, and "str has no .get") on a test that
  passes. Kills only when the pattern re-matches the raw lines near the
  anchor and every value it would hide there is a name the module uses
  as code; a quoted literal is a real secret and keeps the finding.
- ``covered_by_passing_check``: a ``caller-not-updated`` claim whose cited
  file or symbol is covered by a check run that concluded ``success`` on
  the REVIEWED head. Unlike the kills above, the evidence is the PR's own
  CI, passed in by the dispatch, not the file snapshot. A check covers a
  finding when its name or output names a cited file's stem as a phrase
  (``attest_persona_purity.py`` -> "attest persona purity"), or its output
  names a cited identifier. A failed, pending, neutral or skipped check, a
  check on another head, and Grug's own check runs never count. Live
  instance (#763): on PR #762 the persona-purity attester printed
  ``OK: evaluate_pull_request is pure`` on the reviewed head while Elder
  claimed its allowlist was stale. The kill records the covering check's
  name as its ``detail``.

- ``asserted_text_added`` (#1975): an ``unsupported-claim`` marking on a
  Python test saying nothing in the diff supports the expected text, while
  EVERY assertion in the anchored test is a string containment check whose
  text the diff adds to a non-test file. An f-string value stands for one
  word. The whole test is read, not the anchored line, because the live
  markings were anchored five lines above the assertion they quoted.

- ``unreviewed_path_claim`` (#2061): an ``unsupported-claim`` marking whose
  basis is a missing hunk or diff for a changed path Elder withheld
  (excluded, oversized or ignored), naming no path Elder did read. The
  hunk is in the PR; Elder never saw it. Live instance (#2059): the body
  described an edit to a single-line JSON file withheld as oversized.

Inconclusive is NOT a kill: a missing file, an unparseable module, a
module-level line, or a suggestion with no code tokens all keep the
finding. The bias is asymmetric on purpose - a false kill silently
hides a real bug, while a false keep costs one judged-and-rejected
comment - so every check must positively CONTRADICT the claim to kill.

Kills are returned with machine-readable reasons; the dispatch logs one
structured row per kill (``code_review_verification_killed``) so the
scoreboard can track verification's precision contribution and,
symmetrically, hunt false kills.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from personas.code_reviewer.diff_parser import added_lines
from personas.code_reviewer.test_paths import is_test_file
from redact import SECRET_PATTERNS

if TYPE_CHECKING:  # import cycle guard: persona imports nothing from here
    from personas.code_reviewer.diff_parser import DiffHunk
    from personas.code_reviewer.persona import Finding


@dataclass(frozen=True, slots=True)
class KilledFinding:
    finding: "Finding"
    # "non_code_file" | "sync_context" | "fix_already_present" |
    # "fix_block_present" | "mitigation_present" | "collection_lockstep" |
    # "return_value_used" | "callee_not_async" | "redaction_artifact" |
    # "covered_by_passing_check" | "quoted_code_absent" |
    # "asserted_text_added" | "unreviewed_path_claim"
    reason: str
    # Free-text evidence for the kill; for covered_by_passing_check, the
    # name of the covering check run (#763). Empty for the other reasons.
    detail: str = ""


@dataclass(frozen=True, slots=True)
class CheckEvidence:
    """One check run on a commit, reduced to what the coverage kill reads.

    `text` is the check's output title, summary and text joined; GitHub
    Actions jobs usually leave it empty, so for them only the name counts.
    """
    name: str
    head_sha: str
    status: str
    conclusion: str
    text: str = ""

    @classmethod
    def from_check_run(cls, run: dict) -> "CheckEvidence":
        output = run.get("output") or {}
        parts = (output.get("title"), output.get("summary"), output.get("text"))
        return cls(
            name=str(run.get("name") or ""),
            head_sha=str(run.get("head_sha") or ""),
            status=str(run.get("status") or "").lower(),
            conclusion=str(run.get("conclusion") or "").lower(),
            text="\n".join(str(p) for p in parts if p),
        )


# Prose file suffixes: findings about EXECUTING these are category errors.
# NOT .txt (workflow review on PR #710): CMakeLists.txt is executable build
# code and requirements.txt is a dependency manifest with real security
# findings - only unambiguous document formats qualify.
_PROSE_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")

# Markers implying the flagged code EXECUTES, matched with word boundaries
# (workflow review on PR #710: substring matching made "grace" hit "race",
# "nullable" hit "null", "out of sync" hit "sync"). The list is trimmed to
# claims that are execution-only by nature: secret/credential "leak"
# findings are deliberately ABSENT because prose files genuinely carry
# leaked secrets - a README token is a real critical, not a category error.
_CODE_EXECUTION_RE = re.compile(
    r"(?<![a-z0-9])(?:injection|event-loop|deadlock|deref|overflow"
    r"|blocking|thread|sleep|xss|sql)(?![a-z0-9])"
)

# Docs-class rule markers: these rules are ABOUT prose (claim drift, stale
# comments, typos, broken links) and legitimately anchor in markdown - they
# are exempt from the prose kill even when their slug or message quotes
# execution vocabulary like "timeout" (FLINT on PR #710: a
# `doc-async-claim-drift` finding must survive on a .md file).
_DOCS_CLASS_MARKERS = (
    "doc", "claim", "typo", "comment", "link", "readme", "changelog",
)

# Rule-slug markers for rules that EXPLICITLY claim async-context
# execution - only these are sync_context-killable. Narrowed (workflow
# review on PR #710): "missing-await" is OUT because an imported coroutine
# callable in an all-sync module is a real coroutine-never-awaited bug;
# bare "blocking" is OUT because thread deadlocks and unbounded blocking
# calls are real bugs in fully synchronous code.
_ASYNC_FAMILY_MARKERS = ("in-async", "event-loop", "asyncio")

# Code-ish tokens inside a suggestion: identifiers glued to call or attr
# syntax. Ordinary prose words never match. Bare-assign tokens (timeout=)
# are deliberately NOT extracted (FLINT on PR #710): truncating
# `timeout=30` to `timeout=` would match an unrelated `timeout=None` and
# false-kill; without a value-aware representation the assign form cannot
# prove the suggested fix is present.
_CODE_TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*\s*\("   # call:  strip(  /  to_thread(
    r"|\.[A-Za-z_][A-Za-z0-9_]*"     # attr:  .strip  /  .casefold
)


# Rule-slug/message markers for claims that an interpolated value reaches a
# sensitive sink unsanitised. Kept deliberately narrow: only families whose
# canonical mitigation is a WRAPPING CALL that is visible on the line.
_INTERPOLATION_INJECTION_MARKERS = (
    "ssrf", "url", "injection", "traversal", "unvalidated", "untrusted",
)

# Canonical sanitizers that neutralise a value being interpolated into a
# URL/path. Only wrapping calls belong here - a flag or a comparison cannot
# be proven correct from one line. `escape` and `shlex.quote` are not here:
# both leave `/` and `..` as they are (#2338).
_SANITIZER_CALLS = (
    "quote", "quote_plus", "urlencode", "urllib.parse.quote", "quote_from_bytes",
)

# The sanitizers whose default leaves `/` unescaped: `quote` and
# `quote_from_bytes` take `safe='/'` unless they are given `safe=''`, so a
# value can still leave its path segment. The name of the call proves
# nothing (#2338).
_SAFE_MUST_BE_EMPTY = ("quote", "urllib.parse.quote", "quote_from_bytes")

# `{...}` interpolation groups inside an f-string. Nested braces are not
# handled on purpose: a nested-brace line is INCONCLUSIVE, and inconclusive
# keeps the finding.
_FSTRING_INTERP_RE = re.compile(r"\{([^{}]+)\}")


def _has_nested_braces(line: str) -> bool:
    """True when a `{...}` on the line holds another `{`: the inner group is
    a format spec, not the value that is interpolated."""
    depth = 0
    for ch in line.replace("{{", "").replace("}}", ""):
        if ch == "{":
            depth += 1
            if depth > 1:
                return True
        elif ch == "}":
            depth -= 1
    return False


def _is_escaping_call(expr: str) -> bool:
    """True when `expr` is exactly one call to a known sanitizer, and, for
    the `quote` family, one given an empty `safe`."""
    try:
        node = ast.parse(expr.strip(), mode="eval").body
    except (SyntaxError, ValueError):
        return False
    if not isinstance(node, ast.Call):
        return False
    name = ast.unparse(node.func)
    if name not in _SANITIZER_CALLS:
        return False
    if name not in _SAFE_MUST_BE_EMPTY:
        return True
    safe = next((kw.value for kw in node.keywords if kw.arg == "safe"), None)
    if safe is None and len(node.args) > 1:
        safe = node.args[1]
    return isinstance(safe, ast.Constant) and safe.value in ("", b"")


def _all_interpolations_sanitized(line: str) -> bool | None:
    """True if EVERY `{...}` on the line is one escaping sanitizer call.

    None (inconclusive -> keep) when the line has no interpolation at all,
    or carries nested braces this cannot reason about. Requiring EVERY
    interpolation to be wrapped is the load-bearing part: one bare
    interpolation is exactly the vulnerability being reported, so a
    partially-sanitized line must NOT be killed. So is reading the whole
    interpolation: `quote(name) or fallback` interpolates `fallback` bare,
    and `quote(name)` keeps `/`.
    """
    if "{" not in line:
        return None
    if _has_nested_braces(line):
        return None
    groups = _FSTRING_INTERP_RE.findall(line)
    if not groups:
        return None  # braces present but not a simple interpolation - unknown
    return all(
        _is_escaping_call(g.split("!")[0].split(":")[0])
        for g in groups
    )


# collection_lockstep (#763). The rule this kill is scoped to: a changed
# signature, return shape or raise with a stale caller.
_CALLER_NOT_UPDATED = "caller-not-updated"

# Collection nouns. The kill needs TWO mentions: the lockstep shape names
# the list that grew AND the list that supposedly must follow it. One
# collection plus its consumer (an enum gained a member that a match does
# not handle) is a different claim and is kept.
_COLLECTION_NOUN_RE = re.compile(
    r"(?<![a-z0-9])(?:allow-?list|allowed list|deny-?list|white-?list"
    r"|registry|list|set|frozenset|tuple|enum|mapping)(?![a-z0-9])"
)

# Lockstep-growth vocabulary: "A grows, so B must also add ...".
_LOCKSTEP_RE = re.compile(
    r"(?<![a-z0-9])(?:grows?|grew|grown|lockstep|in step|must also"
    r"|also (?:add|include|list|name)s?|still (?:names|lists|has|holds)"
    r" only|still only)(?![a-z0-9])"
)

# The rule's REAL shape. Any of these in the message means the claim may be
# about a signature/return/raise change, so the kill never applies.
_SIGNATURE_CLAIM_RE = re.compile(
    r"(?<![a-z0-9])(?:signature|arguments?|args?|parameters?|params?"
    r"|kwargs?|keyword|positional|arity|returns?|returned|returning"
    r"|raises?|raised|raising|exceptions?|throws?|thrown)(?![a-z0-9])"
)

# An anchored line that defines a callable or changes what it raises or
# returns may be the rule's real shape, whatever the message says.
_SIGNATURE_LINE_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|function|func|fn|raise|return|throw)\b"
    r"|\blambda\b|=>"
)


def _kills_as_collection_lockstep(finding: "Finding", source: str) -> bool:
    """A caller-not-updated claim that is really "list A grew, so list B
    must grow" (#763, the PR #762 marking).

    Every condition must hold, so the kill only fires on the lockstep shape:
    the rule is caller-not-updated, the message names two collections and a
    lockstep-growth phrase, the message names no signature/return/raise
    change, and the anchored line (which the rule requires to be the changed
    signature or raise) is none of those either.
    """
    if finding.rule_name != _CALLER_NOT_UPDATED:
        return False
    message = finding.message.lower()
    if _SIGNATURE_CLAIM_RE.search(message):
        return False
    if len(_COLLECTION_NOUN_RE.findall(message)) < 2:
        return False
    if not _LOCKSTEP_RE.search(message):
        return False
    lines = source.splitlines()
    if not 1 <= finding.line <= len(lines):
        return False  # anchor outside the snapshot - inconclusive, keep
    return not _SIGNATURE_LINE_RE.search(lines[finding.line - 1])


# covered_by_passing_check (#763). Paths the message cites, by extension, so
# a prose word with a dot ("e.g.") is never read as a file.
_CITED_PATH_RE = re.compile(
    r"(?<![\w/.-])([\w./-]*\w\.(?:py|pyi|ts|tsx|js|jsx|mjs|go|rs|rb|java|kt"
    r"|cs|c|cc|cpp|h|hpp|sh|lua|sql))(?![\w])"
)
# Identifiers specific enough to name one thing: snake_case or camelCase,
# eight characters or more. "list" or "run" would match any output.
_CITED_SYMBOL_RE = re.compile(
    r"(?<![\w])([A-Za-z_]\w*(?:_[A-Za-z0-9]\w*|[a-z0-9][A-Z]\w*))(?![\w])"
)
_MIN_SYMBOL_CHARS = 8
# A file stem needs two words and ten characters before it can name a
# check: "main.py" or "utils.py" would match half the checks on a PR.
_MIN_STEM_WORDS = 2
_MIN_STEM_CHARS = 10
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# Grug's own check runs judge the PR; they are not CI evidence about it.
_OWN_CHECK_PREFIX = "grug"


def _phrase(text: str) -> str:
    """Lowercase words separated by single spaces, camelCase split."""
    return " ".join(_NON_ALNUM_RE.sub(" ", _CAMEL_RE.sub(" ", text).lower()).split())


def _cited_stems(finding: "Finding") -> tuple[str, ...]:
    paths = [finding.file, *_CITED_PATH_RE.findall(finding.message)]
    stems: list[str] = []
    for path in paths:
        base = path.replace("\\", "/").rsplit("/", 1)[-1]
        stem = _phrase(base.rsplit(".", 1)[0] if "." in base else base)
        if (
            len(stem.split()) >= _MIN_STEM_WORDS
            and len(stem) >= _MIN_STEM_CHARS
            and stem not in stems
        ):
            stems.append(stem)
    return tuple(stems)


def _cited_symbols(finding: "Finding") -> tuple[str, ...]:
    message = _CITED_PATH_RE.sub(" ", finding.message)
    found = [
        s for s in _CITED_SYMBOL_RE.findall(message)
        if len(s) >= _MIN_SYMBOL_CHARS
    ]
    return tuple(dict.fromkeys(found))


def _covering_check(
    finding: "Finding", checks: tuple[CheckEvidence, ...], head_sha: str,
) -> str | None:
    """Name of a check that passed on `head_sha` and covers the finding.

    None (keep) unless every condition holds: the rule is
    caller-not-updated, the check completed with `success` on exactly the
    reviewed head, it is not one of Grug's own checks, and its name or
    output names a cited file stem, or its output names a cited symbol.
    """
    if finding.rule_name != _CALLER_NOT_UPDATED or not head_sha or not checks:
        return None
    stems = _cited_stems(finding)
    symbols = _cited_symbols(finding)
    if not stems and not symbols:
        return None
    for check in checks:
        if check.head_sha != head_sha:
            continue
        if check.status != "completed" or check.conclusion != "success":
            continue
        if check.name.strip().lower().startswith(_OWN_CHECK_PREFIX):
            continue
        haystack = f" {_phrase(check.name + ' ' + check.text)} "
        if any(f" {stem} " in haystack for stem in stems):
            return check.name
        if any(
            re.search(rf"(?<![\w]){re.escape(sym)}(?![\w])", check.text)
            for sym in symbols
        ):
            return check.name
    return None


# return_value_used. The claim family: the result of a call is thrown away.
# Both halves must appear (rule slug or message), so a dead-code marking
# about an unused FUNCTION never reads as a return-value claim.
_DISCARDED_CLAIM_RE = re.compile(
    r"discard|ignor|never (?:read|used|checked)|not (?:read|used|checked)"
    r"|unused[-_ ]return|dead[-_ ]code"
)
_RETURN_SUBJECT_RE = re.compile(r"return(?:ed)?[-_ ]values?|(?<![a-z0-9])results?(?![a-z0-9])")

# The callee the message names, in the three phrasings models use. A
# qualified name (`Foo::bar`, `obj.bar`) and trailing `()` are accepted;
# only the last segment is searched for.
_CALLEE = r"`(?:[A-Za-z_][\w]*(?:::|\.|->))*([A-Za-z_]\w*)(?:\([^`]*\))?`"
_CLAIMED_CALLEE_RES = (
    re.compile(r"return(?:ed)?[-_ ]value of\s+(?:the\s+)?(?:call\s+to\s+)?" + _CALLEE),
    re.compile(_CALLEE + r"(?:'s|\s+call's)\s+return(?:ed)?[-_ ]value"),
    re.compile(r"result of\s+(?:the\s+)?(?:call\s+to\s+)?" + _CALLEE),
)

# Line comments (`//`, `#`) are stripped before call sites are read, so a
# comment naming the callee is neither evidence nor counter-evidence.
_LINE_COMMENT_RE = re.compile(r"//.*$|#.*$")

# The receiver chain right before a call (`obj.`, `self->`, `ns::`), which is
# dropped so the classification reads what precedes the whole expression.
_RECEIVER_RE = re.compile(r"(?:(?:[A-Za-z_]\w*)?(?:::|\.|->))+$")

# What precedes a call whose result is CONSUMED: a condition, assignment,
# comparison, return, boolean operand, argument, subscript or ternary arm.
_CONSUMED_PUNCT = ("=", "(", ",", "[", "!", "?", "&&", "||", "+", "-", "<<")
_CONSUMED_WORDS = frozenset({
    "return", "not", "and", "or", "if", "elif", "while", "assert", "yield",
    "in", "is",
})

# What precedes a BARE statement call: nothing, a block or statement
# boundary, or an explicit discard (`(void)`, `_ =`, `else`, `do`, and
# Go's `go`/`defer`, which drop the result).
_BARE_PUNCT = ("{", "}", ";")
_BARE_WORDS = frozenset({"else", "do", "go", "defer"})
_EXPLICIT_DISCARD_RE = re.compile(r"\(\s*void\s*\)$|(?<![\w.])_\s*=$")

# A trailing identifier that is not a keyword above is a type or a
# definition keyword (`bool X(`, `def X(`, `static int X(`): a declaration,
# which says nothing about callers.
_TRAILING_WORD_RE = re.compile(r"([A-Za-z_]\w*)$")


def _claimed_discarded_callee(finding: "Finding") -> str | None:
    """The callee a "return value discarded" claim names, or None when the
    finding is not that claim or names no callee."""
    text = f"{finding.rule_name} {finding.message}".lower()
    if not (_DISCARDED_CLAIM_RE.search(text) and _RETURN_SUBJECT_RE.search(text)):
        return None
    for pattern in _CLAIMED_CALLEE_RES:
        m = pattern.search(finding.message)
        if m:
            return m.group(1)
    return None


def _call_site_kind(prefix: str) -> str:
    """Classify a call by the text before it on its line: "consumed",
    "bare", "definition", or "unknown" (inconclusive)."""
    head = _RECEIVER_RE.sub("", prefix).rstrip()
    for awaiting in ("co_await", "await"):
        if head.endswith(awaiting) and not head[: -len(awaiting)][-1:].isalnum():
            head = head[: -len(awaiting)].rstrip()
    if not head or head.endswith(_BARE_PUNCT) or _EXPLICIT_DISCARD_RE.search(head):
        return "bare"
    if head.endswith(_CONSUMED_PUNCT):
        return "consumed"
    word = _TRAILING_WORD_RE.search(head)
    if word:
        name = word.group(1)
        if name in _CONSUMED_WORDS:
            return "consumed"
        if name in _BARE_WORDS:
            return "bare"
        return "definition"
    return "unknown"


def _kills_as_return_value_used(
    finding: "Finding", contents: dict[str, str],
) -> bool:
    """A "return value is discarded" claim whose callee is consumed at every
    call site in the fetched files (mod-overseer PR 1083).

    Kills only when at least one site consumes the result and no site is a
    bare statement or unreadable: one bare call proves the claim may be
    right, and an unknown shape (a call inside a string, after a `:`, on a
    continuation line) is no evidence either way.
    """
    callee = _claimed_discarded_callee(finding)
    if callee is None:
        return False
    call_re = re.compile(rf"(?<![\w$]){re.escape(callee)}\s*\(")
    consumed = 0
    for text in contents.values():
        if callee not in text:
            continue
        for raw in text.splitlines():
            line = _LINE_COMMENT_RE.sub("", raw)
            for m in call_re.finditer(line):
                kind = _call_site_kind(line[: m.start()])
                if kind in ("bare", "unknown"):
                    return False
                if kind == "consumed":
                    consumed += 1
    return consumed > 0


# callee_not_async. The claim family: a call's coroutine is never awaited.
_MISSING_AWAIT_RE = re.compile(
    r"missing[-_ ]await|(?:not|never)[-_ ]awaited|un-?awaited"
    r"|without (?:an? )?`?await|must be awaited|needs? to be awaited"
    r"|forgot(?:ten)? to await"
)

# The callees a missing-await message names: the identifier right before
# the first `(` in each backticked span (`a._probe(a.paths[0])` -> _probe).
_BACKTICK_SPAN_RE = re.compile(r"`([^`]+)`")
_SPAN_CALL_RE = re.compile(r"([A-Za-z_]\w*)\s*\(")

# Return annotations and returned calls that make a plain def hand back an
# awaitable anyway; such a callee still needs its `await`.
_AWAITABLE_HINT_RE = re.compile(r"Awaitable|Coroutine|Future|Task|AsyncIterator|AsyncGenerator")
_AWAITABLE_FACTORIES = frozenset({
    "create_task", "ensure_future", "gather", "wait_for", "run_in_executor",
    "to_thread", "run_coroutine_threadsafe", "sleep", "shield",
})


def _claimed_async_callees(finding: "Finding") -> tuple[str, ...]:
    """The callees a missing-await claim names, or () when the finding is
    not that claim or names no call."""
    if not _MISSING_AWAIT_RE.search(f"{finding.rule_name} {finding.message}".lower()):
        return ()
    names: list[str] = []
    for span in _BACKTICK_SPAN_RE.findall(finding.message):
        m = _SPAN_CALL_RE.search(span)
        if m and m.group(1) != "await" and m.group(1) not in names:
            names.append(m.group(1))
    return tuple(names)


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return None


def _returns_awaitable(fn: ast.FunctionDef, async_names: set[str]) -> bool:
    """A plain def that can still hand back an awaitable: an awaitable
    return annotation, an async-ish decorator, or a returned call to an
    async def or a known awaitable factory."""
    if fn.returns is not None and _AWAITABLE_HINT_RE.search(ast.unparse(fn.returns)):
        return True
    if any("async" in ast.unparse(d).lower() for d in fn.decorator_list):
        return True
    for node in ast.walk(fn):
        if isinstance(node, ast.Return) and node.value is not None:
            name = _call_name(node.value)
            if name in async_names or name in _AWAITABLE_FACTORIES:
                return True
    return False


def _is_rebound(tree: ast.Module, name: str) -> bool:
    """`name` is assigned anywhere (`x._probe = AsyncMock()`): whatever it
    is bound to may be awaitable, so the def alone proves nothing."""
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for t in targets:
            for sub in ast.walk(t):
                if (isinstance(sub, ast.Name) and sub.id == name) or (
                    isinstance(sub, ast.Attribute) and sub.attr == name
                ):
                    return True
    return False


def _kills_as_callee_not_async(
    finding: "Finding", contents: dict[str, str],
) -> bool:
    """A missing-await claim whose every named callee is provably sync.

    Kills only when each callee has at least one plain ``def`` in the
    fetched Python files and no ``async def`` of that name, no definition
    that may return an awaitable, and no rebinding anywhere. A callee in
    none of the fetched files, or any unparseable file that mentions it,
    is inconclusive and keeps the finding.
    """
    if not finding.file.endswith((".py", ".pyi")):
        return False
    callees = _claimed_async_callees(finding)
    if not callees:
        return False
    trees = _parsed_python(contents, callees)
    if trees is None:
        return False
    async_names = {
        n.name for t in trees for n in ast.walk(t)
        if isinstance(n, ast.AsyncFunctionDef)
    }
    return all(_is_plain_sync_callee(c, trees, async_names) for c in callees)


def _parsed_python(
    contents: dict[str, str], callees: tuple[str, ...],
) -> list[ast.Module] | None:
    """Every fetched Python file, parsed. None (inconclusive) when a file
    that mentions a callee does not parse."""
    trees: list[ast.Module] = []
    for path, text in contents.items():
        if not path.endswith((".py", ".pyi")):
            continue
        try:
            trees.append(ast.parse(text))
        except (SyntaxError, ValueError):
            if any(c in text for c in callees):
                return None
    return trees


def _is_plain_sync_callee(
    callee: str, trees: list[ast.Module], async_names: set[str],
) -> bool:
    """`callee` has a plain def, no async def, no def that may return an
    awaitable, and no rebinding in the fetched files."""
    if callee in async_names:
        return False
    defs = [
        n for t in trees for n in ast.walk(t)
        if isinstance(n, ast.FunctionDef) and n.name == callee
    ]
    if not defs or any(_returns_awaitable(d, async_names) for d in defs):
        return False
    return not any(_is_rebound(t, callee) for t in trees)


# redaction_artifact. Grug's own placeholders, and the one pattern whose
# false positives on plain code produce them. Every other pattern matches a
# real token format, so a placeholder of any other kind is never an
# artifact.
_PLACEHOLDER_RE = re.compile(r"\[REDACTED:([a-z0-9-]+)\]")
_ARTIFACT_KIND = "env-secret"
_ENV_SECRET_RE = next(
    (p for p, repl in SECRET_PATTERNS if f"[REDACTED:{_ARTIFACT_KIND}]" in repl),
    None,
)

# Secret-class claims always keep: a placeholder in a leak finding may be
# hiding exactly the secret the finding is about. Checked with the
# placeholders stripped, since the label itself says "secret".
_SECRET_CLASS_RE = re.compile(
    r"secret|credential|token|leak|passw|hard-?coded|exposed"
)


def _code_names(tree: ast.Module) -> set[str]:
    """Every identifier the module uses as code: names, attributes,
    parameters and definitions. String contents never land here."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
        elif isinstance(node, ast.arg):
            out.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
    return out


def _kills_as_redaction_artifact(finding: "Finding", source: str) -> bool:
    """A non-secret claim built on the ``env-secret`` placeholder our own
    input redaction put over plain code.

    Every condition must hold: the anchor is Python; the message cites only
    ``env-secret`` placeholders; the claim is not secret-class; the raw head
    text within 2 lines of the anchor carries no placeholder of its own; and
    the redaction pattern re-matches there with every hidden value an
    unquoted identifier the module uses as code. A quoted literal, or a
    ``key=value`` inside a string, is a real secret and keeps the finding.
    """
    if _ENV_SECRET_RE is None or not finding.file.endswith((".py", ".pyi")):
        return False
    kinds = _PLACEHOLDER_RE.findall(finding.message)
    if not kinds or any(k != _ARTIFACT_KIND for k in kinds):
        return False
    claim = _PLACEHOLDER_RE.sub(" ", f"{finding.rule_name} {finding.message}").lower()
    if _SECRET_CLASS_RE.search(claim):
        return False
    window = _anchor_window(source, finding.line, radius=2)
    if "[REDACTED" in window:
        return False
    matches = list(_ENV_SECRET_RE.finditer(window))
    if not matches:
        return False
    try:
        names = _code_names(ast.parse(source))
    except (SyntaxError, ValueError):
        return False
    for m in matches:
        value = m.group(0)[len(m.group(1)):]
        if not re.fullmatch(r"[A-Za-z_]\w*", value) or value not in names:
            return False
    return True


# Quoted-code-absent kill (#1957). Elder posted a critical secret-in-log
# marking whose message quoted `subprocess.run` and `f'key={key}'` while the
# anchored file held neither. A backticked span counts as quoted CODE only
# when it has code shape: a call, a string or f-string, an assignment, braces
# or brackets, or a dotted name. A bare word, a path or a file name is not
# evidence either way, so a finding quoting only those is kept.
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_CODE_SHAPE_RE = re.compile(r"""[()=\[\]{}'"]|[A-Za-z_]\w*\.[A-Za-z_]\w*""")
# Removal or absence language: the quote may be code the diff took out, code
# the finding says is missing, or a suggested fix, all of which the head file
# rightly lacks, so such a finding is inconclusive and kept.
_REMOVAL_RE = re.compile(
    r"\b(?:remov|delet|drop|no longer|used to|previous|former|was |missing|never|"
    r"without|lacks?|should|instead|add )",
    re.IGNORECASE,
)
# The kill is scoped to claims that some dangerous code IS at the anchor (the
# #1957 class: a secret echoed, an injection, TLS turned off). Measured on 366
# Elder comments across seven repos, an unscoped kill dropped real findings
# that quote code in another file or a ruff message's own prose.
_PRESENCE_CLAIM_RE = re.compile(
    r"secret|credential|token|password|injection|tls|certificate|deseriali[sz]|"
    r"\beval\b|\bexec\b|ssrf|traversal",
    re.IGNORECASE,
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PATHISH_RE = re.compile(r"^[\w./-]+\.(?:py|pyi|js|ts|tsx|go|rs|ya?ml|json|toml|md|sh|txt|cfg|ini)(?::\d+)?$")


def _quoted_code_spans(message: str) -> tuple[str, ...]:
    """The code-shaped backticked spans of a finding's message."""
    spans = []
    # Pair every backtick first, then filter by length: a length-bounded
    # pattern skips a short span such as `why` and pairs its closing
    # backtick with the next opening one, capturing the prose between (#2068).
    for span in _CODE_SPAN_RE.findall(message):
        span = span.strip()
        if not 4 <= len(span) <= 200:
            continue
        # Elder reads the redacted diff, so a placeholder span is not in the
        # raw head by construction: no evidence either way.
        if "/" in span or "[REDACTED" in span or _PATHISH_RE.match(span):
            continue
        if _CODE_SHAPE_RE.search(span):
            spans.append(span)
    return tuple(spans)


def _kills_as_quoted_code_absent(finding: "Finding", source: str) -> bool:
    """A claim about code the anchored file does not contain (#1957).

    Kills only when the message quotes at least one code-shaped span and EVERY
    such span names an identifier the anchored head file never uses. One span
    whose identifiers all appear keeps the finding, so a paraphrase beside a
    real quote never drops a real finding. Scoped to presence-claim security
    rules (_PRESENCE_CLAIM_RE), where the claim is that the quoted code is at
    the anchor. Prose files are out of
    scope (their quotes describe code elsewhere), and so is a message about
    removed code, whose quote the head file rightly lacks.
    """
    if _is_prose_file(finding.file) or _REMOVAL_RE.search(finding.message):
        return False
    if not _PRESENCE_CLAIM_RE.search(finding.rule_name):
        return False
    spans = _quoted_code_spans(finding.message)
    if not spans:
        return False
    # Elder abbreviates and paraphrases (`zip()` for `zip(a, b)`,
    # `peerTXT(...)` for the full call), so a span counts as present when
    # every identifier in it appears as a word of the file; only a span naming
    # something the file never mentions is evidence of a fabricated quote.
    words = set(_IDENT_RE.findall(source))
    for span in spans:
        idents = _IDENT_RE.findall(span)
        if not idents or all(name in words for name in idents):
            return False
    return True


# The marking must deny that anything backs the expected text; an
# unsupported-claim about something else in the same test is left alone.
_NO_SUPPORT_RE = re.compile(
    r"\bnothing\b[^.]{0,80}\b(?:produces?|supports?|contains?)\b"
    r"|\bnever (?:claims|says|contains)\b",
    re.IGNORECASE,
)
# Fixed characters an asserted string needs before finding it means anything.
_MIN_ASSERTED_CHARS = 8


def _asserted_pattern(node: ast.expr) -> re.Pattern[str] | None:
    """The text a containment assertion expects, as a pattern, or None.

    A plain interpolation in an f-string stands for one word; a conversion or
    format spec makes the value unknowable here."""
    parts = node.values if isinstance(node, ast.JoinedStr) else [node]
    pattern: list[str] = []
    fixed = 0
    for part in parts:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            pattern.append(re.escape(part.value))
            fixed += len(part.value.strip())
        elif (
            isinstance(part, ast.FormattedValue)
            and part.conversion == -1
            and part.format_spec is None
        ):
            pattern.append(r"[\w.-]+")
        else:
            return None
    if fixed < _MIN_ASSERTED_CHARS:
        return None
    return re.compile("".join(pattern))


def _asserted_patterns(source: str, line: int) -> tuple[re.Pattern[str], ...]:
    """The expected texts of the test function holding `line`.

    Empty unless every assertion in that function is a readable positive
    containment check (``assertIn(text, x)`` / ``assert text in x``): any
    other assertion could be the one the marking is about."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ()
    chain = _function_chain(tree, line)
    if not chain or not chain[-1].name.startswith("test"):
        return ()
    needles: list[ast.expr] = []
    for node in ast.walk(chain[-1]):
        if isinstance(node, ast.Assert):
            test = node.test
            if not (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.In)
            ):
                return ()
            needles.append(test.left)
        elif isinstance(node, ast.Call):
            name = _call_name(node) or ""
            if name == "assertIn" and node.args:
                needles.append(node.args[0])
            elif name.startswith(("assert", "fail")):
                return ()
    patterns = [_asserted_pattern(n) for n in needles]
    if any(p is None for p in patterns):
        return ()
    return tuple(p for p in patterns if p is not None)


def _kills_as_asserted_text_added(
    finding: "Finding", source: str, hunks: tuple["DiffHunk", ...],
) -> bool:
    """An unsupported test expectation the diff itself supplies (#1975).

    Text added only to test files is no support: a test cannot vouch for a
    test."""
    if (
        finding.rule_name != "unsupported-claim"
        or not finding.file.endswith(".py")
        or not is_test_file(finding.file)
        or not _NO_SUPPORT_RE.search(finding.message)
    ):
        return False
    patterns = _asserted_patterns(source, finding.line)
    if not patterns:
        return False
    added = [
        text
        for hunk in hunks
        if not is_test_file(hunk.file_path)
        for _, text in added_lines(hunk)
    ]
    return all(any(p.search(text) for text in added) for p in patterns)


# A message resting on a missing hunk or diff: "no hunk for X", "X is not in
# the diff", "nothing in the diff changes X", "no change to X appears".
_MISSING_HUNK_RE = re.compile(
    r"\bno\s+(?:matching\s+|corresponding\s+|visible\s+)?"
    r"(?:hunks?|diff|changes?|modifications?|edits?)\b"
    r"|\b(?:not|never)\s+(?:present\s+|shown\s+|visible\s+|found\s+)?"
    r"(?:in|within|from)\s+(?:the\s+|this\s+)?(?:diff|patch|changes|changeset)\b"
    r"|\bnothing\s+in\s+(?:the\s+|this\s+)?(?:diff|patch)\b"
    r"|\b(?:absent|missing)\s+from\s+(?:the\s+|this\s+)?(?:diff|patch)\b"
    r"|\bdiff\s+(?:does\s+not|doesn't|never)\s+(?:show|touch|change|include|contain)\b",
    re.IGNORECASE,
)


def _names_path(message: str, path: str) -> bool:
    """True when `message` names `path`, by its full path or by its file name.

    A match must stand alone: not glued to more path or word characters, so
    ``x.json.bak`` and ``other_x.json`` are not ``x.json``."""
    lowered = message.lower()
    full = path.lower()
    for needle in {full, full.rsplit("/", 1)[-1]}:
        if not needle:
            continue
        pattern = r"(?<![\w./-])" + re.escape(needle) + r"(?![\w-]|\.\w|/)"
        if re.search(pattern, lowered):
            return True
    return False


def _kills_as_unreviewed_path_claim(
    finding: "Finding", hunks: tuple["DiffHunk", ...], unreviewed_paths: tuple[str, ...],
) -> str | None:
    """The withheld path a missing-hunk claim is about (#2061), or None.

    Elder never read a withheld path, so "no hunk for it" says nothing about
    the PR. Fires only when the rule is `unsupported-claim`, the message
    states a missing hunk or diff, and it is about a withheld path: it names
    one, or the finding is anchored in one. A message that also names a path
    Elder did read keeps the finding, since the claim may be about that path.
    """
    if finding.rule_name != "unsupported-claim" or not unreviewed_paths:
        return None
    if not _MISSING_HUNK_RE.search(finding.message):
        return None
    reviewed = {h.file_path for h in hunks} - set(unreviewed_paths)
    if any(_names_path(finding.message, p) for p in reviewed):
        return None
    for path in unreviewed_paths:
        if finding.file == path or _names_path(finding.message, path):
            return path
    return None


def _is_prose_file(path: str) -> bool:
    return path.lower().endswith(_PROSE_SUFFIXES)


def _rule_matches(rule_name: str, markers: tuple[str, ...]) -> bool:
    slug = rule_name.lower()
    return any(m in slug for m in markers)


def _enclosing_chain_is_sync(source: str, line: int) -> bool | None:
    """True if `line` sits inside function defs and NONE of the enclosing
    chain is async. None = inconclusive (unparseable, or module level)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    chain: list[ast.AST] = []

    def walk(node: ast.AST, stack: list[ast.AST]) -> None:
        nonlocal chain
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = child.lineno
                end = getattr(child, "end_lineno", start)
                if start <= line <= end:
                    candidate = stack + [child]
                    # innermost wins: deeper chain replaces shallower
                    if len(candidate) > len(chain):
                        chain = candidate
                    walk(child, candidate)
                    continue
            walk(child, stack)

    walk(tree, [])
    if not chain:
        return None
    return not any(isinstance(n, ast.AsyncFunctionDef) for n in chain)


def _indent(line: str) -> int:
    line = line.expandtabs()
    return len(line) - len(line.lstrip())


def _same_lines(want: list[str], have: list[str]) -> bool:
    """The same code lines, spacing between words aside.

    Indentation counts where the suggestion shows any: moving a line out of
    a loop changes nothing else. A first line quoted without its indentation
    is taken as trimmed."""
    if not want or [" ".join(w.split()) for w in want] != [" ".join(h.split()) for h in have]:
        return False
    shifts = {_indent(h) - _indent(w) for w, h in zip(want[1:], have[1:], strict=True)}
    if _indent(want[0]):
        shifts.add(_indent(have[0]) - _indent(want[0]))
    return len(shifts) <= 1 and (len(want) > 1 or shifts <= {0})


# "apply .strip() to the raw value": a suggestion in words that asks for one
# call and nothing else.
_ASKED_CALL_RE = re.compile(
    r"(?:apply|add|call|use)\s+`?(\.[A-Za-z_]\w*\([^()]*\))`?"
    r"(?:\s+(?:to|on)\s+([A-Za-z ]+))?\.?",
    re.IGNORECASE,
)
# Words that make the target more than the one value on the line.
_MORE_THAN_ONE_VALUE = frozenset({
    "and", "or", "not", "both", "each", "every", "all", "before", "after",
    "other", "instead", "first", "then",
})


def _asked_call_is_applied(suggestion: str, line: str) -> bool:
    """The one call the suggestion asks for is the last thing the line does
    to the value it returns or assigns. A target the line itself names keeps
    the finding: the call may sit on another value."""
    asked = _ASKED_CALL_RE.fullmatch(suggestion.strip())
    if asked is None:
        return False
    target = set((asked.group(2) or "").split())
    if target & set(_IDENT_RE.findall(line)) or {t.lower() for t in target} & _MORE_THAN_ONE_VALUE:
        return False
    try:
        statement = ast.parse(line.strip()).body[0]
        call = ast.unparse(ast.parse(f"x{asked.group(1)}"))[1:]
    except (SyntaxError, ValueError, IndexError):
        return False
    value = getattr(statement, "value", None)
    return (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
        and ast.unparse(value) == ast.unparse(value.func.value) + call
    )


def _kills_as_fix_already_present(finding: "Finding", source: str) -> bool:
    """The suggested code itself already stands on the anchored line (#2338).

    Reads the anchored line only (FLINT on PR #710): a neighbouring
    ``.strip()`` proves nothing about the flagged line."""
    suggestion = finding.suggestion or ""
    line = _anchor_window(source, finding.line, radius=0)
    tokens = _suggestion_tokens(suggestion)
    if not tokens or not all(t in line for t in tokens):
        return False
    want = [row for row in suggestion.splitlines() if row.strip()]
    return _same_lines(want, [line]) or _asked_call_is_applied(suggestion, line)


def _suggestion_tokens(suggestion: str) -> tuple[str, ...]:
    return tuple({m.group(0).strip() for m in _CODE_TOKEN_RE.finditer(suggestion)})


def _module_has_async(source: str) -> bool:
    """True if the module contains ANY async construct. Cheap text probe
    first; ast confirms (a comment mentioning 'async' must not count)."""
    if "async" not in source and "await" not in source:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True  # unparseable + async-ish text: treat as async-capable
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            return True
    return False


def _anchor_window(source: str, line: int, radius: int = 2) -> str:
    lines = source.splitlines()
    lo = max(0, line - 1 - radius)
    hi = min(len(lines), line + radius)
    return "\n".join(lines[lo:hi])


# A suggested block must be at least this many non-blank lines before its
# presence can prove anything: a one- or two-line match ("try:",
# "finally:") is ordinary structure, not evidence.
_MIN_FIX_BLOCK_LINES = 3


def _nonblank(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _enclosing_def_span(source: str, line: int) -> tuple[int, int] | None:
    """(first, last) line of the innermost function containing `line`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    best: tuple[int, int] | None = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = node.end_lineno or node.lineno
        if node.lineno <= line <= end and (best is None or node.lineno >= best[0]):
            best = (node.lineno, end)
    return best


def _kills_as_fix_block_present(finding: "Finding", source: str) -> bool:
    """The model's whole multi-line suggested block already sits, verbatim
    apart from spacing and with the same nesting, inside the function it flagged - applying the "fix"
    changes nothing, so the claimed defect contradicts the code.

    Complements `fix_already_present`, which is anchor-line-only and so
    cannot see a block the model anchored a few lines away from. Live
    instance 2026-09-22: a function's docstring was flagged as a resource
    leak, with the six-line `conn = _connect()` / `try` /
    `finally: conn.close()` block that already followed it five lines
    later proposed as the fix. Python only, and only inside the anchor's own function, so an
    identical block elsewhere in the module can never prove this claim.
    """
    if not finding.suggestion or not finding.file.endswith(".py"):
        return False
    want = _nonblank(finding.suggestion)
    if len(want) < _MIN_FIX_BLOCK_LINES:
        return False
    span = _enclosing_def_span(source, finding.line)
    if span is None:
        return False
    body = _nonblank("\n".join(source.splitlines()[span[0] - 1:span[1]]))
    width = len(want)
    return any(_same_lines(want, body[i:i + width]) for i in range(len(body) - width + 1))


def _kills_as_non_code_file(finding: "Finding") -> bool:
    """Execution-class claim anchored in a document format. Docs-class rules
    are exempt FIRST - they legitimately anchor in markdown even when their
    text quotes execution vocabulary (FLINT on PR #710). The execution claim
    may live in the slug OR the message (the PR #706 instance was rule
    `unvalidated-external-input` with "command injection" only in the
    message). Evidence is the PATH itself, so no source is needed.
    """
    if not _is_prose_file(finding.file):
        return False
    if _rule_matches(finding.rule_name, _DOCS_CLASS_MARKERS):
        return False
    return bool(
        _CODE_EXECUTION_RE.search(finding.rule_name.lower())
        or _CODE_EXECUTION_RE.search(finding.message.lower())
    )


def _kills_as_sync_context(finding: "Finding", source: str) -> bool:
    """Async-context claim on a line that nothing in-file can put on a loop.

    Tightened per FLINT on PR #710: a lexically sync def could still block a
    loop if an async caller invokes it directly, so the kill ALSO requires the
    module to contain zero async constructs. Cross-file async callers of an
    all-sync module remain a residual risk, accepted under the
    inconclusive-keeps bias and monitored via the false-kill scoreboard.
    """
    if _is_prose_file(finding.file):
        return False
    if not _rule_matches(finding.rule_name, _ASYNC_FAMILY_MARKERS):
        return False
    return (
        _enclosing_chain_is_sync(source, finding.line) is True
        and not _module_has_async(source)
    )


def _kills_as_mitigation_present(finding: "Finding", source: str) -> bool:
    """Interpolation-injection claim on a line where EVERY interpolation is
    exactly one canonical sanitizer call that escapes `/` - the mitigation is
    present in a different form than the suggestion named, which is why
    `fix_already_present` cannot see it (PR #766's three ssrf markings).

    The RULE must be of that family (#2338). A message that only mentions a
    URL can be about a missing timeout or a wrong path on the same line.
    """
    if _is_prose_file(finding.file):
        return False
    if not _rule_matches(finding.rule_name, _INTERPOLATION_INJECTION_MARKERS):
        return False
    window = _anchor_window(source, finding.line, radius=0)
    return _all_interpolations_sanitized(window) is True


def _verify_one(
    finding: "Finding", contents: dict[str, str],
    hunks: tuple["DiffHunk", ...] = (),
    unreviewed_paths: tuple[str, ...] = (),
) -> str | None:
    """Return a kill reason, or None to keep."""
    # Withheld-path kill (#2061). Needs no file source: the claim is about a
    # path Elder never read, and the evidence is the coverage list itself.
    if _kills_as_unreviewed_path_claim(finding, hunks, unreviewed_paths):
        return "unreviewed_path_claim"

    source = contents.get(finding.file)

    # Prose kill. Docs-class rules (claim drift, typos, stale comments) are
    # exempt FIRST - they legitimately anchor in markdown even when their
    # text quotes execution vocabulary (FLINT on PR #710). For the
    # rest, the execution claim may live in the slug OR the prose (the PR
    # #706 instance was rule `unvalidated-external-input` with "command
    # injection" only in the message) - check both. The evidence here is
    # the PATH itself (present by construction), so this check does not
    # need `source`.
    if _kills_as_non_code_file(finding):
        return "non_code_file"

    if source is None:
        return None  # no evidence either way - keep

    # Sync-context kill, tightened per FLINT on PR #710: a lexically
    # sync def could still block a loop if an async caller invokes it
    # directly, so the kill additionally requires the MODULE to contain no
    # async code at all - then nothing in-file can put the flagged line on
    # an event loop. Cross-file async callers of a module with zero async
    # remain a residual risk, accepted under the inconclusive-keeps bias
    # and monitored via the false-kill scoreboard.
    if _kills_as_sync_context(finding, source):
        return "sync_context"

    # The two fix-present checks never drop a high or critical finding on
    # their own (#2338): it goes on to the refute gate.
    if finding.suggestion and finding.severity not in _BLOCKING:
        if _kills_as_fix_already_present(finding, source):
            return "fix_already_present"
        if _kills_as_fix_block_present(finding, source):
            return "fix_block_present"

    # Mitigation-present kill. Same anchor-line-only discipline as
    # fix_already_present (radius 0), and the same asymmetric bias: only a
    # line where EVERY interpolation is wrapped can contradict the claim.
    if _kills_as_mitigation_present(finding, source):
        return "mitigation_present"

    # Return-value-used kill (mod-overseer PR 1083): "the result is
    # discarded" while every fetched call site reads it. Takes the whole
    # contents dict, since callers usually live outside the anchored file.
    if not _is_prose_file(finding.file) and _kills_as_return_value_used(
        finding, contents,
    ):
        return "return_value_used"

    # Callee-not-async kill: "this call is never awaited" while every named
    # callee is a plain def in the fetched files. Takes the whole contents
    # dict, since the definition usually lives outside the anchored file.
    if _kills_as_callee_not_async(finding, contents):
        return "callee_not_async"

    # Redaction-artifact kill: the claim reads Grug's own env-secret
    # placeholder as code, where the raw head file has a plain name.
    if _kills_as_redaction_artifact(finding, source):
        return "redaction_artifact"

    # Collection-lockstep kill (#763): "registry grew, so the allowlist must
    # grow" is not a stale caller. Needs the source so the anchored line can
    # be checked for a real signature/raise/return change.
    if _kills_as_collection_lockstep(finding, source):
        return "collection_lockstep"

    # Quoted-code-absent kill (#1957): every code span the message quotes is
    # missing from the anchored file, so the claim is about code that is not
    # there. Last, so a more specific kill reason wins when both apply.
    if _kills_as_quoted_code_absent(finding, source):
        return "quoted_code_absent"

    if _kills_as_asserted_text_added(finding, source, hunks):
        return "asserted_text_added"

    return None


def verify_findings(
    findings: tuple["Finding", ...], file_contents: dict[str, str],
    *, checks: tuple[CheckEvidence, ...] = (), head_sha: str = "",
    hunks: tuple["DiffHunk", ...] = (),
    unreviewed_paths: tuple[str, ...] = (),
) -> tuple[tuple["Finding", ...], tuple[KilledFinding, ...]]:
    """Partition findings into (kept, killed-with-reasons). Order-preserving.

    `checks` are the PR's check runs and `head_sha` the reviewed head; with
    either empty the covered_by_passing_check kill never fires. `hunks` is
    the reviewed diff; without it the asserted_text_added kill never fires.
    `unreviewed_paths` are the changed paths withheld from review; without
    them the unreviewed_path_claim kill never fires.

    Never raises on malformed inputs: any per-finding verification error
    keeps the finding (inconclusive-keeps bias, documented above).
    """
    kept: list["Finding"] = []
    killed: list[KilledFinding] = []
    for f in findings:
        detail = ""
        try:
            reason = _verify_one(f, file_contents, hunks, unreviewed_paths)
            if reason == "unreviewed_path_claim":
                detail = _kills_as_unreviewed_path_claim(f, hunks, unreviewed_paths) or ""
            if reason is None:
                covering = _covering_check(f, checks, head_sha)
                if covering is not None:
                    reason, detail = "covered_by_passing_check", covering
        except Exception:  # noqa: BLE001 - verification must never abort a review
            reason = None
        if reason is None:
            kept.append(f)
        else:
            killed.append(KilledFinding(finding=f, reason=reason, detail=detail))
    return tuple(kept), tuple(killed)


# --- bound-name downgrade (#1227) -----------------------------------------
#
# Live instance 2026-10-17: three blocking markings on one pull request
# claimed NameErrors for `now` and `authors`, both parameters of the
# enclosing method whose signature sat ~40 lines above the hunk. This is a
# DOWNGRADE, not a kill: the claim is contradicted by the post-change file,
# but a name being bound does not prove every neighbouring claim wrong, so
# the finding still publishes - as a non-blocking note that cannot stop a
# correct merge. Same asymmetric bias as the kills above: anything
# inconclusive (no source, unparseable, no extractable name, any named
# identifier not provably bound) keeps the finding exactly as it was.


@dataclass(frozen=True, slots=True)
class DowngradedFinding:
    finding: "Finding"  # the finding as the model produced it
    names: tuple[str, ...]  # the claimed-undefined names, all proven bound


# "is not defined" class: NameError, undefined/unbound/unresolved name.
_NOT_DEFINED_RE = re.compile(
    r"nameerror|not\s+defined|undefined|unbound|unresolved\s+(?:name|reference)"
    r"|undeclared",
    re.IGNORECASE,
)

# Bare identifiers quoted in the message: `now`, 'now', "now".
_QUOTED_NAME_RE = re.compile(r"[`'\"]([A-Za-z_][A-Za-z0-9_]*)[`'\"]")

# The note appended to a downgraded marking so a reader sees why it no
# longer blocks.
_DOWNGRADE_NOTE = (
    " [Downgraded to a note: {names} bound in an enclosing scope of the "
    "post-change file.]"
)

_DOWNGRADED_SEVERITY = "low"
_BLOCKING = ("high", "critical")


def _is_not_defined_claim(finding: "Finding") -> bool:
    return bool(
        _NOT_DEFINED_RE.search(finding.rule_name)
        or _NOT_DEFINED_RE.search(finding.message)
    )


def _claimed_names(message: str) -> tuple[str, ...]:
    seen: list[str] = []
    for name in _QUOTED_NAME_RE.findall(message):
        if name not in seen and name != "NameError":
            seen.append(name)
    return tuple(seen)


def _target_names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _import_names(node: ast.AST) -> set[str]:
    return {
        (a.asname or a.name).split(".")[0]
        for a in node.names  # type: ignore[attr-defined]
        if a.name != "*"
    }


def _with_names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for item in node.items:  # type: ignore[attr-defined]
        if item.optional_vars is not None:
            out |= _target_names(item.optional_vars)
    return out


def _assign_names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for t in node.targets:  # type: ignore[attr-defined]
        out |= _target_names(t)
    return out


# Node type -> the names that node binds at its OWN scope level. An
# annotation without a value (`x: int`) binds nothing.
_BINDERS = {
    ast.Import: _import_names,
    ast.ImportFrom: _import_names,
    ast.Assign: _assign_names,
    ast.AugAssign: lambda n: _target_names(n.target),
    ast.AnnAssign: lambda n: _target_names(n.target) if n.value is not None else set(),
    ast.For: lambda n: _target_names(n.target),
    ast.AsyncFor: lambda n: _target_names(n.target),
    ast.NamedExpr: lambda n: _target_names(n.target),
    ast.With: _with_names,
    ast.AsyncWith: _with_names,
    ast.Global: lambda n: set(n.names),
    ast.Nonlocal: lambda n: set(n.names),
    ast.FunctionDef: lambda n: {n.name},
    ast.AsyncFunctionDef: lambda n: {n.name},
    ast.ClassDef: lambda n: {n.name},
}

# Nodes whose bodies are a different scope: their own name binds, their
# contents do not.
_NEW_SCOPE_NODES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)


def _is_type_checking_test(test: ast.expr) -> bool:
    """`TYPE_CHECKING` or `<module>.TYPE_CHECKING`: a block that never runs."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _bindings_in(stmts: list[ast.stmt], before_line: int | None) -> set[str]:
    """Names bound by `stmts` at their own scope level (not descending into
    nested functions/classes/lambdas/comprehensions). With `before_line`,
    only bindings that START before that line count - a local assigned
    after its use is a real unbound-local bug, not a false marking.

    Two bindings never exist at runtime and are skipped (#1338): the body
    of `if TYPE_CHECKING:` (its `else` still runs), and an `except ... as
    err` name outside its own handler - Python deletes it when the handler
    ends, so only a line inside the handler sees it (never module scope,
    where `before_line` is None)."""
    bound: set[str] = set()
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.ExceptHandler):
            end = node.end_lineno or node.lineno
            if node.name and before_line is not None and node.lineno <= before_line <= end:
                bound.add(node.name)
        binder = _BINDERS.get(type(node))
        if binder is not None and (
            before_line is None or (line is not None and line < before_line)
        ):
            bound |= binder(node)
        if isinstance(node, ast.If) and _is_type_checking_test(node.test):
            stack.extend(node.orelse)
        elif not isinstance(node, _NEW_SCOPE_NODES):
            stack.extend(ast.iter_child_nodes(node))
    return bound


def _function_chain(tree: ast.Module, line: int) -> list[ast.AST]:
    """Outermost-to-innermost FUNCTIONS whose span holds `line` (class
    bodies are not enclosing scopes for their methods)."""
    chain: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = node.end_lineno or node.lineno
            if node.lineno <= line <= end:
                chain.append(node)
    chain.sort(key=lambda n: n.lineno)
    return chain


def _params(fn: ast.AST) -> set[str]:
    a = fn.args  # type: ignore[attr-defined]
    names = {p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)}
    if a.vararg is not None:
        names.add(a.vararg.arg)
    if a.kwarg is not None:
        names.add(a.kwarg.arg)
    return names


def _bound_at(source: str, line: int) -> set[str] | None:
    """Every name provably bound at `line` of `source`: enclosing-function
    parameters, earlier bindings in those functions, module-level bindings
    and builtins. None when the module does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    import builtins

    bound = set(dir(builtins))
    bound |= _bindings_in(tree.body, None)
    for fn in _function_chain(tree, line):
        bound |= _params(fn)
        bound |= _bindings_in(fn.body, line)  # type: ignore[attr-defined]
    return bound


def downgrade_bound_names(
    findings: tuple["Finding", ...], file_contents: dict[str, str],
) -> tuple[tuple["Finding", ...], tuple[DowngradedFinding, ...]]:
    """Downgrade blocking "is not defined" findings whose every named
    identifier is bound in an enclosing scope of the post-change file to a
    non-blocking note (#1227). Returns (findings, downgraded); order is
    preserved and untouched findings are returned as the same objects.
    Never raises: any per-finding error keeps the finding as it was."""
    from dataclasses import replace

    out: list["Finding"] = []
    downgraded: list[DowngradedFinding] = []
    for f in findings:
        try:
            names = _maybe_bound_names(f, file_contents)
        except Exception:  # noqa: BLE001 - verification must never abort a review
            names = None
        if not names:
            out.append(f)
            continue
        shown = ", ".join(f"`{n}`" for n in names)
        verb = "is" if len(names) == 1 else "are"
        note = _DOWNGRADE_NOTE.format(names=f"{shown} {verb}")
        out.append(replace(f, severity=_DOWNGRADED_SEVERITY, message=f.message + note))
        downgraded.append(DowngradedFinding(finding=f, names=names))
    return tuple(out), tuple(downgraded)


def _maybe_bound_names(
    finding: "Finding", file_contents: dict[str, str],
) -> tuple[str, ...] | None:
    if finding.severity not in _BLOCKING:
        return None
    if not finding.file.endswith((".py", ".pyi")):
        return None
    if not _is_not_defined_claim(finding):
        return None
    source = file_contents.get(finding.file)
    if source is None:
        return None
    names = _claimed_names(finding.message)
    if not names:
        return None
    bound = _bound_at(source, finding.line)
    if bound is None or not all(n in bound for n in names):
        return None
    return names


# --- unanchored-quote downgrade -------------------------------------------
#
# A degraded review of a private repo pull request (head 9f0498b, cave arm,
# 2026-12-08) posted three high findings at line 1 of a renamed test file.
# Each quoted code the reviewed head does not hold there: a bare `except:`
# that exists nowhere, `str(stop.exception)` after it, and
# `start.index('home.mkdir')`, which the pull request had just removed from a
# different file. The model blended the two sides of a hunk and the anchor
# fell on the module docstring. A finding is a claim about the code at its
# anchor, so when none of the code it quotes is there, nothing ties the claim
# to the reviewed head. This is a downgrade, not a kill: the #1957
# measurement showed real findings sometimes quote code from another file, so
# the finding still publishes, as a non-blocking note marked unverified.

# Lines either side of an anchor outside any function; an anchor inside a
# function reads the whole function instead.
_QUOTE_WINDOW_RADIUS = 5

_UNANCHORED_NOTE = (
    " [Unverified: none of the code this finding quotes is at line {line} of "
    "the reviewed head, so it is a note and does not block.]"
)


@dataclass(frozen=True, slots=True)
class UnanchoredFinding:
    finding: "Finding"  # the finding as the model produced it
    spans: tuple[str, ...]  # the quoted code, none of it found at the anchor
    # "downgraded" (published as a note), "reanchored" (moved to the line
    # that holds the cited code) or "held" (not published).
    action: str = "downgraded"


# --- cited-snippet grounding (#2068) ---------------------------------------
#
# Live instances 2026-12-09. A high finding quoted `allOutside =
# !reading.members.empty()` at a line of one file when the code lives only in
# another; it kept blocking, because the words of a shorter quote sat near the
# anchor. A finding quoted asyncio code at line 1 of a file with no asyncio in
# it. A finding quoted an added line seven lines below its anchor. The
# identifier test above tolerates paraphrase, so it cannot tell these apart.
# This looks up the one snippet a finding cites, its longest code span that
# is not its own suggested fix, as text (whitespace removed, `...` and `()`
# as gaps) in the anchored head file.

_MIN_SNIPPET_CHARS = 16
_SNIPPET_GAP_RE = re.compile(r"(\.\.\.|…|\(\))")
_GAP = ".{0,200}?"
_SITE_SHAPE_RE = re.compile(r"[\w)\]]\.[A-Za-z_]|=")


def _squash(text: str) -> str:
    return "".join(text.split())


def _cited_snippet(finding: "Finding") -> str | None:
    """The longest code span the message quotes that is not part of the
    suggested fix and is long enough to be specific; None if there is none."""
    fix = _squash(finding.suggestion or "")
    best = ""
    for span in _quoted_code_spans(finding.message):
        squashed = _squash(span)
        if len(squashed) < _MIN_SNIPPET_CHARS or (fix and squashed in fix):
            continue
        # Code at a site reads as an assignment or a member access. A bare
        # call such as `KeyError(argv[9])` is as often a hypothetical value
        # the finding imagines as code it cites, so it is no evidence.
        if not _SITE_SHAPE_RE.search(squashed):
            continue
        if len(squashed) > len(_squash(best)):
            best = span
    return best or None


def _snippet_pattern(snippet: str) -> re.Pattern[str]:
    parts = []
    for piece in _SNIPPET_GAP_RE.split(_squash(snippet)):
        if piece in ("...", "…"):
            parts.append(_GAP)
        elif piece == "()":
            parts.append(r"\(" + _GAP + r"\)")
        else:
            parts.append(re.escape(piece))
    return re.compile("".join(parts))


def _snippet_lines(source: str, pattern: re.Pattern[str]) -> list[int]:
    """Each 1-based line of `source` where a match of `pattern` starts,
    matched with all whitespace removed so a quote may span lines."""
    from bisect import bisect_right

    starts: list[int] = []
    rows: list[str] = []
    offset = 0
    for row in source.splitlines():
        starts.append(offset)
        squashed = _squash(row)
        rows.append(squashed)
        offset += len(squashed)
    flat = "".join(rows)
    return [bisect_right(starts, m.start()) for m in pattern.finditer(flat)]


def _removed_text(path: str, hunks: tuple["DiffHunk", ...]) -> str:
    return "\n".join(
        row[1:] for h in hunks if h.file_path == path
        for row in h.body.splitlines() if row.startswith("-")
    )


def _grounded_action(
    finding: "Finding", source: str, hunks: tuple["DiffHunk", ...],
) -> tuple[str, int] | None:
    """("keep", line), ("reanchored", line) or ("held", 0) for a blocking
    finding's cited snippet; None leaves it to the identifier test."""
    snippet = _cited_snippet(finding)
    if snippet is None:
        return None
    pattern = _snippet_pattern(snippet)
    window = _quote_window(source, finding.line)
    if window is not None and pattern.search(_squash(window)):
        return "keep", finding.line
    anchorable = {
        n for h in hunks if h.file_path == finding.file for n in h.new_lines
    }
    found = [n for n in _snippet_lines(source, pattern) if n in anchorable]
    if found:
        return "reanchored", min(found, key=lambda n: abs(n - finding.line))
    # Held only when the snippet names something the file never uses, and
    # the diff did not remove it: a finding about removed code rightly
    # quotes text the head lacks.
    words = set(_IDENT_RE.findall(source))
    if all(name in words for name in _IDENT_RE.findall(snippet)):
        return None
    if pattern.search(_squash(_removed_text(finding.file, hunks))):
        return None
    return "held", 0


def _foreign_snippet(
    finding: "Finding", source: str, hunks: tuple["DiffHunk", ...],
) -> bool:
    """A non-blocking finding's cited snippet is code from another file
    (#2142). The blocking hold needs one identifier the file never uses, but
    a note often quotes its own fix (`run(cmd, timeout=60)` beside a real
    `run(cmd)`), so here the snippet's root name, the module or object the
    quoted code starts from, must be one the anchored file never uses. Code
    rooted in a name the file never mentions cannot be in the file, while a
    fix extends a root the file already has."""
    if _grounded_action(finding, source, hunks) != ("held", 0):
        return False
    names = _IDENT_RE.findall(_cited_snippet(finding) or "")
    return bool(names) and names[0] not in set(_IDENT_RE.findall(source))


def _quote_window(source: str, line: int) -> str | None:
    """The head text a finding at `line` can be about: its enclosing
    function, else a few lines either side. None when the file has no such
    line."""
    lines = source.splitlines()
    if not 1 <= line <= len(lines):
        return None
    span = _enclosing_def_span(source, line)
    if span is not None:
        return "\n".join(lines[span[0] - 1 : span[1]])
    return _anchor_window(source, line, radius=_QUOTE_WINDOW_RADIUS)


def _unanchored_spans(
    finding: "Finding", source: str,
) -> tuple[str, ...] | None:
    """The quoted spans of a blocking finding when not one of them is at its
    anchor in the reviewed head; None keeps the finding as it is."""
    spans = _quoted_code_spans(finding.message)
    if not spans:
        return None
    window = _quote_window(source, finding.line)
    if window is None:
        return spans  # the anchor line is not in the head file
    # Same paraphrase tolerance as the quoted-code kill: a span counts as at
    # the anchor when every identifier in it is a word of the window.
    words = set(_IDENT_RE.findall(window))
    for span in spans:
        idents = _IDENT_RE.findall(span)
        if not idents or all(name in words for name in idents):
            return None
    return spans


def _anchor_outcome(
    finding: "Finding", file_contents: dict[str, str],
    hunks: tuple["DiffHunk", ...],
) -> tuple[str, int, tuple[str, ...]] | None:
    """(action, line, spans) for a blocking finding whose quote is not at
    its anchor; None keeps the finding as it is. A non-blocking finding is
    only ever held, and only on the stricter `_foreign_snippet` evidence."""
    if _is_prose_file(finding.file):
        return None
    source = file_contents.get(finding.file)
    if source is None:
        return None  # no evidence either way
    if finding.severity not in _BLOCKING:
        if _foreign_snippet(finding, source, hunks):
            return "held", 0, (_cited_snippet(finding) or "",)
        return None
    grounded = _grounded_action(finding, source, hunks)
    if grounded is not None:
        action, line = grounded
        if action == "keep":
            return None
        return action, line, (_cited_snippet(finding) or "",)
    spans = _unanchored_spans(finding, source)
    return ("downgraded", finding.line, spans) if spans else None


def downgrade_unanchored_quotes(
    findings: tuple["Finding", ...], file_contents: dict[str, str],
    *, hunks: tuple["DiffHunk", ...] = (),
) -> tuple[tuple["Finding", ...], tuple[UnanchoredFinding, ...]]:
    """Check a blocking finding's quoted code against its anchor in the
    reviewed head. The code it cites found elsewhere in the same file, on a
    line of the diff (`hunks`), re-anchors it there; cited code naming
    something the file never uses holds it back (not returned); otherwise a
    finding none of whose quoted code is at its anchor becomes an unverified,
    non-blocking note. A non-blocking finding is held when its cited code is
    rooted in a name the file never uses (#2142), and is otherwise left
    alone. Returns (findings, rows); order is preserved and
    untouched findings are the same objects. Never raises: any per-finding
    error keeps the finding."""
    from dataclasses import replace

    out: list["Finding"] = []
    rows: list[UnanchoredFinding] = []
    for f in findings:
        try:
            outcome = _anchor_outcome(f, file_contents, hunks)
        except Exception:  # noqa: BLE001 - verification must never abort a review
            outcome = None
        if outcome is None:
            out.append(f)
            continue
        action, line, spans = outcome
        rows.append(UnanchoredFinding(finding=f, spans=spans, action=action))
        if action == "reanchored":
            out.append(replace(f, line=line))
        elif action == "downgraded":
            note = _UNANCHORED_NOTE.format(line=f.line)
            out.append(replace(f, severity=_DOWNGRADED_SEVERITY, message=f.message + note))
    return tuple(out), tuple(rows)


# --- direction claims (#2077) ----------------------------------------------
#
# Live instances 2026-12-09. A high `inverted-logic` finding said an actor
# without write permission still triggers a command; the handler returns
# first, and it quoted no condition, only two names. A low
# `stale-test-assertion` finding pointed the wrong way, quoting an assertion
# from a sibling test, not the one it was anchored in. A claim that a
# condition is reversed is only checkable against the condition itself, so
# the finding must quote one that is in its anchored function. Whether the
# quoted condition really reads backwards is the verifier's to trace
# (`direction_claims.DIRECTION_GUIDANCE`); this step only asks that there is
# a condition to trace.

# A condition, comparison or assertion: what a direction claim is about.
_CONDITION_SHAPE_RE = re.compile(
    r"==|!=|<=|>=|&&|\|\||(?<![-<=>])<(?![<=])|(?<![-=>])>(?![>=])|![\w(]"
    r"|\b(?:not|and|or|if|elif|unless|return|is|in|assert\w*|expect)\b"
)
_ANY_SPAN_RE = re.compile(r"`([^`\n]+)`")
_DIRECTION_WINDOW_RADIUS = 25
_DIRECTION_NOTE = (
    " [Unverified: this finding says logic is reversed but quotes no condition "
    "from the code around line {line} of the reviewed head, so it is a note "
    "and does not block.]"
)


@dataclass(frozen=True)
class DirectionClaimRow:
    finding: "Finding"  # the finding as it arrived
    spans: tuple[str, ...]  # its quoted conditions, none found at the anchor
    # "downgraded" (published as a note) or "held" (not published).
    action: str


def _condition_spans(message: str) -> tuple[str, ...]:
    """The backticked spans of `message` that read as a condition."""
    spans = []
    for span in _ANY_SPAN_RE.findall(message):
        span = span.strip()
        if 3 <= len(span) <= 200 and _CONDITION_SHAPE_RE.search(span):
            spans.append(span)
    return tuple(spans)


def _direction_window(source: str, line: int) -> str | None:
    """The anchored function, else the lines around the anchor."""
    lines = source.splitlines()
    if not 1 <= line <= len(lines):
        return None
    span = _enclosing_def_span(source, line)
    if span is not None:
        return "\n".join(lines[span[0] - 1 : span[1]])
    return _anchor_window(source, line, radius=_DIRECTION_WINDOW_RADIUS)


def _direction_outcome(
    finding: "Finding", file_contents: dict[str, str],
) -> tuple[str, tuple[str, ...]] | None:
    """("downgraded" | "held", spans) for a direction claim with no quoted
    condition at its anchor; None keeps the finding."""
    from direction_claims import is_direction_claim, is_direction_rule

    if not is_direction_claim(finding.rule_name, finding.message):
        return None
    if _is_prose_file(finding.file):
        return None
    source = file_contents.get(finding.file)
    if source is None:
        return None  # no evidence either way
    spans = _condition_spans(finding.message)
    window = _direction_window(source, finding.line)
    if window is not None:
        flat = _squash(window)
        if any(_squash(span) in flat for span in spans):
            return None
    if finding.severity in _BLOCKING:
        return "downgraded", spans
    # A non-blocking note from a direction rule that cites nothing checkable
    # is a guess about which way the code runs: held back. A finding of
    # another rule that only uses the words keeps its note.
    return ("held", spans) if is_direction_rule(finding.rule_name) else None


def check_direction_claims(
    findings: tuple["Finding", ...], file_contents: dict[str, str],
) -> tuple[tuple["Finding", ...], tuple[DirectionClaimRow, ...]]:
    """A finding that claims logic is inverted, backwards, reversed or in the
    wrong order must quote a condition found in its anchored function in the
    reviewed head. Otherwise a blocking one becomes an unverified,
    non-blocking note, and a non-blocking one from a direction rule is held
    back (not returned). Returns (findings, rows); order is preserved and
    untouched findings are the same objects. Never raises: any per-finding
    error keeps the finding."""
    from dataclasses import replace

    out: list["Finding"] = []
    rows: list[DirectionClaimRow] = []
    for f in findings:
        try:
            outcome = _direction_outcome(f, file_contents)
        except Exception:  # noqa: BLE001 - verification must never abort a review
            outcome = None
        if outcome is None:
            out.append(f)
            continue
        action, spans = outcome
        rows.append(DirectionClaimRow(finding=f, spans=spans, action=action))
        if action == "downgraded":
            note = _DIRECTION_NOTE.format(line=f.line)
            out.append(replace(f, severity=_DOWNGRADED_SEVERITY, message=f.message + note))
    return tuple(out), tuple(rows)


# --- unresolved-symbol downgrade (grug#2040) ------------------------------
#
# Live instance: a blocking `mock-vs-real-divergence` marking named
# `paces_by_engine(c)` and a ledger key `pace_by_engine`, none of which
# appears anywhere in the head tree, while its anchor sat on an unrelated
# model-prefix check and its suggested fix called the same absent function.
# The quoted-code kill (#1957) is scoped to security presence claims, so
# nothing checked it. This is a DOWNGRADE, not a kill: a name can live in a
# file the review did not fetch (a submodule, generated code), so the marking
# still publishes, as a non-blocking note.

_MIN_SYMBOL = 3
# grug#2179: a bare backticked snake_case or private name such as
# `_load_state` is not code-shaped to `_CODE_SHAPE_RE`, so a finding that
# named a helper from another pull request, beside plain words, named nothing
# and was never judged. Live instance 2026-12-13: a blocking race-condition
# finding copied from a past review's few-shot exemplar. An underscore marks
# a program name rather than an English word, so such a span counts, but only
# where the message claims the code exists: "`x_y` reads ...", "`x_y` is
# defined ...". A name the finding says is missing, or proposes adding, is
# absent by design, and a security finding is never demoted on a bare name.
_SNAKE_NAME_RE = re.compile(r"_?[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+|_[A-Za-z]\w*")
_BARE_SPAN_RE = re.compile(r"`\s*([^`\n]+?)\s*`")
_CLAUSE_END_RE = re.compile(r"[.;:,!?()]")
# A positive claim: the name is the subject of a present-tense verb.
_EXISTS_VERB_RE = re.compile(r"(?:is|has|does|[a-z]{3,}s)\b")
_NEGATION_RE = re.compile(
    r"\b(?:not|no|nothing|nowhere|miss(?:es)?|needs?|suggests?|requires?|"
    r"wants?|deserves?|ought|could|would|must)\b",
    re.IGNORECASE,
)


def _claims_presence(message: str, start: int, end: int) -> bool:
    """Whether the clause holding the span at [start, end) says the named
    code exists: the next word is a present-tense verb, and neither the
    clause before the name nor the next few words use absence, removal or
    suggestion language."""
    before = _CLAUSE_END_RE.split(message[:start])[-1]
    after = _CLAUSE_END_RE.split(message[end:])[0].split()[:4]
    if not after or not _EXISTS_VERB_RE.fullmatch(after[0]):
        return False
    window = f"{before} {' '.join(after)}"
    return not (_REMOVAL_RE.search(window) or _NEGATION_RE.search(window))


def _bare_claimed_names(message: str) -> list[str]:
    names: list[str] = []
    for m in _BARE_SPAN_RE.finditer(message):
        name = m.group(1)
        if len(name) < _MIN_SYMBOL or "[REDACTED" in name or _PATHISH_RE.match(name):
            continue
        if _SNAKE_NAME_RE.fullmatch(name) and _claims_presence(message, m.start(), m.end()):
            names.append(name)
    return names


def _is_security_finding(finding: "Finding") -> bool:
    return (
        getattr(finding, "category", "") == "security"
        or bool(_PRESENCE_CLAIM_RE.search(finding.rule_name))
    )


def _named_symbols(message: str, *, bare: bool = True) -> tuple[str, ...]:
    """Identifiers the message names inside code-shaped spans, plus, when
    `bare`, a bare snake_case or private name the message claims exists, in
    order, deduped, with one- and two-letter names dropped (an argument
    letter proves nothing either way)."""
    names: list[str] = []
    for span in _quoted_code_spans(message):
        for name in _IDENT_RE.findall(span):
            if len(name) >= _MIN_SYMBOL and name not in names:
                names.append(name)
    if bare:
        for name in _bare_claimed_names(message):
            if name not in names:
                names.append(name)
    return tuple(names)


@dataclass(frozen=True, slots=True)
class UnresolvedSymbolFinding:
    finding: "Finding"  # the finding as the model produced it
    names: tuple[str, ...]  # the named identifiers that resolve nowhere


_UNRESOLVED_NOTE = (
    " [Downgraded to a note: the identifiers it names ({names}) appear "
    "nowhere in this PR's head or base text.]"
)


def downgrade_unresolved_symbols(
    findings: tuple["Finding", ...], *sources: dict[str, str],
) -> tuple[tuple["Finding", ...], tuple[UnresolvedSymbolFinding, ...]]:
    """Downgrade blocking findings that rest on unresolved symbols (grug#2040).

    `sources` are the PR's head, base and cross-file text. A finding is
    judged only when it is blocking and its own anchored file has head text
    (an unread head is no evidence either way), and it names at least one
    code-shaped identifier. It is demoted when at least one of those names
    resolves in none of the sources and no named identifier appears in the
    anchored file itself.

    Scoping the keep to the anchored file is deliberate: the live finding
    named the real, resolving `scale_spec(c, paces)` as context while the
    `paces_by_engine` function it claimed was the defect appeared nowhere.
    A whole-tree check let that real context symbol keep the fabricated
    claim blocking. A finding with any named identifier in its own file is
    kept, so a paraphrase beside a real symbol never demotes a real finding.
    Returns (findings, downgraded); untouched findings are the same objects.
    Never raises.
    """
    from dataclasses import replace

    words: set[str] = set()
    local: dict[str, set[str]] = {}
    for source in sources:
        for path, text in source.items():
            idents = set(_IDENT_RE.findall(text))
            words.update(idents)
            local.setdefault(path, set()).update(idents)
    head = sources[0] if sources else {}
    out: list["Finding"] = []
    downgraded: list[UnresolvedSymbolFinding] = []
    for f in findings:
        try:
            names = _maybe_unresolved(f, head, words, local)
        except Exception:  # noqa: BLE001 - verification must never abort a review
            names = None
        if not names:
            out.append(f)
            continue
        shown = ", ".join(f"`{n}`" for n in names)
        out.append(
            replace(
                f,
                severity=_DOWNGRADED_SEVERITY,
                message=f.message + _UNRESOLVED_NOTE.format(names=shown),
            )
        )
        downgraded.append(UnresolvedSymbolFinding(finding=f, names=names))
    return tuple(out), tuple(downgraded)


def _maybe_unresolved(
    finding: "Finding", head: dict[str, str], words: set[str],
    local: dict[str, set[str]],
) -> tuple[str, ...] | None:
    if finding.severity not in _BLOCKING:
        return None
    if _is_prose_file(finding.file):
        return None
    if finding.file not in head:
        return None
    names = _named_symbols(finding.message, bare=not _is_security_finding(finding))
    if not names:
        return None
    if any(name in local.get(finding.file, ()) for name in names):
        return None
    unresolved = tuple(name for name in names if name not in words)
    return unresolved or None
