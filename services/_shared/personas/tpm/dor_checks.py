"""Static DoR checks for PR bodies.

Ported from scripts/tpm.py with the bullet-count regex tightened per
empty grug issue #20: empty `- [ ]` placeholders no longer count toward the
>=3 minimum (security: an unfilled template should NOT pass). Text inside
HTML comments counts for nothing either (#1330): a template's guidance and
example bullets live in comments the rendered PR never shows.

9 checks (per PRD #21 + memory `feedback_health_endpoint_standard`):
  why          - ## Why >=5 words
  acceptance   - ## Acceptance criteria (or ## Test plan) >=3 NON-EMPTY bullets
  estimate     - Size: XS|S|M|L|XL anywhere in body
  scope-fence  - ## Out of scope present
  issue-link   - Refs #N / Refs owner/name#N / Part of #N / closes #N ... (advisory)
  loom-footer  - a Loom-ticket PR carries the Loom audit footer (advisory)
  linked-issue-completeness - linked issue(s) have all non-exempt checkboxes ticked or evidenced
  linked-issue-epic - every ticket the PR names is an epic or belongs to one (grug#1034)
  in-scope     - all changed files trace to the linked issue's scope (advisory)
  open-box      - no unticked checkbox anywhere in the PR text (advisory)
  operator-hold - no unticked `## Operator steps before merge` step or do-not-merge box
  plan          - optional `## Plan` section accepted (skipped pass when absent)
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from personas.tpm.ticket_compliance import strip_code_spans
from personas.tpm.in_scope import check_in_scope
from personas.tpm.sibling_evidence import SiblingFetcher, delivered_criteria


log = logging.getLogger("grug.persona.tpm.dor_checks")


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str
    # True when the check was NOT actually evaluated and passed by
    # fail-open (#782: linked issue could not be fetched, or no fetcher
    # was wired). A skipped check never blocks - fail-open is the whole
    # point - but the rollup must not count it as a pass either: a title
    # reading "all 6 checks" over a check that never ran is a lie the
    # required_status_checks context then repeats to the merge button.
    skipped: bool = False

    def __post_init__(self) -> None:
        # Skipped implies passed: fail-open is by definition a pass that
        # was not earned. A failed-AND-skipped result has no meaning and
        # would render as both `fail` and `skipped` in the same row.
        if self.skipped and not self.passed:
            raise ValueError(
                f"CheckResult {self.name!r} incoherent: skipped=True requires passed=True",
            )


# Bullet pattern that REQUIRES non-empty content after marker (closes #20).
# Two branches: checkbox-then-content, OR no-checkbox + not-a-bracket-char.
# Matches: `- [x] foo`, `- [ ] foo`, `- foo`. Rejects: `- [ ]`, `- `, `- [x]`.
_BULLET_PAT = re.compile(
    r"^[ \t]*-[ \t]+(?:\[[ x]\][ \t]+\S|(?!\[)\S)",
    re.MULTILINE,
)
# An HTML comment, or an unclosed one running to the end of the body: GitHub
# hides both on the rendered PR, so neither is content the author wrote (#1330).
# Code is matched first and kept: a `<!--` quoted in backticks or a fence is
# literal text, and an unclosed one there must not swallow the rest of the body.
_HTML_COMMENT_PAT = re.compile(
    r"(?P<code>```.*?(?:```|\Z)|`[^`\n]+`)|<!--.*?(?:-->|\Z)", re.DOTALL,
)
# A line that is only a list marker, optionally with an empty or ticked box:
# `-`, `*`, `- [ ]`, `- [x]`. The template's placeholder, not a word of text.
_PLACEHOLDER_LINE_PAT = re.compile(r"^[ \t]*[-*+][ \t]*(?:\[[ xX]\][ \t]*)?$", re.MULTILINE)
# A line holding only the size label (`**Size:** S`, or bare `Size:` once its
# comment is gone). Templates put it after the last section, so it lands in
# `## Out of scope`; it is the estimate, not a fence.
_SIZE_LINE_PAT = re.compile(
    r"^[ \t]*[*_]*Size[*_]*:?[*_]*[ \t]*(?:XS|S|M|L|XL)?[*_]*[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# Match `## Heading` only -- NOT `### Sub`. Earlier `##+` ate H3+
# headings as section dividers, so any H3 inside `## Acceptance
# criteria` truncated the section to empty and the bullet check failed
# on legitimate PR bodies. Closes #45.
_SECTION_PAT = re.compile(r"^##(?!#)\s+(.+?)\s*$", re.MULTILINE)
# Seer MED on PR #40 -- earlier `(?:Size:?\s*)?` made the prefix
# OPTIONAL, so a body like "use the M&Ms" would match `M` and falsely
# satisfy the estimate check. Require an explicit `Size` token followed
# by punctuation/whitespace/markdown-emphasis (`:` `**` `_` etc.) and
# then the value. Prefix `(?:^|[^A-Za-z])` stops `mySize` from matching.
_SIZE_PAT = re.compile(
    r"(?:^|[^A-Za-z])Size[:\s\*_]+(XS|S|M|L|XL)\b",
    re.IGNORECASE,
)
# Accept the closing keywords + reference keywords + bare `#N` at line
# start (the legacy gate's behavior). Codex post-review #49 -- earlier
# regex regressed valid PR bodies using `Refs #N` / `Blocked by #N`.
# #1214: a keyword may also name the ticket as `owner/name#N` - lane PRs
# write `Refs owner/name#N`, and some operators never use a closing
# keyword because a ticket closes only after its boxes are ticked.
_ISSUE_LINK_PAT = re.compile(
    r"(?:\b(?:closes|fixes|resolves|part\s+of|refs|relates\s+to|blocked\s+by)\s+"
    r"(?:[A-Za-z0-9][\w.-]*/[\w.-]+)?#\d+"
    r"|^\s*#\d+\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
# A Loom factory PR names its ticket, lane, and model in an audit footer so
# the dashboard can attribute the work later. Advisory only: the footer is
# an audit nicety, never a merge gate.
_LOOM_FOOTER_PAT = re.compile(r"^Loom ticket ", re.MULTILINE)
# The model the footer names (`..., model <name>`). Elder reads it to pick a
# reviewer of another model family (#1437).
_LOOM_FOOTER_MODEL_PAT = re.compile(
    r"^Loom ticket [^\n]*?,\s*model\s+([\w.:/-]+)", re.MULTILINE,
)
_LOOM_TICKET_REF_PAT = re.compile(
    r"\b(?:refs|part\s+of|fixes|closes)\s+quadseven/loom#\d+",
    re.IGNORECASE,
)

# Closing keywords per GitHub's spec: close(s|d)?, fix(es|ed)?, resolve(s|d)?
# followed by #N. Case-insensitive. Captures the issue number.
# v1 scope: same-repo only (Closes owner/repo#N is out of scope per #564).
_CLOSING_KEYWORD_PAT = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?)\s*:?\s+#(\d+)",
    re.IGNORECASE,
)

# Exempt-section regex copied VERBATIM from infra-public's
# check.issue-close-completeness.yml (commit cd83e57). JS webhook script vs
# this Python DoR check can't literally share the constant across runtimes,
# so it is duplicated with this cross-reference comment.
#
# Matches: out of scope | blocked by | reverse-if-wrong | candidate |
#          further notes | notes$
# Applied against the nearest preceding heading or bold-label line.
_EXEMPT_SECTION_PAT = re.compile(
    r"out of scope|blocked by|reverse-if-wrong|candidate|further notes|notes$",
    re.IGNORECASE,
)

# Type alias for the issue-fetcher callable injected into
# check_linked_issue_completeness. Returns the issue body string, or
# raises on fetch failure (network/auth/404).
IssueFetcher = Callable[[int], str]


def _heading_matches(heading: str, name: str) -> bool:
    """True if a `## ` heading IS the canonical `name`, tolerating a trailing
    qualifier separated by a non-word boundary.

    So `## Out of scope (=> #828)`, `## Test plan - manual`, and `## Why this
    matters` all match their canonical names, while `## Summarytext` does NOT --
    the char right after the name must be non-alphanumeric. This replaces the
    brittle exact-equality match that failed otherwise-correct PRs whose authors
    appended a parenthetical/qualifier to a required header.
    """
    h = heading.lower().strip()
    n = name.lower().strip()
    if h == n:
        return True
    return h.startswith(n) and len(h) > len(n) and not h[len(n)].isalnum()


def strip_html_comments(body: str) -> str:
    """`body` without its HTML comments (#1330).

    The Loom footer and agent-marker checks read the RAW body on purpose:
    their markers live in comments. Only the content checks strip them.
    """
    return _HTML_COMMENT_PAT.sub(lambda m: m.group("code") or "", body)


def _content_word_count(text: str) -> int:
    """Words in `text`, not counting placeholder-only lines (`-`, `- [ ]`)
    or a size-label line."""
    text = _SIZE_LINE_PAT.sub("", text)
    return len(_PLACEHOLDER_LINE_PAT.sub("", text).split())


def section_text(body: str, *names: str) -> str | None:
    """Return text under the first matching ## section, or None.

    Matches case-insensitively and tolerates a trailing qualifier on the heading
    (see `_heading_matches`); `names` provided in priority order. HTML comments
    are stripped first, so a `## Heading` inside one is no section and the
    guidance inside one is no content (#1330).
    """
    body = strip_html_comments(body)
    sections = list(_SECTION_PAT.finditer(body))
    for name in names:
        for i, m in enumerate(sections):
            if _heading_matches(m.group(1), name):
                start = m.end()
                end = sections[i + 1].start() if i + 1 < len(sections) else len(body)
                return body[start:end].strip()
    return None


def check_why(body: str) -> CheckResult:
    text = section_text(body, "Why", "Summary")
    if text is None:
        return CheckResult("why", False, "missing ## Why (or ## Summary) section")
    word_count = _content_word_count(text)
    if word_count < 5:
        return CheckResult(
            "why", False,
            f"## Why has {word_count} words; need >=5",
        )
    return CheckResult("why", True, f"## Why has {word_count} words")


def check_acceptance(body: str) -> CheckResult:
    # Track which heading name actually matched so the failure message
    # references the section the author used. external-review P2 on PR #40 --
    # earlier code always said "Acceptance criteria" even when only
    # "Test plan" was present, sending users hunting for a section that
    # doesn't exist.
    matched_name = "Acceptance criteria"
    text = section_text(body, "Acceptance criteria")
    if text is None:
        text = section_text(body, "Test plan")
        matched_name = "Test plan"
    if text is None:
        return CheckResult(
            "acceptance", False,
            "missing ## Acceptance criteria (or ## Test plan) section",
        )
    bullets = _BULLET_PAT.findall(text)
    if len(bullets) < 3:
        return CheckResult(
            "acceptance", False,
            f"## {matched_name} has {len(bullets)} non-empty bullets; need >=3",
        )
    return CheckResult("acceptance", True, f"{len(bullets)} bullets")


def check_estimate(body: str) -> CheckResult:
    m = _SIZE_PAT.search(strip_html_comments(body))
    if not m:
        return CheckResult(
            "estimate", False, "no Size: XS/S/M/L/XL in body",
        )
    size = m.group(1).upper()
    if size == "XL":
        return CheckResult(
            "estimate", False,
            "Size XL -- split into multiple PRs before review",
        )
    return CheckResult("estimate", True, f"Size: {size}")


def check_scope_fence(body: str) -> CheckResult:
    """`## Out of scope` must actually FENCE something - i.e. not be empty.

    This used to accept the heading alone, so pasting the template and leaving
    the section blank passed the gate: the same "an unfilled template should
    NOT pass" defect already fixed for bullets in #20 and enforced by
    `check_why`'s word floor. Scope-fence was the one check in this module
    still testing for presence rather than content. An empty fence is worse
    than no fence - it reads as the author having considered scope and found
    nothing to exclude.

    NON-EMPTY is the whole bar, deliberately. A first pass required 3+ words
    and the existing suite rejected it: `Deferred.` and `Not now.` are real
    answers to "what is out of scope", and a gate that demands padding gets
    padding. `## Why` earns its 5-word floor because a one-word why is never a
    why; a one-word fence often is a fence. A bare `-` placeholder is no word
    at all (#1330).
    """
    text = section_text(body, "Out of scope")
    if text is None:
        return CheckResult("scope-fence", False, "missing ## Out of scope section")
    words = _content_word_count(text)
    if not words:
        return CheckResult(
            "scope-fence", False,
            "## Out of scope is empty - name what this does NOT touch",
        )
    return CheckResult("scope-fence", True, f"## Out of scope has {words} words")


def check_plan(body: str) -> CheckResult:
    """An optional `## Plan` section, accepted, never required.

    The Rex briefs now teach crushers to write the plan into the PR body
    before the first code commit. Chief accepting it means: absent is a
    skipped pass (exactly like a fetcher that could not run, so the rollup
    never claims a check that did not happen), present with content is a
    pass, and an empty heading is a skipped pass too. No PR gains a failure
    from this check; requiring a plan stays the briefs' job, and the backlog
    scoreboard counts how often merged PRs carry one.
    """
    text = section_text(body, "Plan")
    if text is None or not _content_word_count(text):
        return CheckResult(
            "plan", True, "no ## Plan section; optional", skipped=True,
        )
    return CheckResult("plan", True, "## Plan present")


def check_issue_link(body: str) -> CheckResult:
    if _ISSUE_LINK_PAT.search(body):
        return CheckResult("issue-link", True, "issue link present")
    return CheckResult(
        "issue-link", False,
        "no issue link in body - any of these counts: `Refs #N`, "
        "`Refs owner/name#N`, `Part of #N`, `Relates to #N`, `Blocked by #N`, "
        "`closes #N` / `fixes #N` / `resolves #N`, or a bare `#N` line",
    )


def has_loom_footer(body: str) -> bool:
    """True when a line starts with the Loom audit footer (`Loom ticket ...`)."""
    return bool(_LOOM_FOOTER_PAT.search(body or ""))


def loom_footer_model(body: str) -> str | None:
    """The model the Loom audit footer names, or None when there is no footer
    or it names no model."""
    match = _LOOM_FOOTER_MODEL_PAT.search(body or "")
    return match.group(1).rstrip(".") if match else None


def check_loom_footer(body: str) -> CheckResult:
    if has_loom_footer(body):
        return CheckResult("loom-footer", True, "Loom audit footer present")
    if _LOOM_TICKET_REF_PAT.search(body):
        return CheckResult(
            "loom-footer", False,
            "references a quadseven/loom ticket but has no Loom audit footer "
            "(`Loom ticket ..., lane ..., model ...`) - the dashboard cannot "
            "attribute this PR to a model",
        )
    # Not skipped: the check DID run and found nothing to require. `skipped`
    # means "could not be evaluated" (#782), and marking every non-Loom PR
    # skipped would strip "all N checks" from nearly every Chief title.
    return CheckResult(
        "loom-footer", True, "not a Loom ticket PR; footer not required",
    )


def _scan_checklist(
    issue_body: str, *, max_chars: int | None = 100,
) -> tuple[list[str], int]:
    """Scan an issue body for checkbox criteria: (unchecked items, total items).

    Mirrors the algorithm in infra-public's check.issue-close-completeness.yml:
    - Heading lines (## ... or **bold**) toggle the exempt-section skip flag.
    - `- [ ]` / `* [ ]` (unchecked) and `- [x]` (checked) items under a
      non-exempt section are counted; only the unchecked ones are returned.
    - Items under an exempt heading/bold-label, and inside fenced code blocks,
      count for neither.

    `total` is what separates "every criterion is met" from "there were no
    criteria": with zero checkboxes nothing is unchecked either, and reading
    that as a pass is the vacuous-truth bug (zero of zero criteria met).

    Unchecked item texts are stripped and truncated to `max_chars`.
    """
    skipping = False
    in_fence = False
    open_items: list[str] = []
    total = 0
    for raw in issue_body.split("\n"):
        line = raw.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        # Heading or bold-label line: update exempt-section skip flag.
        if re.match(r"^#{1,6}\s+", line) or re.match(r"^\*\*[^*]+\*\*\s*$", line):
            label_text = line.replace("#", "").replace("*", "").strip()
            skipping = bool(_EXEMPT_SECTION_PAT.search(label_text))
            continue
        if skipping:
            continue
        # Unchecked checkbox item.
        if re.match(r"^[-*]\s+\[\s\]\s+", line):
            item_text = re.sub(r"^[-*]\s+\[\s\]\s+", "", line)
            open_items.append(item_text[:max_chars])
            total += 1
        elif re.match(r"^[-*]\s+\[[xX]\]\s+", line):
            total += 1
    return open_items, total


def unticked_boxes(issue_body: str) -> list[str]:
    """The unticked non-exempt boxes box proof requires, verbatim (#2265).

    The one public seam a pre-PR skeleton uses, so it can never quote a
    different set from the gate.
    """
    return _scan_checklist(issue_body or "", max_chars=None)[0]


def _met_by_siblings(
    number: int, open_items: list[str], issue_body: str,
    fetch_siblings: SiblingFetcher | None,
) -> dict[str, int]:
    """The open items a merged sibling PR delivered. A failed read is no
    evidence, which leaves the plain check (grug#1530)."""
    if fetch_siblings is None:
        return {}
    try:
        siblings = fetch_siblings(number)
    except Exception as exc:  # noqa: BLE001 - evidence must not change the check's fail-open
        log.warning(
            "linked_issue_siblings_fetch_failed",
            extra={"issue_number": number, "kind": type(exc).__name__},
        )
        return {}
    return delivered_criteria(open_items, siblings, issue_body)


def check_linked_issue_completeness(
    body: str,
    *,
    fetch_issue: IssueFetcher | None = None,
    fetch_siblings: SiblingFetcher | None = None,
) -> CheckResult:
    """Check that linked issues (via Closes/Fixes/Resolves #N) have all
    non-exempt acceptance/test checkboxes ticked, or delivered: quoted ticked
    with an `Evidence:` line in this body's `## Ticket evidence` (#2302), or
    its criterion met by a merged PR on the same ticket (`sibling_evidence`).

    This is the only check that needs IO (fetching the issue body). The fetcher
    is injected as a keyword arg so the parsing/scan logic stays unit-testable
    without a live GitHub call.

    Fetch failure (network/auth/404) fails OPEN (pass with a warning) -- a live
    GH API blip must never freeze merges repo-wide.
    """
    # Step 1: parse closing keywords from the PR body.
    #
    # Code spans stripped first: a keyword inside backticks is a MENTION, not
    # a claim, and GitHub does not close from `#N` inside code either. This is
    # the BLOCKING check, so its false positives cost the most - a PR body
    # explaining the gate by quoting `Closes #775` was blocked by the gate it
    # was documenting, having closed nothing.
    issue_numbers = [
        int(n) for n in _CLOSING_KEYWORD_PAT.findall(strip_code_spans(body))
    ]
    if not issue_numbers:
        return CheckResult(
            "linked-issue-completeness", True,
            "no linked issues (no Closes/Fixes/Resolves #N)",
        )

    # Step 2: if no fetcher is provided, fail open - and say so. Marked
    # `skipped` so the rollup title cannot count it as a pass (#782).
    if fetch_issue is None:
        log.warning(
            "linked_issue_completeness_no_fetcher",
            extra={"issue_numbers": issue_numbers},
        )
        return CheckResult(
            "linked-issue-completeness", True,
            f"linked issues #{issue_numbers} but no fetcher provided (fail-open)",
            skipped=True,
        )

    # Step 3: fetch each issue body and scan for unchecked items.
    failures: list[str] = []
    fetch_failures: list[int] = []
    no_criteria: list[int] = []
    delivered: list[str] = []
    evidenced: list[str] = []
    quotes = _quotes_by_ticket(body)
    for num in issue_numbers:
        try:
            issue_body = fetch_issue(num)
        except Exception as exc:
            # Fetch failure fails OPEN: pass with a warning.
            log.warning(
                "linked_issue_completeness_fetch_failed",
                extra={"issue_number": num, "error": str(exc)},
            )
            fetch_failures.append(num)
            continue
        unticked, total_items = _scan_checklist(issue_body, max_chars=None)
        mine = quotes.get(num, {})
        open_items = [i for i in unticked if mine.get(_norm_box(i)) != "evidence"]
        if len(open_items) < len(unticked):
            evidenced.append(f"#{num}: {len(unticked) - len(open_items)} quoted with evidence")
        met = _met_by_siblings(num, open_items, issue_body, fetch_siblings)
        if met:
            prs = sorted(set(met.values()))
            log.info(
                "linked_issue_criteria_met_by_siblings",
                extra={"issue_number": num, "criteria": len(met), "prs": prs},
            )
            delivered.append(f"#{num}: {len(met)} by {', '.join(f'#{p}' for p in prs)}")
        still_open = [item[:100] for item in open_items if item not in met]
        if still_open:
            items_str = "; ".join(still_open)
            failures.append(f"#{num}: {items_str}")
        elif total_items == 0:
            no_criteria.append(num)

    if failures:
        detail = "linked issue(s) have unchecked items: " + "; ".join(failures)
        return CheckResult("linked-issue-completeness", False, detail)

    delivery_note = (
        f"; criteria met by merged PRs ({'; '.join(delivered)})" if delivered else ""
    ) + (f"; open boxes delivered by this PR ({'; '.join(evidenced)})" if evidenced else "")

    # No failures found. An issue with NO checkbox criteria was not evaluated
    # either: nothing was unchecked because nothing was there to check, and
    # "all checkboxes ticked" over zero checkboxes is a lie. Pass
    # (blocking every PR that closes a prose issue is a policy change, not a
    # bug fix) but mark it `skipped`, so the rollup names it and drops it from
    # the "all N checks" claim.
    if no_criteria:
        checked = [n for n in issue_numbers if n not in no_criteria and n not in fetch_failures]
        detail = (
            f"linked issue(s) #{no_criteria} have no acceptance criteria to check "
            "(no checkboxes); nothing was verified"
        )
        if checked:
            detail += f"; #{checked} all checkboxes ticked"
        if fetch_failures:
            detail += f"; fetch failed for #{fetch_failures} (fail-open)"
        return CheckResult(
            "linked-issue-completeness", True, detail + delivery_note, skipped=True,
        )

    # If any fetches failed, we fail open (pass) but
    # mark the check `skipped`: a partly-fetched issue list was not fully
    # evaluated, and the rollup must not count it toward "all N checks".
    if fetch_failures:
        return CheckResult(
            "linked-issue-completeness", True,
            f"linked issues #{issue_numbers} checked; "
            f"fetch failed for #{fetch_failures} (fail-open){delivery_note}",
            skipped=True,
        )

    return CheckResult(
        "linked-issue-completeness", True,
        f"linked issue(s) #{issue_numbers} all checkboxes ticked{delivery_note}",
    )


@dataclass(frozen=True)
class IssueFacts:
    """What `check_linked_issue_in_epic` needs to know about one issue."""

    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    sub_issue_count: int
    parent_number: int | None
    is_pull_request: bool = False
    # `owner/name` of the native parent, which may differ from the issue's own
    # repository. Empty without a parent, or when GitHub's answer names none.
    parent_repo: str = ""


IssueFactsFetcher = Callable[[int], IssueFacts]

# The tickets a PR names: closing keywords plus the two reference forms that
# point at the work item rather than merely something nearby. `Blocked by` and
# `Relates to` are deliberately left out: they name OTHER work, and requiring an
# epic of a blocker would make one orphan block every PR that mentions it.
_TICKET_REF_PAT = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?|refs|part\s+of)\s+#(\d+)",
    re.IGNORECASE,
)

# The body forms of epic membership that the hunt collector already reads
# (`path/to/collect_backlog.py`): a line reading
# `Part of #N` or `Parent #N`, optionally as a list item, or a `## Parent`
# heading. A native sub-issue link is the other form and is read separately.
_BODY_PARENT_PAT = re.compile(
    r"^\s*(?:[-*]\s+)?(?:part\s+of|parent:?)\s+(?:[\w.-]+/[\w.-]+)?#\d+"
    r"|^\s*##\s*parent\b",
    re.IGNORECASE | re.MULTILINE,
)


def is_epic(facts: IssueFacts) -> bool:
    """An epic is a root: labelled `epic`, titled `Epic: ...`, or already a
    parent. Repos differ on which of these they use (grug marks epics by title
    and has no `epic` label), so any one is enough."""
    return (
        any(label.lower() == "epic" for label in facts.labels)
        or facts.title.strip().lower().startswith("epic:")
        or facts.sub_issue_count > 0
    )


def belongs_to_epic(facts: IssueFacts) -> bool:
    return facts.parent_number is not None or bool(
        _BODY_PARENT_PAT.search(strip_code_spans(facts.body))
    )


def named_ticket_numbers(body: str) -> list[int]:
    """The ticket numbers a PR body names, sorted and de-duplicated.

    The one extractor behind `which epic` and the webhook trigger that re-runs
    Chief when a named ticket gains or loses an epic (dispatcher
    `_recheck_chief_for_ticket`). Shared so the trigger and the check can
    never disagree on which PRs a ticket change affects. Code spans are
    stripped first: a `Refs #N` quoted in backticks names nothing.
    """
    return sorted({int(n) for n in _TICKET_REF_PAT.findall(strip_code_spans(body or ""))})


def check_linked_issue_in_epic(
    body: str,
    *,
    fetch_issue_facts: IssueFactsFetcher | None = None,
) -> CheckResult:
    """Every ticket the PR names must be an epic or belong to one (grug#1034).

    BLOCKING, by the operator's choice on 2026-09-22: every quadseven repo
    writes the rule down and nothing enforced it, and a triage that day found
    ~230 orphan tickets across 18 repos. The fix is one click (add the ticket
    as a sub-issue of an epic) or one line (`Part of #N` in its body).

    Fails OPEN on a fetch failure and marks itself `skipped`, exactly like
    `ticket done` (#782): a GitHub blip must never freeze merges, and must
    never read as a pass either. A PR naming no ticket passes here with
    nothing to check - `which ticket` already speaks to that.
    """
    numbers = named_ticket_numbers(body)
    if not numbers:
        return CheckResult(
            "linked-issue-epic", True, "no ticket named, so no epic to check",
        )
    if fetch_issue_facts is None:
        return CheckResult(
            "linked-issue-epic", True,
            f"tickets #{numbers} but no fetcher provided (fail-open)",
            skipped=True,
        )

    orphans: list[int] = []
    fetch_failures: list[int] = []
    for num in numbers:
        try:
            facts = fetch_issue_facts(num)
        except Exception as exc:
            log.warning(
                "linked_issue_epic_fetch_failed",
                extra={"issue_number": num, "error": str(exc)},
            )
            fetch_failures.append(num)
            continue
        if facts.is_pull_request or is_epic(facts) or belongs_to_epic(facts):
            continue
        orphans.append(num)

    if orphans:
        named = ", ".join(f"#{n}" for n in orphans)
        return CheckResult(
            "linked-issue-epic", False,
            f"{named} belong to no epic - add each as a sub-issue of an epic, "
            "or write `Part of #<epic>` in its body",
        )
    if fetch_failures:
        return CheckResult(
            "linked-issue-epic", True,
            f"tickets #{numbers} checked; fetch failed for #{fetch_failures} (fail-open)",
            skipped=True,
        )
    return CheckResult(
        "linked-issue-epic", True, f"ticket(s) #{numbers} each belong to an epic",
    )


HARD_WRAPPED_BODY = "hard-wrapped-body"

_BODY_LIST_PREFIX = r"[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+"
_BODY_LIST_ITEM_PAT = re.compile(_BODY_LIST_PREFIX)
# Match fences before comments so comment delimiters in examples stay literal.
# A closing fence must use the same marker and be at least as long as its opener.
# Inline code can wrap within a paragraph. Stop at common block boundaries.
_BODY_MARKUP_PAT = re.compile(
    rf"^(?:{_BODY_LIST_PREFIX}|[ \t]*)"
    r"(?!`{3,}[^`\n]+`)"
    r"(?P<fence>(?P<marker>[`~])(?P=marker){2,})[^\n]*\n"
    r".*?(?:^[ \t]*(?P=fence)(?P=marker)*[ \t]*$|\Z)"
    r"|(?P<inline_code>(?<!`)(?P<ticks>`+)(?!`)"
    rf"(?:[^\n]|\n(?!{_BODY_LIST_PREFIX}|[ \t]*(?:\n|#{{1,6}}[ \t]|>|`{{3,}}|~{{3,}})))*?"
    r"(?<!`)(?P=ticks)(?!`))"
    r"|<!--.*?(?:-->|\Z)",
    re.MULTILINE | re.DOTALL,
)
_BODY_HEADING_OR_RULE_PAT = re.compile(
    r"#{1,6}(?:\s|$)|(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$",
)
_BODY_SETEXT_PAT = re.compile(r"=+|-+")
_BODY_TABLE_DELIMITER_PAT = re.compile(r"(?=.*\|)\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?")


@dataclass
class _BodyRow:
    """One source line of a body, classified for the wrap scan."""

    line: str
    indent: int
    item: re.Match[str] | None
    setext: bool
    heading_or_rule: bool
    quote: bool
    table: bool

    @property
    def breaks_paragraph(self) -> bool:
        return bool(
            not self.line or self.item or self.setext
            or self.quote or self.table or self.heading_or_rule
        )

    @property
    def is_prose_item(self) -> bool:
        """A list item that starts a paragraph of its own text."""
        return bool(
            self.item and self.line and not self.heading_or_rule
            and not self.setext and not self.quote and not self.table
        )


def _body_row(raw: str, following: str, list_indent: int) -> _BodyRow:
    indent = len(raw[:len(raw) - len(raw.lstrip())].expandtabs(4))
    item = _BODY_LIST_ITEM_PAT.match(raw) if indent < list_indent + 4 else None
    line = raw[item.end():].strip() if item else raw.strip()
    return _BodyRow(
        line=line,
        indent=indent,
        item=item,
        setext=bool(_BODY_SETEXT_PAT.fullmatch(line)),
        heading_or_rule=bool(_BODY_HEADING_OR_RULE_PAT.match(line)),
        quote=line.startswith(">"),
        table=bool(
            "|" in line and following
            and _BODY_TABLE_DELIMITER_PAT.fullmatch(following.strip())
        ),
    )


class _WrapScan:
    """Walks body lines, tracking the open paragraph and list indent."""

    def __init__(self) -> None:
        self.paragraph_start = 0
        self.list_indent = 0
        self.has_wrap = False
        self.previous_in_range = False
        self.in_quote_or_table = False

    def close_paragraph(self, row: _BodyRow) -> int:
        """End the open paragraph at a block break; its start line if it was wrapped.

        A Setext underline ends the paragraph as a heading, not as prose.
        """
        wrapped = self.has_wrap and not (row.setext and row.indent >= self.list_indent)
        start = self.paragraph_start if wrapped else 0
        self.paragraph_start = 0
        self.has_wrap = self.previous_in_range = False
        self.in_quote_or_table = bool(
            row.table or (row.quote and row.line.lstrip("> ").strip())
        )
        if row.line and row.indent < self.list_indent:
            self.list_indent = 0
        if row.item:
            self.list_indent = len(row.item[0].expandtabs(4))
        return start

    def add_prose(self, number: int, line: str) -> None:
        self.paragraph_start = self.paragraph_start or number
        in_range = 60 <= len(line) <= 80
        self.has_wrap |= self.previous_in_range and in_range
        self.previous_in_range = in_range

    def is_indented_code(self, row_raw_line: str, indent: int) -> bool:
        return bool(row_raw_line and not self.paragraph_start and indent >= self.list_indent + 4)


def _hard_wrapped_body_finding(body: str) -> CheckResult | None:
    """Report the first wrapped prose paragraph or list item, by source line."""
    prose = _BODY_MARKUP_PAT.sub(
        lambda match: match["inline_code"] or "\n" * match[0].count("\n"),
        "\n".join(body.splitlines()),
    )
    lines = [*prose.split("\n"), ""]
    scan = _WrapScan()
    for number, raw in enumerate(lines, start=1):
        indent = len(raw[:len(raw) - len(raw.lstrip())].expandtabs(4))
        if scan.is_indented_code(raw.strip(), indent):
            continue
        following = lines[number] if number < len(lines) else ""
        row = _body_row(raw, following, scan.list_indent)
        if row.breaks_paragraph:
            if start := scan.close_paragraph(row):
                return CheckResult(
                    HARD_WRAPPED_BODY, False,
                    f"Hard-wrapped prose starts at line {start}. "
                    "Write one paragraph per line.",
                )
            if not row.is_prose_item:
                continue
        elif scan.in_quote_or_table:
            continue
        elif not scan.paragraph_start and row.indent < scan.list_indent:
            scan.list_indent = 0
        scan.add_prose(number, row.line)
    return None


# Operator hold (Chief blocks): a body that leaves an unticked checkbox step
# in a `## Operator steps before merge` section or in an unticked box
# that says not to merge. A required check is the one place every merge path
# has to pass. Release: tick each step `- [x]` once it is done, or delete the
# section.
OPERATOR_STEPS_HEADING = "Operator steps before merge"
_RULE_LINE_PAT = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_UNTICKED_STEP_PAT = re.compile(r"^[ \t]*[-*+][ \t]+\[ \](?:[ \t]*(.*))?$")
_UNTICKED_BOX_PAT = re.compile(r"^[ \t]*[-*+][ \t]+\[ \][ \t]*(\S.*)$", re.MULTILINE)
_EXPLICIT_HOLD_PAT = re.compile(
    r"keep (?:this|the) (?:pr|pull request) (?:blocked|held|open|unmerged)"
    r"|\bdo not merge\b|\bdon't merge\b",
    re.IGNORECASE,
)


def _pending_operator_steps(body: str) -> list[str]:
    steps = section_text(body, OPERATOR_STEPS_HEADING)
    if steps is None:
        return []
    pending = []
    for line in steps.splitlines():
        if _RULE_LINE_PAT.match(line):
            break  # a horizontal rule ends the section (Loom's footer follows one)
        if match := _UNTICKED_STEP_PAT.match(line):
            pending.append((match.group(1) or "").strip() or "[ ]")
    return pending


def check_operator_hold(body: str) -> CheckResult:
    """Fail while the PR asks a person to act before merge (see above)."""
    text = _BODY_MARKUP_PAT.sub(
        lambda match: "\n" * match[0].count("\n") or " ",
        "\n".join(body.splitlines()),
    )
    pending = _pending_operator_steps(text)
    if pending:
        return CheckResult(
            "operator-hold", False,
            f"## {OPERATOR_STEPS_HEADING} has {len(pending)} step(s) not ticked: "
            f"{pending[0][:200]} - tick each `- [x]` once a person has done it",
        )
    for m in _UNTICKED_BOX_PAT.finditer(text):
        if _EXPLICIT_HOLD_PAT.search(m.group(1)):
            return CheckResult(
                "operator-hold", False,
                f"unticked hold box: {m.group(1).strip()[:200]}",
            )
    return CheckResult("operator-hold", True, "no operator steps or hold boxes pending")


# --- open box ----------------------------------------------------------------
#
# A box in a pull request is something already proven. An unticked one is work
# that merges undone, wherever it stands. The row warns, and blocks where the
# repository or the deployment asks for it (`advisory_checks_for`). The merge gate reads boxes the same
# way: every kind of list, quoted too; an example in a code fence is none.
OPEN_BOX = "open-box"
_OPEN_BOX_PAT = re.compile(r"[\s>]*(?:(?:[-*+]|\d+[.)])\s+)+\[\s\](?=\s|$)(.*)")
_BOX_FENCE_PAT = re.compile(r"[\s>]*(`{3,}(?=[^`]*$)|~{3,})(.*)")
_OPEN_BOXES_NAMED = 5


def open_boxes(body: str) -> list[str]:
    """The text of each unticked box. A fence that never ends hides nothing:
    GitHub may have ended it with its quote or list item."""
    found: list[str] = []
    inside: list[str] = []
    fence = ""
    for line in (body or "").splitlines():
        mark = _BOX_FENCE_PAT.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence, inside = "", []
                continue
        elif mark:
            fence = mark[1]
            continue
        if box := _OPEN_BOX_PAT.match(line):
            (inside if fence else found).append(box[1].strip() or "(a box with no text)")
    return found + inside


def check_open_box(body: str) -> CheckResult:
    """Fail while the PR text holds an unticked box."""
    boxes = open_boxes(body)
    if not boxes:
        return CheckResult(OPEN_BOX, True, "no unticked box in the body")
    named = "; ".join(text[:100] for text in boxes[:_OPEN_BOXES_NAMED])
    more = f"; and {len(boxes) - _OPEN_BOXES_NAMED} more" if len(boxes) > _OPEN_BOXES_NAMED else ""
    return CheckResult(
        OPEN_BOX, False,
        f"{len(boxes)} unticked box(es) in the body: {named}{more}. Tick a box once it is "
        "proven, with its proof beside it. What only a later reading can prove is a plain "
        "line `- After the merge: <box>: <what is read, and what good looks like>` here, "
        "and stays an unticked box on the ticket",
    )


# --- ticket evidence ---------------------------------------------------------
#
# A PR that delivers a ticket (`Refs #N` or a closing keyword) quotes each of
# the ticket's unticked boxes in a `## Ticket evidence` section, with the proof
# under it:
#
#     ## Ticket evidence
#
#     #123
#     - [x] <the box, word for word>
#       Evidence: <test name and its pass line, or a command and its output>
#     - After the merge: <a live box, word for word>: <what is read, and what
#       good looks like>
#     - Deferred: <a box this slice leaves to another, word for word>: <which one>
#
# A box in a pull request is something proven. What only a later reading can
# prove is a plain line here, and stays an unticked box on the ticket. The
# older form, `- [ ] <box>` with a `Proof:` or `Deferred:` line, is still read,
# but `open-box` names it.
#
# On merge, the shared ticket evidence workflow (infra-public
# ticket-evidence.yml) ticks each quoted box that carries evidence and closes
# the ticket when none is left. A box with no named proof is what kept merged
# tickets open; this rule makes the PR name one before it merges. `Part of`
# links are slices: they may quote the boxes they prove and are not required
# to. Epics are skipped: they close when their children do.
#
# #2302: a partial delivery can name a future check or a follow-up slice.
# Only closing links require evidence of delivery for every open box.
TICKET_EVIDENCE = "ticket-evidence"
_EVIDENCE_LINK_PAT = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?|refs?)\s*:?\s+#(\d+)",
    re.IGNORECASE,
)
# The closing half of the links above. Group 1 is the repository of a
# cross-repo link, empty for this repository's own `#N`.
_EVIDENCE_CLOSING_PAT = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?)\s*:?\s+([\w.-]+/[\w.-]+)?#(\d+)",
    re.IGNORECASE,
)
_EVIDENCE_TICKET_LINE_PAT = re.compile(r"^(?:#{3,6}\s+)?(?:ticket\s+)?#(\d+)\b[^\[]*$", re.IGNORECASE)
_EVIDENCE_BOX_PAT = re.compile(r"^[-*]\s+\[([ xX])\]\s+(.*)$")
_EVIDENCE_FIELD_PAT = re.compile(
    r"^(evidence|proof|deferred)\s*:\s*\S", re.IGNORECASE,
)
# A later box in plain words, and the field of the older form it stands for.
_LATER_LINE_PAT = re.compile(r"^(?:[-*]\s+)?(after the merge|deferred)\s*:\s*(\S.*)$", re.IGNORECASE)
_LATER_KIND = {"after the merge": "proof", "deferred": "deferred"}


