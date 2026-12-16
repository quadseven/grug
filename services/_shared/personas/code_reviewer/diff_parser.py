"""Pure unified-diff parser for the Elder (code-reviewer) persona.

Takes a unified-diff string fetched from `GET .../pulls/{n}` (Accept:
application/vnd.github.diff) and extracts structured hunks. Pure: no IO,
no logging side-effects, no hidden globals. Spec 0015 §Parse contract.

Why a hand-rolled parser and not unidiff/pypatch:
- Both services ship as Lambda images; every dep adds cold-start weight.
  The unified-diff subset we actually need is small (~80 lines) — fewer
  than the dep would add to requirements.
- We need to track new-side line numbers for hallucination filtering
  (see `new_lines`), which most third-party parsers expose awkwardly.
- Pure-function purity is attestable by spec; an opaque dep wouldn't be.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from ledger import parse_row


class DiffParseError(ValueError):
    """Parser refused to silently swallow malformed diff input.

    Distinct from `parse_diff("")` returning `()` — empty input is a
    valid "no changes" case (e.g. PR body that touches nothing). This
    exception fires only when the input *looks* like a diff but a
    header (`diff --git ...` or `@@ ... @@`) failed to match the
    expected shape. Silently skipping would let an upstream fetcher
    bug or a GitHub format change masquerade as "clean PR" — caller
    should catch and treat as `parse_failed` (advisory neutral)."""


def diff_lines(text: str) -> list[str]:
    """The lines of unified-diff text, split at newline characters only.

    `str.splitlines` also breaks at a form feed, a vertical tab, a lone
    carriage return, the file, group and record separators, U+0085, U+2028
    and U+2029. Git ends a diff line only at a newline, and those other
    characters are ordinary file content (a form feed is a page break in
    Python, C and Lisp sources). Splitting there turned one added line into
    two, numbered every later line of the hunk one too high, and dropped
    the real line from `new_lines`. A carriage return just before the
    newline (a CRLF file) is removed, as `splitlines` removed it. Pure."""
    pieces = text.split("\n")
    if pieces[-1] == "":
        pieces.pop()
    lines: list[str] = []
    for line in pieces:
        lines.append(line.removesuffix("\r"))
    return lines


@dataclass(frozen=True, slots=True)
class DiffHunk:
    """One @@ ... @@ block in one file's portion of the diff.

    `new_lines` is the set of new-side line numbers that are added OR
    context-with-a-removed-neighbor. The Elder persona's anti-
    hallucination filter (`evaluate_diff`) rejects LLM findings whose
    `(file, line)` is not in any hunk's `new_lines` — a finding on a
    line the LLM couldn't have seen is almost certainly invented.

    `body` retains the raw @@-prefixed hunk text for feeding back to
    the LLM as review context (matches `llm_client.Hunk(path, body)`).

    Invariants enforced in `__post_init__`: non-empty `file_path`,
    `new_start >= 1` (1-based line numbers per unified-diff spec),
    `body` starts with `@@`. Each invariant catches a parser regression
    at the boundary rather than letting a malformed hunk reach the LLM.
    They raise `DiffParseError` — NOT `assert` — because the dispatch
    degrade contract only catches DiffParseError: an AssertionError here
    escaped both personas' catch clauses and crash-looped the consumer
    into the rerun DLQ (grug PR #577 emptied-file hunk, 2026-07-10).
    """

    file_path: str
    new_start: int
    new_lines: frozenset[int]
    body: str

    def __post_init__(self) -> None:
        if not self.file_path:
            raise DiffParseError("DiffHunk.file_path must be non-empty")
        if self.new_start < 1:
            raise DiffParseError(
                f"DiffHunk.new_start must be >= 1 (got {self.new_start}); "
                "unified-diff line numbers are 1-based"
            )
        if not self.body.startswith("@@"):
            raise DiffParseError(
                "DiffHunk.body must start with the @@ hunk header"
            )


# Captures `+++ b/<path>` or `+++ /dev/null` (deletion). Group 1 is the
# path with the leading `b/` stripped, or "/dev/null" verbatim.
_NEW_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(.+)$")
# `diff --git a/<old> b/<new>` — fallback when --- / +++ are absent
# (pure renames have no @@ block at all).
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+) b/(.+)$")
# `@@ -<old>,<n> +<new>,<m> @@` — captures the new-side start + count.
# Count is optional (defaults to 1 when absent per the diff spec).
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# `Binary files a/... and b/... differ` — skip these entirely.
_BINARY_RE = re.compile(r"^Binary files .+ and .+ differ$")

# Prefixes that end one hunk's body and start the next file / hunk /
# header section. Tuple so a single `startswith(_BOUNDARY)` call covers all.
# File headers (`--- a/x`, `+++ b/x`) always follow a `diff --git ` line, so
# they are not boundaries here: inside a hunk body a line that starts with
# `--- ` is a REMOVED line whose content starts with `-- ` (a SQL, Lua or
# Haskell comment) and `+++ ` an ADDED line starting with `++ ` (`++i;`).
# Treating them as headers cut the hunk short and silently dropped every
# later added line from review. The hunk header's own line counts say
# where the body ends.
_HUNK_BOUNDARY_PREFIXES: tuple[str, ...] = (
    "diff --git ", "@@",
)


# Paths whose diffs carry no review signal for an LLM and actively degrade
# the arms (#609): a large JSONL/lockfile hunk balloons the prompt past what
# the models answer coherently (observed live: parse_failed on a PR whose
# diff was mostly a data file) and slows every review. Conservative,
# extension/dir-based; excluded paths are NAMED in the check summary so the
# walkthrough stays honest, and full-file context still covers code files.
#
# The codegen group (protobuf, gRPC, GraphQL and OpenAPI generators, Go
# generators) is adapted from the MIT-licensed PR-Agent's
# `pr_agent/settings/generated_code_ignore.toml`. It is narrower on purpose:
# `swagger.json`/`swagger.yaml` are left out (a hand-written API spec is
# worth reviewing) and the Python gRPC rule is the protoc stub name
# `_pb2_grpc.py`, not any `*_grpc.py`, so a hand-written `my_grpc.py` stays
# reviewed. A hand edit inside generated output is still a path named in
# the check summary, never silently dropped.
# Lock files a package manager or build tool writes. Excluded at any size;
# the lock check reads the ones it can parse. Any other `.lock` is treated as
# hand-written and reviewed when small (#2233).
_PACKAGE_LOCK_PATTERN = (
    r"(?:^|/)(?:package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|"
    r"poetry\.lock|Cargo\.lock|go\.sum|Gemfile\.lock|composer\.lock|"
    r"flake\.lock|Pipfile\.lock|Podfile\.lock|mix\.lock|pubspec\.lock|"
    r"bun\.lock|deno\.lock|conan\.lock|renv\.lock)$"
)
_REVIEW_EXCLUDED_PATH_RE = re.compile(
    r"(?:^|/)("
    r"node_modules|vendor|__snapshots__|dist|__generated__|"
    r"openapi_client|openapi_server"
    r")/"
    r"|\.(?:jsonl|csv|tsv|parquet|min\.js|min\.css|svg|map|lock)$"
    r"|" + _PACKAGE_LOCK_PATTERN +
    r"|\.pb\.(?:go|cc|h|swift|rb|php)$"
    r"|_pb2(?:_grpc)?\.pyi?$"
    r"|\.(?:graphql|generated)\.(?:ts|js)$"
    r"|Grpc\.(?:java|cs)$"
    r"|_grpc\.(?:ts|js)$"
    r"|(?:_gen|[._]generated)\.go$"
)

# A `.tsv` this small is usually a hand-written table that code or a workflow
# reads (a deploy target list), not a data dump. Excluding it leaves the head
# unapprovable (#1781) and makes the model claim the change is not in the diff.
# A `.lock` this small that is not a package manager's lock file is the same
# shape: a hand-written pin list (#2233). The named package-manager lock files
# stay excluded at any size; the lock check covers those.
_SMALL_TABLE_MAX_BYTES = 4 * 1024
_PACKAGE_LOCK_RE = re.compile(_PACKAGE_LOCK_PATTERN)


def _small_reviewable_path(path: str) -> bool:
    """A `.tsv`, or a `.lock` no package manager writes: kept for review when small."""
    if path.endswith(".tsv"):
        return True
    return path.endswith(".lock") and _PACKAGE_LOCK_RE.search(path) is None


def _small_table_paths(hunks: tuple[DiffHunk, ...]) -> frozenset[str]:
    """The small `.tsv` and hand-written `.lock` paths, whose hunks together fit."""
    sizes: dict[str, int] = {}
    for h in hunks:
        if _small_reviewable_path(h.file_path):
            sizes[h.file_path] = sizes.get(h.file_path, 0) + len(h.body.encode("utf-8"))
    return frozenset(p for p, size in sizes.items() if size <= _SMALL_TABLE_MAX_BYTES)


REVIEW_LEDGER_PATH = "logs/review-ledger.jsonl"
_REVIEW_LEDGER_MAX_BYTES = 12 * 1024


def is_review_excluded_path(path: str) -> bool:
    """True when a changed file is data/generated/vendored - no LLM review
    signal (#609). Pure; the single source the split + tests share."""
    return _REVIEW_EXCLUDED_PATH_RE.search(path) is not None


def _ledger_append_lines(hunk: DiffHunk, change: FileChange) -> list[str] | None:
    """Return the candidate appended lines after checking the hunk and context."""
    header, *lines = diff_lines(hunk.body)
    match = _HUNK_HEADER_RE.match(header)
    if match is None:
        return None
    old_count = int(match.group(1) or "1")
    new_count = int(match.group(3) or "1")
    if not len(lines) == new_count == old_count + change.added:
        return None
    if change.status == "added":
        if not header.startswith("@@ -0,0 +1") or old_count or hunk.new_start != 1:
            return None
    else:
        old_side = _OLD_SIDE_RE.match(header)
        if (
            not old_count
            or old_side is None
            or int(old_side.group(1)) != hunk.new_start
            or not all(line.startswith(" ") for line in lines[:old_count])
        ):
            return None

    return lines[old_count:]


def _bounded_ledger_append(hunk: DiffHunk, change: FileChange) -> bool:
    """Accept a complete, small hunk that adds valid review ledger rows."""
    if (
        change.status not in ("added", "modified")
        or change.removed
        or not change.added
        or len(hunk.body.encode("utf-8")) > _REVIEW_LEDGER_MAX_BYTES
    ):
        return False

    additions = _ledger_append_lines(hunk, change)
    if additions is None:
        return False
    try:
        for line in additions:
            # After the old context, only added rows belong in an append.
            if not line.startswith("+"):
                return False
            row = json.loads(line[1:])
            if not isinstance(row, dict) or parse_row(row) is None:
                return False
    except (ValueError, RecursionError, OverflowError):
        return False
    return True


def split_reviewable_hunks(
    hunks: tuple[DiffHunk, ...],
    *,
    ledger_change: FileChange | None = None,
) -> tuple[tuple[DiffHunk, ...], tuple[str, ...]]:
    """Partition hunks into (reviewable, excluded_paths).

    Excluded paths are deduped, order-preserving, so the check summary can
    name exactly what the LLM did not see. A small `.tsv`, and a small `.lock`
    that no package manager writes, stay reviewable.
    Review preparation can admit a
    bounded append from the canonical ledger's matching file change. The
    metadata-only delta check omits that exception. Pure."""
    kept: list[DiffHunk] = []
    excluded: dict[str, None] = {}
    ledger_hunks = [h for h in hunks if h.file_path == REVIEW_LEDGER_PATH]
    ledger_readable = (
        ledger_change is not None
        and ledger_change.path == REVIEW_LEDGER_PATH
        and len(ledger_hunks) == 1
        and _bounded_ledger_append(ledger_hunks[0], ledger_change)
    )
    small_tables = _small_table_paths(hunks)
    for h in hunks:
        if (h.file_path == REVIEW_LEDGER_PATH and ledger_readable) or h.file_path in small_tables:
            kept.append(h)
        elif is_review_excluded_path(h.file_path):
            excluded[h.file_path] = None
        else:
            kept.append(h)
    if ledger_change is not None and ledger_change.path == REVIEW_LEDGER_PATH and not ledger_readable:
        excluded[REVIEW_LEDGER_PATH] = None
    return tuple(kept), tuple(excluded)


# Matches the `@@` header's OLD side, re-parsed straight from `DiffHunk.body`
# (the parser discards old-start/old-count once new_lines is built, so a
# whole-new-file check has to look at the raw header text again).
_OLD_SIDE_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")

# Below this many characters, an identical hunk is more likely a coincidence
# (an empty `__init__.py`, a one-line stub) than a real byte-identical copy
# worth excluding - and excluding it buys nothing since it was cheap to
# review anyway.
_MIN_DUPLICATE_CHARS = 200


def _whole_new_file_content(hunk: DiffHunk) -> str | None:
    """The full added-file text when `hunk` is git's shape for a BRAND NEW
    file (`@@ -0,0 +1,N @@`, every content line added) - `None` otherwise.

    `-0,0` is git's convention for "the old side had nothing" and is also
    (ambiguously, a real unified-diff limitation) how a pure insertion at
    the very top of an existing non-empty file can render. Guarded by
    `_MIN_DUPLICATE_CHARS` in the caller and an EXACT content match against
    another hunk in the same diff, so the failure mode of that ambiguity is
    at worst excluding one boilerplate-shaped block from review - never a
    wrong finding, and always named in the board (#813 acceptance: no
    silent exclusion)."""
    m = _OLD_SIDE_RE.match(diff_lines(hunk.body)[0]) if hunk.body else None
    if not m or m.group(1) != "0" or m.group(2) != "0":
        return None
    lines: list[str] = []
    for raw in diff_lines(hunk.body)[1:]:
        if raw.startswith("\\"):
            continue
        if not raw.startswith("+"):
            return None
        lines.append(raw[1:])
    return "\n".join(lines)


def split_duplicate_hunks(
    hunks: tuple[DiffHunk, ...],
) -> tuple[tuple[DiffHunk, ...], tuple[tuple[str, str], ...]]:
    """Partition hunks into (reviewable, duplicates).

    `duplicates` is `((path, original_path), ...)` in encounter order: a
    byte-identical whole-file copy of `original_path`, ADDED earlier in the
    SAME diff. Reviewing the same bytes twice teaches the LLM nothing the
    first pass didn't already establish, and it is not free - #813 measured
    a PR losing coverage on its genuinely novel logic because ~60KB of
    provably-unchanged copies ate the cohort budget before Elder ever
    reached the real change.

    Scope: this catches only SAME-DIFF duplicates (a file copied to two
    locations in one PR - the exact #813 shape, common when a build tool
    like kustomize can't symlink outside its root). A copy of a file that
    already exists elsewhere in the repo, untouched by this diff, is
    invisible here - detecting that needs the rest of the tree, which this
    pure diff-only function does not have access to (tracked separately;
    would need a repo-tree fetch this module deliberately does not make).

    Only whole-new-file hunks (see `_whole_new_file_content`) at or above
    `_MIN_DUPLICATE_CHARS` are compared; a partial edit is never excluded,
    however coincidentally its bytes match another hunk. The FIRST
    occurrence of any given content is always kept reviewable - only later
    occurrences are named as duplicates of it. Pure - no IO."""
    kept: list[DiffHunk] = []
    duplicates: list[tuple[str, str]] = []
    first_path_for_hash: dict[str, str] = {}
    for h in hunks:
        content = _whole_new_file_content(h)
        if content is None or len(content) < _MIN_DUPLICATE_CHARS:
            kept.append(h)
            continue
        digest = hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()
        original = first_path_for_hash.get(digest)
        if original is None:
            first_path_for_hash[digest] = h.file_path
            kept.append(h)
        else:
            duplicates.append((h.file_path, original))
    return tuple(kept), tuple(duplicates)


# `index <old>..<new>[ <mode>]` - git's abbreviated blob ids for the file.
_INDEX_RE = re.compile(r"^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: \d+)?$")
# Below this, an abbreviated blob id is too short to trust as a prefix.
_MIN_BLOB_ABBREV = 7


def new_file_blob_ids(unified_diff: str) -> dict[str, str]:
    """`{path: abbreviated new-side blob id}` for each file the diff ADDS.

    Read from the per-file header (`new file mode` + `index 0000000..<id>`),
    keyed by the `+++ b/<path>` path when present so it lines up with
    `DiffHunk.file_path`. An added file with no index line is left out, so
    it can never be matched against anything. Pure."""
    out: dict[str, str] = {}
    for header in _file_headers(unified_diff):
        found = _added_file_blob(header)
        if found:
            out[found[0]] = found[1]
    return out


def deleted_file_blob_ids(unified_diff: str) -> dict[str, str]:
    """`{path: abbreviated old-side blob id}` for each file the diff DELETES.

    The mirror of `new_file_blob_ids`, read from `deleted file mode` plus
    `index <id>..0000000`. A deletion with no index line is left out. Pure."""
    out: dict[str, str] = {}
    for header in _file_headers(unified_diff):
        if not any(line.startswith("deleted file mode ") for line in header):
            continue
        m = _DIFF_GIT_RE.match(header[0])
        index = next(
            (_INDEX_RE.match(ln) for ln in header[1:] if _INDEX_RE.match(ln)), None,
        )
        if m and index and set(index.group(2)) == {"0"}:
            out[m.group(1)] = index.group(1)
    return out


def _file_headers(unified_diff: str) -> list[list[str]]:
    """Each file's header lines: `diff --git` up to its first `@@`. Body
    lines never land here, so a content line that happens to read like
    `+++ b/x` or `index 0..1` cannot be mistaken for a header. Pure."""
    headers: list[list[str]] = []
    collecting = False
    for line in diff_lines(unified_diff):
        if line.startswith("diff --git "):
            headers.append([line])
            collecting = True
        elif line.startswith("@@"):
            collecting = False
        elif collecting:
            headers[-1].append(line)
    return headers


def _added_file_blob(header: list[str]) -> tuple[str, str] | None:
    """`(path, abbreviated blob id)` when this header ADDS a file and carries
    its index line; `None` for an edit, rename, deletion or a header with no
    index line. Pure."""
    if not any(line.startswith("new file mode ") for line in header):
        return None
    m = _DIFF_GIT_RE.match(header[0])
    path = m.group(2) if m else ""
    blob = ""
    for line in header[1:]:
        plus = _NEW_FILE_RE.match(line) if line.startswith("+++ ") else None
        if plus and plus.group(1) != "/dev/null":
            path = plus.group(1)
        index = _INDEX_RE.match(line)
        if index and set(index.group(1)) == {"0"}:
            blob = index.group(2)
    return (path, blob) if path and blob else None


def split_tree_copy_hunks(
    hunks: tuple[DiffHunk, ...],
    new_blob_ids: dict[str, str],
    head_blobs: dict[str, str],
) -> tuple[tuple[DiffHunk, ...], tuple[tuple[str, str], ...]]:
    """Partition hunks into (reviewable, copies) using the HEAD tree.

    `copies` is `((path, original_path), ...)`: an ADDED file whose blob is
    byte-identical to `original_path`, a path that exists at head and is
    NOT itself added by this diff - so it was already in the repo, either
    untouched (pre-existing bytes) or edited here (its edit is reviewed
    through its own hunks). This is #813's literal repro: six modules copied under a build
    tool's root, the originals untouched, and the copies ate the budget
    the novel logic needed.

    `new_blob_ids` is `new_file_blob_ids(diff)`; `head_blobs` is
    `{path: full blob sha}` from the head commit's tree. Byte identity is
    git's own blob hash, never a rebuild of the content from diff lines.
    The head tree must CONFIRM the diff's abbreviated id for the added
    path itself, so a tree read at any other commit excludes nothing.
    Only whole-new-file hunks at or above `_MIN_DUPLICATE_CHARS` qualify,
    like `split_duplicate_hunks`. The original is the lexically first
    match, so the board names the same path on every run. Pure - no IO."""
    if not (new_blob_ids and head_blobs):
        return hunks, ()
    originals_by_blob: dict[str, list[str]] = {}
    for path, blob in head_blobs.items():
        if path not in new_blob_ids:
            originals_by_blob.setdefault(blob, []).append(path)
    kept: list[DiffHunk] = []
    copies: list[tuple[str, str]] = []
    for h in hunks:
        originals = (
            originals_by_blob.get(head_blobs.get(h.file_path, ""))
            if is_tree_copy_candidate(h, new_blob_ids, head_blobs)
            else None
        )
        if originals:
            copies.append((h.file_path, min(originals)))
        else:
            kept.append(h)
    return tuple(kept), tuple(copies)


def is_tree_copy_candidate(
    hunk: DiffHunk,
    new_blob_ids: dict[str, str],
    head_blobs: dict[str, str] | None = None,
) -> bool:
    """Whether `hunk` is an added whole file big enough to be worth matching
    against the head tree. With `head_blobs`, also require that the tree
    confirms the diff's own abbreviated blob id for this path. The caller
    uses the tree-free form to skip the tree fetch for PRs with nothing to
    match. Pure."""
    abbrev = new_blob_ids.get(hunk.file_path, "")
    if len(abbrev) < _MIN_BLOB_ABBREV:
        return False
    if head_blobs is not None and not head_blobs.get(hunk.file_path, "").startswith(abbrev):
        return False
    content = _whole_new_file_content(hunk)
    return content is not None and len(content) >= _MIN_DUPLICATE_CHARS


def split_oversized_hunks(
    hunks: tuple[DiffHunk, ...], max_hunk_chars: int,
) -> tuple[tuple[DiffHunk, ...], tuple[str, ...]]:
    """Partition hunks into (reviewable, oversized_paths).

    A hunk larger than one whole cohort cannot be reviewed: the planner
    refuses to truncate it (truncation corrupts the line anchors the
    hallucination filter depends on), so it becomes a solo cohort that
    `_oversized_cohort_failure` fails WITHOUT ever calling a model. That
    turned an unreviewable blob into three separate harms - a guaranteed
    cohort failure, a `partial_review` flag that suppressed the whole
    check, and an inflated `total_diff_chars` that split the rest of the
    diff into more cohorts than the wall-clock budget could run.

    Measured live: one generated `.json` rewritten by 22,602
    lines produced a 1,004,156-char hunk against a 48,000 cap. It cost
    cohorts 5 and 9 (auto-failed) AND cohorts 15-18 (budget exhausted,
    never attempted) - four healthy cohorts lost to one blob.

    Naming it here instead reuses the honest-omission channel
    `split_reviewable_hunks` already established: what Elder could not
    read is listed in the check summary rather than silently degrading
    the verdict for the paths it read fine.

    Per HUNK, not per path - a hand-edited hunk in a file that also
    carries a generated block still gets reviewed. Paths are deduped and
    order-preserving. A non-positive budget means unbounded, so a missing
    or misparsed config value can never drop the whole diff. Pure."""
    if max_hunk_chars <= 0:
        return hunks, ()
    kept: list[DiffHunk] = []
    oversized: dict[str, None] = {}
    for h in hunks:
        if len(h.body) > max_hunk_chars:
            oversized[h.file_path] = None
        else:
            kept.append(h)
    return tuple(kept), tuple(oversized)


# Compression of a hunk bigger than one cohort (#1747). Bounds keep one
# huge file from starving the rest of the diff of the 10-cohort backstop:
# a hunk is split only when its pieces fit `_MAX_SPLIT_PIECES`, and all
# splits in one diff share `_MAX_SPLIT_PIECES_TOTAL`. Anything beyond that
# is left whole for `split_oversized_hunks` to drop and NAME, as before.
_MAX_SPLIT_PIECES = 3
_MAX_SPLIT_PIECES_TOTAL = 6
_SPLIT_HEADER_RESERVE = 64
_SPLIT_OVERLAP_LINES = 3


def _is_context(raw: str) -> bool:
    return not raw.startswith(("+", "-", "\\"))


def _cursors(body: list[str], old_start: int, new_start: int) -> tuple[list[int], list[int]]:
    """Old and new line number BEFORE each body line (one extra at the end)."""
    old_at, new_at = [old_start], [new_start]
    for raw in body:
        o, n = old_at[-1], new_at[-1]
        if raw.startswith("\\"):
            pass
        elif raw.startswith("+"):
            n += 1
        elif raw.startswith("-"):
            o += 1
        else:
            o += 1
            n += 1
        old_at.append(o)
        new_at.append(n)
    return old_at, new_at


def _overlap_start(body: list[str], start: int, first: bool) -> int:
    """Index where a piece beginning at `start` really starts: up to
    `_SPLIT_OVERLAP_LINES` preceding CONTEXT lines are repeated (never for
    the first piece)."""
    head = start
    if not first:
        while (
            head > 0 and start - head < _SPLIT_OVERLAP_LINES
            and _is_context(body[head - 1])
        ):
            head -= 1
    return head


def _piece_end(body: list[str], head: int, start: int, max_chars: int) -> int:
    """Greedy end index so the piece stays within `max_chars`; a
    no-newline marker always rides with the line before it."""
    size = _SPLIT_HEADER_RESERVE + sum(len(x) + 1 for x in body[head:start])
    end = start
    while end < len(body):
        cost = len(body[end]) + 1
        if size + cost > max_chars and not body[end].startswith("\\"):
            break
        size += cost
        end += 1
    return end


def _build_piece(
    hunk: DiffHunk, body: list[str], cursors: tuple[list[int], list[int]],
    head: int, start: int, end: int,
) -> DiffHunk:
    """One piece over `body[head:end]` with a recomputed `@@` header; only
    lines in `start:end` count as added (the overlap is context)."""
    old_at, new_at = cursors
    chunk = body[head:end]
    old_n = sum(1 for x in chunk if x.startswith("-") or _is_context(x))
    new_n = sum(1 for x in chunk if x.startswith("+") or _is_context(x))
    old_start = max(old_at[head] - (1 if old_n == 0 else 0), 0)
    new_start = max(new_at[head] - (1 if new_n == 0 else 0), 1)
    header = f"@@ -{old_start},{old_n} +{new_start},{new_n} @@"
    added = frozenset(new_at[i] for i in range(start, end) if body[i].startswith("+"))
    return DiffHunk(
        file_path=hunk.file_path, new_start=new_at[head], new_lines=added,
        body="\n".join([header, *chunk]),
    )


def _split_one_hunk(
    hunk: DiffHunk, max_chars: int, max_pieces: int,
) -> tuple[DiffHunk, ...] | None:
    """Cut `hunk` at line boundaries into pieces of at most `max_chars`
    with recomputed headers; `None` when it cannot be done within
    `max_pieces` (or one line alone exceeds the budget).

    Every line lands in exactly one piece, so every added line stays
    anchored: `new_lines` of the pieces partition the original's. Up to
    `_SPLIT_OVERLAP_LINES` trailing CONTEXT lines of a piece are repeated
    at the head of the next one (context only, never counted as added)."""
    lines = diff_lines(hunk.body)
    m = _OLD_SIDE_RE.match(lines[0]) if lines else None
    if m is None:
        return None
    body = lines[1:]
    # A zero old count names the line BEFORE the change, so the first old
    # line the cursor walks is one further on.
    first_old = int(m.group(1)) + (1 if m.group(2) == "0" else 0)
    cursors = _cursors(body, first_old, hunk.new_start)
    pieces: list[DiffHunk] = []
    start = 0
    while start < len(body):
        head = _overlap_start(body, start, first=not pieces)
        end = _piece_end(body, head, start, max_chars)
        if end == start or len(pieces) >= max_pieces:
            return None
        pieces.append(_build_piece(hunk, body, cursors, head, start, end))
        start = end
    return _checked(pieces, max_chars)


_NEW_SIDE_START_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


def split_hunk_text(
    path: str, body: str, max_chars: int, max_pieces: int,
) -> tuple[str, ...] | None:
    """`body` cut at line boundaries into hunk texts of at most `max_chars`,
    each with a recomputed `@@` header, by the same rules as
    `split_large_hunks` (grug#2164). `None` when the header does not parse
    or the cut needs more than `max_pieces` pieces (or one line alone is
    over the budget). Pure."""
    m = _NEW_SIDE_START_RE.match(body)
    if not path or m is None or int(m.group(1)) < 1:
        return None
    hunk = DiffHunk(file_path=path, new_start=int(m.group(1)), new_lines=frozenset(), body=body)
    pieces = _split_one_hunk(hunk, max_chars, max_pieces)
    return None if pieces is None else tuple(piece.body for piece in pieces)


def _checked(pieces: list[DiffHunk], max_chars: int) -> tuple[DiffHunk, ...] | None:
    ok = bool(pieces) and all(len(p.body) <= max_chars for p in pieces)
    return tuple(pieces) if ok else None


def split_large_hunks(
    hunks: tuple[DiffHunk, ...], max_hunk_chars: int,
) -> tuple[tuple[DiffHunk, ...], tuple[str, ...]]:
    """Compress hunks over `max_hunk_chars` into line-anchored pieces
    (#1747), returning (hunks, split_paths).

    Run BEFORE `split_oversized_hunks`: a hunk that splits within the
    bounds above is read in full, in place and in order; one that does
    not is returned unchanged so `split_oversized_hunks` drops it and the
    path is named as not read. Nothing is ever truncated. A non-positive
    budget is a no-op. Pure."""
    if max_hunk_chars <= 0:
        return hunks, ()
    out: list[DiffHunk] = []
    split_paths: dict[str, None] = {}
    spare = _MAX_SPLIT_PIECES_TOTAL
    for h in hunks:
        pieces = None
        if len(h.body) > max_hunk_chars:
            pieces = _split_one_hunk(h, max_hunk_chars, min(_MAX_SPLIT_PIECES, spare))
        if pieces is None:
            out.append(h)
            continue
        spare -= len(pieces)
        split_paths[h.file_path] = None
        out.extend(pieces)
    return tuple(out), tuple(split_paths)


def fit_hunks_to_cohorts(
    hunks: tuple[DiffHunk, ...], max_hunk_chars: int, *, drop_oversized: bool = True,
) -> tuple[tuple[DiffHunk, ...], tuple[str, ...], tuple[str, ...]]:
    """The one place a diff's hunks are made cohort-sized (#1747), shared by
    the live dispatch path and the replay harness so they cannot drift.

    Returns (hunks, split_paths, oversized_paths): hunks over the budget are
    split into line-anchored pieces when that fits the bounds
    (`split_large_hunks`); whatever still does not fit is removed and named
    in `oversized_paths` (`split_oversized_hunks`), never truncated. Live
    review drops them; a caller that must refuse the whole case instead (the
    replay harness) passes `drop_oversized=False` to keep them in place. Pure."""
    split, split_paths = split_large_hunks(hunks, max_hunk_chars)
    kept, oversized = split_oversized_hunks(split, max_hunk_chars)
    return (kept if drop_oversized else split), split_paths, oversized


def added_lines(hunk: DiffHunk) -> list[tuple[int, str]]:
    """New-side (lineno, text) for each ADDED line in a hunk.

    Unified-diff walk: advance only on added/context lines. Annotation
    lines (backslash + " No newline at end of file") never advance. A raw
    line starting with ``+`` is always an addition (including content that
    itself begins with ``++``) - do not special-case ``+++`` as a header
    inside the hunk body (file headers live outside DiffHunk.body).
    """
    out: list[tuple[int, str]] = []
    lineno = hunk.new_start
    for raw in diff_lines(hunk.body):
        if raw.startswith(("@@", chr(92))):
            continue  # header / no-newline marker - no new-side advance
        if raw.startswith("+"):
            out.append((lineno, raw[1:]))
            lineno += 1
        elif raw.startswith("-"):
            continue
        else:
            lineno += 1  # context (leading space or empty)
    return out


def pre_change_aliases(hunk: DiffHunk, new_line: int) -> frozenset[int]:
    """Pre-change numbers a model may have written for head line `new_line`.

    grug#1398: the model sees the raw hunk (`@@ -a,b +c,d @@`) and sometimes
    quotes a line by its OLD-side number instead of the head-commit number
    the finding is anchored to. This walks the hunk's old-to-new line map
    and returns, for `new_line`:

      - its old-side number (a context line), or the old line an added
        line was inserted before (the old cursor at that point);
      - the header-offset number `new_line - c + a`, the number a model
        gets when it counts down from the old start over every shown line.

    Empty when `new_line` is not a new-side line of this hunk, or when the
    header does not parse. Each alias differs from `new_line` (a number
    equal to the head line needs no rewrite)."""
    lines = diff_lines(hunk.body)
    m = _OLD_SIDE_RE.match(lines[0]) if lines else None
    if m is None:
        return frozenset()
    old_start = int(m.group(1))
    old_cursor, new_cursor = old_start, hunk.new_start
    found: set[int] = set()
    for raw in lines[1:]:
        if raw.startswith(chr(92)):
            continue
        if raw.startswith("-"):
            old_cursor += 1
            continue
        if new_cursor == new_line:
            found.add(old_cursor)
            found.add(new_line - hunk.new_start + old_start)
            break
        if not raw.startswith("+"):
            old_cursor += 1
        new_cursor += 1
    found.discard(new_line)
    found.discard(0)
    return frozenset(found)


def parse_diff(unified_diff: str) -> tuple[DiffHunk, ...]:
    """Parse a unified diff into structured hunks.

    Pure: no logging, no IO. Empty input → empty tuple. Binary file
    blocks produce no hunks. Pure renames (no @@ block) produce no
    hunks. The new path is used as `file_path` for rename+edit cases."""
    if not unified_diff:
        return ()

    lines = diff_lines(unified_diff)
    hunks: list[DiffHunk] = []
    current_file: str | None = None
    binary_skip = False
    deletion_skip = False
    i = 0

    while i < len(lines):
        line = lines[i]

        if line.startswith("diff --git "):
            m = _DIFF_GIT_RE.match(line)
            if not m:
                # `diff --git` header that doesn't match the standard
                # `a/<old> b/<new>` shape — refuse to silently swallow.
                # Earlier behavior set `current_file=None`, which
                # silently dropped every subsequent hunk in this file:
                # the LLM saw nothing, evaluate_diff returned a clean
                # "success" verdict — a false pass. Raise instead so
                # the caller treats this as parse_failed.
                raise DiffParseError(
                    f"malformed `diff --git` header at line {i + 1}: "
                    f"{line!r}"
                )
            # Default to the post-rename / 'b/' side; +++ overrides
            # below if it disagrees (e.g. mode-only files have no +++).
            current_file = m.group(2)
            binary_skip = False
            deletion_skip = False
            i += 1
            continue

        if _BINARY_RE.match(line):
            binary_skip = True
            i += 1
            continue

        if line.startswith("+++ "):
            m = _NEW_FILE_RE.match(line)
            if m and m.group(1) == "/dev/null":
                # File deletion. Hunks follow with `@@ ... +0,0 @@`
                # (new-side start = 0). There's nothing on the new
                # side to review — skip the hunk block entirely.
                # Without this, DiffHunk.__post_init__ asserts on
                # new_start >= 1 and parse_diff crashes on real
                # GitHub-emitted deletion diffs.
                deletion_skip = True
            elif m:
                current_file = m.group(1)
            i += 1
            continue

        if binary_skip or deletion_skip or current_file is None:
            i += 1
            continue

        if line.startswith("@@"):
            m = _HUNK_HEADER_RE.match(line)
            if not m:
                # Malformed @@ header — refuse to silently skip. A
                # garbled hunk header is most likely a parser drift
                # (GitHub format change) or upstream-fetcher corruption.
                # Silently skipping let every hunk in the PR vanish
                # → evaluate_diff returned clean success → false pass.
                # Caller catches DiffParseError → advisory neutral.
                raise DiffParseError(
                    f"malformed `@@` hunk header at line {i + 1}: {line!r}"
                )
            new_start = int(m.group(2))
            # The header's line counts (a missing count means 1) say where
            # the body ends; inlined because parse_diff is attested pure.
            old_remaining = int(m.group(1)) if m.group(1) is not None else 1
            new_remaining = int(m.group(3)) if m.group(3) is not None else 1
            if new_start == 0:
                # A zero START is only legal with a zero COUNT: `+0,0`.
                # `+0,N` / a bare `+0` (implied count 1) are malformed -
                # fall through to fail loudly rather than silently
                # swallowing hunks (FLINT PR #580).
                if m.group(3) != "0":
                    raise DiffParseError(
                        f"malformed zero-start hunk header at line {i + 1}: {line!r}"
                    )
                # `+0,0` — the change leaves NOTHING on the new side to
                # review. `+++ /dev/null` deletions are skipped above, but
                # a file EMPTIED to zero bytes keeps its `+++ b/<path>`
                # line and still emits `@@ -1,N +0,0 @@` (GitHub does this
                # for truncate-to-empty commits). Consume the hunk body and
                # move on, exactly like the deletion case.
                i += 1
                while i < len(lines):
                    hline = lines[i]
                    if hline.startswith(_HUNK_BOUNDARY_PREFIXES):
                        break
                    if old_remaining <= 0 and hline.startswith(("--- ", "+++ ")):
                        break  # the body is spent: a file header follows
                    if hline.startswith(("-", " ")) or hline == "":
                        old_remaining -= 1
                    i += 1
                continue
            # Walk the hunk body collecting added + context-with-removed
            # lines. Body capture starts at the @@ header so the LLM
            # gets full context.
            body_lines: list[str] = [line]
            new_lines_set: set[int] = set()
            new_cursor = new_start
            i += 1
            while i < len(lines):
                hline = lines[i]
                if hline.startswith(_HUNK_BOUNDARY_PREFIXES):
                    break
                if (
                    old_remaining <= 0 and new_remaining <= 0
                    and hline.startswith(("--- ", "+++ "))
                ):
                    # Both sides are spent, so this is a file header of a
                    # diff with no `diff --git ` line, not hunk content.
                    break
                body_lines.append(hline)
                if hline.startswith("+"):
                    new_lines_set.add(new_cursor)
                    new_cursor += 1
                    new_remaining -= 1
                elif hline.startswith("-"):
                    old_remaining -= 1  # removed — no new-side advance
                elif hline.startswith("\\"):
                    # `\ No newline at end of file` — a unified-diff
                    # annotation, NOT a content line. Including it in
                    # the cursor advance shifts every subsequent +line's
                    # number by 1, so the hallucination filter would
                    # then reject real findings as "outside the diff."
                    pass
                else:
                    # Context line. Advance the new cursor; don't mark
                    # as reviewable since it wasn't changed.
                    new_cursor += 1
                    old_remaining -= 1
                    new_remaining -= 1
                i += 1
            hunks.append(
                DiffHunk(
                    file_path=current_file,
                    new_start=new_start,
                    new_lines=frozenset(new_lines_set),
                    body="\n".join(body_lines),
                )
            )
            continue

        i += 1

    return tuple(hunks)


@dataclass(frozen=True, slots=True)
class FileChange:
    """One file's place in a diff: its status and how many lines moved.

    `status` is "added", "removed", "renamed" or "modified". `similarity`
    is git's rename similarity (0-100), None when the diff gives none.
    `added`/`removed` count content lines, not headers."""

    path: str
    status: str
    previous_path: str | None
    similarity: int | None
    added: int
    removed: int


_SIMILARITY_RE = re.compile(r"^similarity index (\d+)%$")


def _first(lines: list[str], prefix: str) -> str | None:
    """The rest of the first line starting with `prefix`, or None."""
    return next((ln[len(prefix):] for ln in lines if ln.startswith(prefix)), None)


def _block_header(
    lines: list[str], old: str, new: str,
) -> tuple[str, str | None, int | None, str, int]:
    """(status, previous path, similarity, new path, index of the first
    hunk line) from one file block's extended header."""
    start = next((i for i, ln in enumerate(lines) if ln.startswith("@@")), len(lines))
    header = lines[:start]
    previous = _first(header, "rename from ")
    status = (
        "added" if _first(header, "new file mode") is not None
        else "removed" if _first(header, "deleted file mode") is not None
        else "renamed" if previous is not None
        else "modified"
    )
    sim = next((m for m in map(_SIMILARITY_RE.match, header) if m), None)
    target = _NEW_FILE_RE.match("+++ " + (_first(header, "+++ ") or "/dev/null"))
    if target and target.group(1) != "/dev/null":
        new = target.group(1)
    return status, previous, int(sim.group(1)) if sim else None, new, start


def file_changes(unified_diff: str) -> tuple[FileChange, ...]:
    """Per-file status and line counts, in diff order.

    Unlike `parse_diff`, deleted files and pure renames are kept: a check
    that asks what a diff removed has to see them. Pure; a block without a
    `diff --git` header is skipped, never raised on, since `parse_diff`
    already refuses malformed input on the same text."""
    out: list[FileChange] = []
    for block in re.split(r"(?m)^(?=diff --git )", unified_diff or ""):
        lines = diff_lines(block)
        m = _DIFF_GIT_RE.match(lines[0]) if lines else None
        if not m:
            continue
        old = m.group(1)
        status, previous, similarity, new, start = _block_header(lines[1:], old, m.group(2))
        body = lines[1 + start:]
        added = sum(1 for line in body if line.startswith("+"))
        removed = sum(1 for line in body if line.startswith("-"))
        path = old if status == "removed" else new
        out.append(FileChange(path, status, previous, similarity, added, removed))
    return tuple(out)


def deleted_file_hunks(unified_diff: str) -> tuple[DiffHunk, ...]:
    """Whole-file deletion evidence, with no line anchors on the new side."""
    out: list[DiffHunk] = []
    for block in re.split(r"(?m)^(?=diff --git )", unified_diff):
        lines = diff_lines(block)
        paths = _DIFF_GIT_RE.match(lines[0]) if lines else None
        if not paths:
            continue
        status, _, _, _, start = _block_header(lines[1:], *paths.groups())
        body = lines[start + 1:]
        header = _HUNK_HEADER_RE.match(body[0]) if body else None
        if not header or status != "removed" or header[2] != "0" or header[3] != "0":
            continue
        removed = [line for line in body[1:] if not line.startswith("\\ No newline")]
        if len(removed) == int(header[1] or 1) and all(line.startswith("-") for line in removed):
            out.append(DiffHunk(paths[1], 1, frozenset(), "\n".join(body)))
    return tuple(out)
