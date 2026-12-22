"""Finding deduplication across `synchronize` pushes (#189).

When a developer pushes new commits to an open PR, the Elder persona
re-reviews the whole diff and would re-post every finding — flooding
the PR with duplicate inline comments on lines that haven't changed.
This module dedups: a finding already commented on an UNCHANGED line is
skipped; a finding on a moved/changed line (different line number) is
treated as NEW and re-posted.

The dedup key is (file, line, rule_name) — exactly the AC's
(file, line_range, rule_name). Two consequences fall out of including
`line` in the key, both desired:
  - moved-line detection: a finding whose line shifted has a different
    key → not matched → re-posted as new.
  - same-line-different-rule: two distinct rules can both comment one
    line; only the exact (line, rule) pair dedups.

Prior Grug findings are identified by a hidden HTML-comment marker
appended to each inline-comment body (`rule_marker`). A thread that stands
for one finding reported on several lines (#2307) also carries those lines
in a second marker (`lines_marker`), and every listed line counts as
commented. The marker is
invisible in GitHub's rendered web view (so it doesn't clutter the
developer's PR) AND preserved verbatim in the REST `body` field — which
is the surface dedup actually reads (`_fetch_pr_review_comments`).
Parsing our OWN marker — not scraping human-readable markdown — keeps
the rule extraction unambiguous and robust to body-format changes. A PR
comment without the marker is a human comment and contributes no key.

Known limitations (accepted for v1):
  - Reintroduced finding: if a bug is fixed (Grug's comment goes
    outdated → GitHub nulls its `line` → skipped by the line-None
    guard) then later reintroduced at the SAME line number with the
    comment somehow still line-bound, dedup would suppress the
    re-report. The line-None skip covers the common fix-then-shift
    case; identical-line reintroduction is a rare under-report (a
    missed comment, not a flood — the safe direction). A recency-
    bounded horizon (dedup only vs the most recent completed review)
    would close it; deferred.
  - The marker is invisible in the rendered PR view, but GitHub email
    digests send raw markdown, so `<!-- grug-rule:NAME -->` can appear
    as a trailing line of text in notification emails. Minor noise,
    accepted as the cost of robust (non-markdown-scraping) dedup.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from personas.code_reviewer.persona import Finding

# Hidden machine-readable marker carrying the rule name. GitHub renders
# HTML comments invisibly, so it doesn't clutter the developer's view.
_MARKER_RE = re.compile(r"<!--\s*grug-rule:([A-Za-z0-9_-]+)\s*-->")
_COMPLEXITY_FUNCTION_RE = re.compile(
    r"<!--\s*grug-complexity-function:([A-Za-z0-9_-]+)\s*-->"
)
# The lines a grouped thread stands for (#2307). Read only as the body's very
# last marker, so a message that quotes one cannot list lines.
_LINES_RE = re.compile(r"<!-- grug-lines:(\d+(?:,\d+)*) -->\s*\Z")
# Threads posted before the marker above existed carry only the scanner's
# fixed message. Without this fallback the first push after deploy re-flags
# every function those threads already named (the duplicate this dedup was
# built to stop). It matches the exact scanner phrasing, not any mention of a
# function in prose, so a stray name in an LLM body cannot pose as identity.
_LEGACY_COMPLEXITY_MESSAGE_RE = re.compile(
    r"Function `([A-Za-z0-9_-]+)` too tangled -- "
)


def rule_marker(rule_name: str) -> str:
    """The hidden marker to append to an inline-comment body so a later
    synchronize can recognise this comment as a Grug finding for `rule`."""
    return f"<!-- grug-rule:{rule_name} -->"


def parse_rule(body: str) -> str | None:
    """Extract the rule name from a comment body's marker, or None if
    the comment carries no Grug marker (i.e. a human comment).

    Returns the LAST marker match: `_inline_comment_body` always appends
    the real marker at the very end, so if a finding's message text
    happens to quote a literal `<!-- grug-rule:X -->` (e.g. Elder
    flagging a prior comment), the trailing real marker still wins."""
    matches = _MARKER_RE.findall(body or "")
    return matches[-1] if matches else None


def lines_marker(lines: tuple[int, ...]) -> str:
    """The hidden marker naming every line a grouped thread stands for."""
    return f"<!-- grug-lines:{','.join(str(n) for n in lines)} -->"


def listed_lines(body: str, *, shift: int = 0) -> tuple[int, ...]:
    """The lines a grouped thread's body lists, each moved by `shift`, or ()
    for a thread that stands for its own line only."""
    match = _LINES_RE.search(body or "")
    if match is None:
        return ()
    return tuple(int(n) + shift for n in match.group(1).split(","))


def lines_of_thread(comment: Mapping[str, Any], anchor: int) -> tuple[int, ...]:
    """`anchor` plus every line the thread's first comment lists.

    `comment` is a GraphQL review comment. The listed lines are the numbers
    at the commit the comment was posted on, so when GitHub has moved the
    anchor since, they move by the same amount."""
    line, original = comment.get("line"), comment.get("originalLine")
    shift = int(line) - int(original) if line and original else 0
    return (anchor, *listed_lines(comment.get("body") or "", shift=shift))


def finding_lines(finding: Finding) -> tuple[int, ...]:
    """The line a finding's thread sits on, then each line it stands for."""
    return tuple(dict.fromkeys((finding.line, *finding.reported_lines)))