def _norm_box(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def ticket_evidence_quotes(body: str) -> dict[int | None, dict[str, str]]:
    """The `## Ticket evidence` section's quotes: ticket number (None before
    any ticket line) -> normalised box text -> "evidence", "proof",
    "deferred", or the reason the quote proves nothing ("ticked with no
    Evidence line", "unticked with no Proof line")."""
    out: dict[int | None, dict[str, str]] = {}
    inside = fenced = False
    ticket: int | None = None
    current: tuple[int | None, str, bool] | None = None
    for raw in (body or "").replace("\r", "").split("\n"):
        line = raw.strip()
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        heading = re.match(r"^#{1,2}\s+(.*)$", line)
        if heading:
            inside = _is_evidence_heading(heading.group(1))
            current = None
            continue
        if not inside:
            continue
        box = _EVIDENCE_BOX_PAT.match(line)
        ticket_line = None if box else _EVIDENCE_TICKET_LINE_PAT.match(line)
        if ticket_line:
            ticket, current = int(ticket_line.group(1)), None
            continue
        if box:
            ticked = box.group(1) != " "
            key = _norm_box(box.group(2))
            reason = "ticked with no Evidence line" if ticked else "unticked with no Proof line"
            out.setdefault(ticket, {})[key] = reason
            current = (ticket, key, ticked)
            continue
        field = _EVIDENCE_FIELD_PAT.match(line)
        if field and current is not None:
            kind = field.group(1).lower()
            num, key, ticked = current
            if (kind == "evidence") == ticked:
                out[num][key] = kind
    return out


def _later_lines(body: str) -> dict[int | None, list[tuple[str, str]]]:
    """The plain lines of `## Ticket evidence` that leave a box for later:
    ticket number (None before any ticket line) -> (kind, normalised text)."""
    out: dict[int | None, list[tuple[str, str]]] = {}
    inside = fenced = False
    ticket: int | None = None
    for raw in (body or "").replace("\r", "").split("\n"):
        line = raw.strip()
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if heading := re.match(r"^#{1,2}\s+(.*)$", line):
            inside = _is_evidence_heading(heading.group(1))
        elif not inside:
            continue
        elif later := _LATER_LINE_PAT.match(line):
            out.setdefault(ticket, []).append(
                (_LATER_KIND[later.group(1).lower()], _norm_box(later.group(2))),
            )
        elif ticket_line := _EVIDENCE_TICKET_LINE_PAT.match(line):
            ticket = int(ticket_line.group(1))
    return out


def _named_later(lines: list[tuple[str, str]], items: Iterable[str]) -> dict[str, str]:
    """The boxes `lines` leave for later, by key, each "proof" or "deferred".

    A line names the box whose whole text it begins with, and says something
    after it. Of two boxes that begin alike it names the longer one."""
    keys = sorted({_norm_box(item) for item in items} - {""}, key=len, reverse=True)
    out: dict[str, str] = {}
    for kind, text in lines:
        key = next((k for k in keys if re.match(re.escape(k) + r"(?!\w)", text)), None)
        if key and re.search(r"\w", text[len(key):]):
            out.setdefault(key, kind)
    return out


def _is_evidence_heading(text: str) -> bool:
    return _norm_box(re.sub(r"[#*_:]", "", text)) == "ticket evidence"


def without_open_evidence_quotes(body: str) -> str:
    """Keep delivery claims while removing the boxes `## Ticket evidence`
    leaves for later, quoted or in plain words (#2145)."""
    remaining = []
    inside = False
    for raw in (body or "").splitlines():
        line = raw.strip()
        heading = re.match(r"^#{1,2}\s+(.*)$", line)
        if heading:
            inside = _is_evidence_heading(heading.group(1))
        box = _EVIDENCE_BOX_PAT.match(line) if inside else None
        if inside and _LATER_LINE_PAT.match(line):
            continue
        if not box or box.group(1) != " ":
            remaining.append(raw)
    return "\n".join(remaining)


def ticket_box_key(text: str) -> str:
    """The key `## Ticket evidence` uses for one box."""
    return _norm_box(text)


def partial_ticket_quotes(
    body: str, boxes: Iterable[tuple[int, str]] = (),
) -> dict[tuple[int, str], str]:
    """Quote fields keyed by ticket and text, excluding whole-ticket claims
    (#2302). `boxes`: (ticket, text) of the boxes a plain line may name."""
    closing, _ = _closing_links(strip_code_spans(body or ""))
    boxes = tuple(boxes)
    later = _later_by_ticket(body)
    return {
        (num, key): verdict
        for num, quotes in _quotes_by_ticket(body).items() if num not in closing
        for key, verdict in _with_later(
            quotes, later[num], (text for issue, text in boxes if issue == num),
        ).items()
    }


def _with_later(
    quotes: dict[str, str], lines: list[tuple[str, str]], items: Iterable[str],
) -> dict[str, str]:
    """`quotes`, with the plain lines for boxes no valid quote speaks of."""
    named = _named_later(lines, items)
    return {
        **quotes,
        **{key: kind for key, kind in named.items()
           if quotes.get(key) not in {"evidence", "proof", "deferred"}},
    }


def _quotes_by_ticket(body: str) -> dict[int, dict[str, str]]:
    """The quotes that count for each `Refs` or closing-keyword ticket, by
    ascending number. Quotes above any `#N` line belong to a lone ticket."""
    numbers = _delivered_tickets(body)
    quotes = ticket_evidence_quotes(body)
    loose = quotes.get(None, {}) if len(numbers) == 1 else {}
    return {num: {**loose, **quotes.get(num, {})} for num in numbers}


def _delivered_tickets(body: str) -> list[int]:
    return sorted({int(n) for n in _EVIDENCE_LINK_PAT.findall(strip_code_spans(body or ""))})


def _later_by_ticket(body: str) -> dict[int, list[tuple[str, str]]]:
    """`_later_lines` for each delivered ticket, as `_quotes_by_ticket` does."""
    numbers = _delivered_tickets(body)
    lines = _later_lines(body)
    loose = lines.get(None, []) if len(numbers) == 1 else []
    return {num: [*loose, *lines.get(num, [])] for num in numbers}


def _closing_links(clean: str) -> tuple[set[int], list[str]]:
    """This repository's tickets a closing keyword names, and the cross-repo
    ones as written. The fetchers read one repository, so the second list is
    reported and never looked up by its bare number."""
    links = _EVIDENCE_CLOSING_PAT.findall(clean)
    return (
        {int(num) for repo, num in links if not repo},
        sorted({f"{repo}#{num}" for repo, num in links if repo}),
    )


def _unproven_boxes(open_items: list[str], quotes: dict[str, str], *, closing: bool) -> list[str]:
    """The boxes the quotes leave unproven, each with the reason.

    A `Refs` ticket accepts a box left for later, after the merge or to
    another slice.
    A closing keyword requires delivery evidence for every box (#2302)."""
    out: list[str] = []
    for item in open_items:
        verdict = quotes.get(_norm_box(item))
        if verdict == "evidence" or (not closing and verdict in {"proof", "deferred"}):
            continue
        if verdict == "proof":
            why = "left for after the merge"
        elif verdict == "deferred":
            why = "left to another slice"
        else:
            why = verdict or "not quoted"
        out.append(f"{item[:100]} ({why})")
    return out


def _evidence_failure(missing: list[str], undelivered: dict[int, list[str]]) -> str:
    """The failing row: closing links that claim too much, then the boxes of
    `Refs` tickets that name no proof."""
    parts = [
        f"a closing keyword claims all of #{num}, but ## Ticket evidence leaves "
        + "; ".join(f"#{num}: {box}" for box in boxes)
        + f". Switch to `Refs #{num}`, which also takes a line `- After the merge: <box>: "
        "<what is read>`, or quote each box `- [x] <box>` with an `Evidence:` line"
        for num, boxes in undelivered.items()
    ]
    if missing:
        parts.append(
            "ticket box(es) without proof in ## Ticket evidence: " + "; ".join(missing)
            + ". Name each box word for word under its `#N` line: `- [x] <box>` with an "
            "`Evidence:` line (test and pass line, or command and output), or in plain "
            "words `- After the merge: <box>: <what is read, and what good looks like>` "
            "or `- Deferred: <box>: <which slice delivers it>`"
        )
    return ". ".join(parts)


def check_ticket_evidence(
    body: str,
    *,
    fetch_issue: IssueFetcher | None = None,
    fetch_issue_facts: IssueFactsFetcher | None = None,
) -> CheckResult:
    """Every unticked box of a ticket the PR delivers is named in
    `## Ticket evidence`: `[x]` and an `Evidence:` line, or for a partial
    delivery a plain `After the merge:` or `Deferred:` line. A closing link
    needs the first form for every box (#2302).

    BLOCKING. Fails open, marked `skipped`, on a fetch failure or with no
    fetcher, as `ticket done` does (#782). Same-repo `#N` links only: a closing
    link to another repository is named as not read, and is `skipped` too.
    """
    quotes = _quotes_by_ticket(body)
    later = _later_by_ticket(body)
    numbers = list(quotes)
    closing, elsewhere = _closing_links(strip_code_spans(body or ""))
    unread = f"{', '.join(elsewhere)} not read (another repository)" if elsewhere else ""
    if not numbers:
        return CheckResult(
            TICKET_EVIDENCE, True,
            unread or "no ticket delivered (no Refs or closing keyword)", skipped=bool(unread),
        )
    if fetch_issue is None and fetch_issue_facts is None:
        return CheckResult(
            TICKET_EVIDENCE, True,
            f"tickets #{numbers} but no fetcher provided (fail-open)", skipped=True,
        )
    missing: list[str] = []
    undelivered: dict[int, list[str]] = {}
    fetch_failures: list[int] = []
    checked: list[int] = []
    for num in numbers:
        try:
            if fetch_issue_facts is not None:
                facts = fetch_issue_facts(num)
                if facts.is_pull_request or is_epic(facts):
                    continue
                issue_body = facts.body
            else:
                issue_body = fetch_issue(num)  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001 - a fetch blip must not freeze merges
            log.warning("ticket_evidence_fetch_failed", extra={"issue_number": num, "error": str(exc)})
            fetch_failures.append(num)
            continue
        checked.append(num)
        open_items, _ = _scan_checklist(issue_body, max_chars=None)
        named = _with_later(quotes[num], later[num], open_items)
        boxes = _unproven_boxes(open_items, named, closing=num in closing)
        if boxes and num in closing:
            undelivered[num] = boxes
        else:
            missing += [f"#{num}: {box}" for box in boxes]
    if missing or undelivered:
        return CheckResult(TICKET_EVIDENCE, False, _evidence_failure(missing, undelivered))
    if fetch_failures:
        unread = "; ".join(filter(None, (
            f"fetch failed for #{fetch_failures} (fail-open)", unread,
        )))
    if unread:
        return CheckResult(
            TICKET_EVIDENCE, True, f"tickets #{checked} proven; {unread}", skipped=True,
        )
    return CheckResult(TICKET_EVIDENCE, True, f"every open box of #{checked} names its proof")


_PURE_CHECKS = (
    check_why,
    check_acceptance,
    check_estimate,
    check_scope_fence,
    check_issue_link,
    check_loom_footer,
    check_operator_hold,
    check_open_box,
    check_plan,
)

ALL_CHECKS = (
    *_PURE_CHECKS,
    check_linked_issue_completeness,
    check_linked_issue_in_epic,
    check_ticket_evidence,
)


def run_all(
    body: str,
    *,
    fetch_issue: IssueFetcher | None = None,
    fetch_issue_facts: IssueFactsFetcher | None = None,
    fetch_changed_files: Callable[[], list[str]] | None = None,
    fetch_siblings: SiblingFetcher | None = None,
) -> list[CheckResult]:
    """Run all DoR checks over the PR body.

    `fetch_issue` is passed through to `check_linked_issue_completeness` and
    `check_in_scope`; `fetch_siblings` to the first; `fetch_issue_facts` to `check_linked_issue_in_epic`;
    `fetch_changed_files` to `check_in_scope`. When either IO fetcher is
    None, its check fails open (pass, marked `skipped`).

    The prose wrapping advisory is included only when there is a finding.
    """
    results = [check(body) for check in _PURE_CHECKS]
    results.append(check_linked_issue_completeness(
        body, fetch_issue=fetch_issue, fetch_siblings=fetch_siblings,
    ))
    results.append(check_linked_issue_in_epic(body, fetch_issue_facts=fetch_issue_facts))
    results.append(check_ticket_evidence(
        body, fetch_issue=fetch_issue, fetch_issue_facts=fetch_issue_facts,
    ))
    results.append(
        check_in_scope(body, fetch_issue=fetch_issue, fetch_changed_files=fetch_changed_files)
    )
    if wrapping := _hard_wrapped_body_finding(body):
        results.append(wrapping)
    return results