def finding_keys(finding: Finding) -> tuple[str, ...]:
    """The `finding_key` of every line in `finding_lines`."""
    return tuple(
        finding_key(finding.file, n, finding.rule_name) for n in finding_lines(finding)
    )


def finding_key(file: str, line: int, rule: str) -> str:
    """Canonical dedup key. `rule@file:line` — stable, human-readable
    in logs, unique per (file, line, rule) triple, only ever used for
    set membership (never re-parsed, so a `:` in a path is harmless).

    Both sides build the key via THIS function, so they agree as long as
    `rule` agrees. The prior side gets `rule` from the marker regex
    (`[A-Za-z0-9_-]+`); `code_review_prompt.ReviewRule` enforces the
    same charset on every real rule name, so they match. A hallucinated
    LLM rule outside that charset would mismatch — which fails SAFE
    (posts a duplicate comment, never skips a real finding)."""
    return f"{rule}@{file}:{line}"


def prior_keys_from_comments(comments: list[dict]) -> set[str]:
    """Build the set of finding-keys already posted, from the PR's
    review comments. Each comment dict carries `path`, `line`, `side`,
    `body` (the GitHub PR-review-comment shape). Comments are skipped
    when they: lack a usable `line` (file-level / outdated comments
    report `line: null`) or `path`; are LEFT-side (Grug only ever posts
    RIGHT-side new-file comments, so a LEFT comment with a coincidental
    marker is not ours); lack a Grug marker; or carry a non-numeric
    `line` (malformed payload). Every skip biases toward a SMALLER key
    set → post-extra, never skip-a-real-finding."""
    keys: set[str] = set()
    for c in comments:
        path = c.get("path")
        if path is None:
            continue
        if c.get("side", "RIGHT") == "LEFT":  # see docstring: not ours
            continue
        rule = parse_rule(c.get("body", ""))
        if rule is None:
            continue
        # GitHub clears `line` when a push moves or edits the anchor, while
        # preserving `original_line`. Outdated comments must not suppress
        # line-keyed re-reports on a changed file (#1897), but high-complexity
        # function identity still applies across anchor moves (#1145).
        line = c.get("line")
        if rule == "high-complexity" and (line is not None or c.get("original_line") is not None):
            body = c.get("body", "") or ""
            function_match = (
                _COMPLEXITY_FUNCTION_RE.search(body)
                or _LEGACY_COMPLEXITY_MESSAGE_RE.search(body)
            )
            if function_match:
                keys.add(complexity_function_key(path, function_match.group(1)))
        if line is None:
            continue
        try:
            line_int = int(line)
        except (TypeError, ValueError):
            # Malformed comment dict — don't let it escape best-effort
            # dedup (the caller only catches httpx errors).
            continue
        keys.add(finding_key(path, line_int, rule))
        # A multi-line suggestion (#1759) anchors a span and GitHub reports
        # its LAST line as `line`; the finding sits anywhere inside it.
        start = c.get("start_line") or c.get("original_start_line")
        if isinstance(start, int) and 0 < line_int - start < 6:
            keys.update(finding_key(path, n, rule) for n in range(start, line_int))
        # A grouped thread (#2307) stands for every line it lists. Those are
        # numbers at the commit it was posted on; they move with the anchor.
        original = c.get("original_line")
        shift = line_int - original if isinstance(original, int) else 0
        keys.update(
            finding_key(path, n, rule)
            for n in listed_lines(c.get("body") or "", shift=shift)
        )
    return keys


def dedup_findings(
    findings: tuple[Finding, ...], prior_keys: frozenset[str] | set[str],
) -> tuple[Finding, ...]:
    """Drop findings whose (file, line, rule) key is already present in
    `prior_keys` (a Grug comment exists on that exact line for that
    rule). Returns the findings to post as NEW inline comments."""
    return tuple(
        f for f in findings
        if finding_key(f.file, f.line, f.rule_name) not in prior_keys
        and not (
            f.complexity_function
            and complexity_function_key(f.file, f.complexity_function) in prior_keys
        )
    )


def complexity_function_key(file: str, function: str) -> str:
    """Stable complexity identity for the same named function across pushes."""
    return f"complexity-function@{file}:{function}"
