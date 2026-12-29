"""Deterministic checks for lane work that cannot do what it claims (#1363).

An audit of the lane pull requests merged from 2026-10-11 to 2026-10-22
found about 73 that did damage, and Elder passed every one. Most had a
shape visible in the diff and the PR body alone. This module is the one
seam the deterministic checks for those shapes run through, so dispatch
and the offline corpus runner call exactly the same code:

- criteria coverage (#1179, #1364): the diff cannot meet the linked
  criteria. A lane PR links its ticket with `Refs owner/name#N`, but the
  station closes that ticket when the PR merges, so its criteria count as
  if the PR closed it.
- destructive edits (#1365): the diff deletes or replaces most of a file
  that neither the title nor the linked criteria name.
- weakened verification (#1367): the diff deletes or flips the tests that
  pinned the old behavior, or drops a verification layer from CI.
- fabricated results (#1368): a rate impossible for its sample size, a
  results file from a simulate path, an audit with no output behind it, a
  percentage set from a count.
- unbacked claims (#1371): the body ticks a live or measurement box and
  cites no output, run link or number.
- dead on arrival (#1366): a new source file nothing else in the diff
  loads, and scratch or temporary files left in the commit.
- wrong target (#1369): the criteria name concrete targets and the diff
  changes none of them, naming them only in comments or tests.
- measurement only (#1370): a health ticket's fix changes only the code
  that measures or reports the finding.
- partial delivery (#1389): an open in-scope criterion with no evidence
  in the diff. Dispatch passes a model `criteria_judge` for the criteria
  the deterministic mapping cannot decide; the corpus runner does not.
- sanitisers (#1497): a text-stripping function that changes ordinary
  text, or that has no test asserting ordinary text comes back unchanged.
- HA bar: a Kubernetes workload the diff adds or changes without replicas,
  spread, a PodDisruptionBudget or node-free state, and no ticketed
  `ha-exempt` comment. Advisory, and only for repos in `ha_bar.HA_OWNERS`.
- state and concurrency race (#2150): a read of shared state, an await or a
  yield, then a write that depends on the read. Medium and advisory, in
  TypeScript, Rust, Swift and Kotlin only (`state_race`).
- wildcard grants (#2352): a `*` the diff adds to the verbs or resources of
  a Kubernetes role, or to the actions of an IAM statement. High, and
  decided by code alone (`wildcard_grant`).

Pure: diff text, parsed hunks, file contents and PR text in; findings out.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable

from personas.code_reviewer.criteria_coverage import (
    UNMET_PREFIX,
    LinkedCriterion,
    scan_criteria_coverage,
)
from personas.code_reviewer.dead_on_arrival import drop_superseded, scan_dead_on_arrival
from personas.code_reviewer.destructive_edit import scan_destructive_edits
from personas.code_reviewer.diff_parser import DiffHunk, FileChange, file_changes
from personas.code_reviewer.fabricated_result import scan_fabricated_results
from personas.code_reviewer.ha_bar import scan_ha_bar
from personas.code_reviewer.intent_filter import body_claims_box, unclaimed_deferrals
from personas.code_reviewer.measurement_only import scan_measurement_only
from personas.code_reviewer.partial_delivery import CriteriaJudge, scan_partial_delivery
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.sanitizer_review import scan_sanitizers
from personas.code_reviewer.state_race import scan_state_races
from personas.code_reviewer.unbacked_claim import MESSAGE_MARK as UNBACKED_MARK
from personas.code_reviewer.unbacked_claim import MESSAGE_PREFIX as UNBACKED_PREFIX
from personas.code_reviewer.unbacked_claim import RULE as UNBACKED_RULE
from personas.code_reviewer.unbacked_claim import scan_unbacked_claims
from personas.code_reviewer.weakened_verification import scan_weakened_verification
from personas.code_reviewer.wildcard_grant import RULE as WILDCARD_GRANT
from personas.code_reviewer.wildcard_grant import scan_wildcard_grants
from personas.code_reviewer.wrong_target import scan_wrong_target
from personas.tpm.dor_checks import ticket_box_key
from personas.tpm.ticket_compliance import closes_refs

log = logging.getLogger(__name__)

STATE_RACE = "state-concurrency-race"

# The footer a Loom lane writes on every pull request it opens.
_LANE_FOOTER_RE = re.compile(r"^Loom ticket \S+, lane \S+", re.MULTILINE)

# (issue, criterion number, "open" | "ticked" | "delivered", text): the shape
# `linked_issue.rendered_criteria_with_state` returns.
LinkedBox = tuple[int, int, str, str]


def is_lane_pr(pr_body: str) -> bool:
    """The body carries a Loom lane footer."""
    return bool(_LANE_FOOTER_RE.search(pr_body or ""))


def criteria_in_scope(
    boxes: Iterable[LinkedBox], pr_body: str, *,
    claimed_states: frozenset[str] = frozenset({"open"}),
) -> tuple[LinkedCriterion, ...]:
    """The linked criteria this PR must meet.

    Those of an issue the PR closes; every linked criterion of a lane PR,
    whose ticket the station closes on merge; and, on any other PR, a box in
    `claimed_states` (open by default) whose text the body repeats or names
    by number (a claim). A criterion a merged PR on the ticket delivered is
    none of these (#1530). A box `## Ticket evidence` leaves for later is
    none of these either, including on a lane PR with a Refs link (#2145):
    `After the merge:` when it cannot be met before deploy, `Deferred:` when
    another slice owns it."""
    body = pr_body or ""
    boxes = tuple(boxes)
    closed = set(closes_refs(body))
    lane = is_lane_pr(body)
    issues = {b[0] for b in boxes}
    single = next(iter(issues)) if len(issues) == 1 else None
    deferred = unclaimed_deferrals(boxes, body, single)
    return tuple(
        LinkedCriterion(issue, number, text)
        for issue, number, state, text in boxes
        if state != "delivered"
        and (state != "open" or (issue, ticket_box_key(text)) not in deferred)
        and (
            issue in closed or lane
            or (
                state in claimed_states
                and body_claims_box((issue, number, state, text), body, single)
            )
        )
    )


# grug#2160: what the ticket SAYS about a deleted test does not change when
# its box is ticked. Reading only open boxes flipped one head's
# `weakened-test` from medium to high when the boxes it claimed were ticked.
_SAID_STATES = frozenset({"open", "ticked"})


def _open_only(
    criteria: tuple[LinkedCriterion, ...], boxes: tuple[LinkedBox, ...],
) -> tuple[LinkedCriterion, ...]:
    """The criteria whose box is still open on the issue."""
    ticked = {(b[0], b[1]) for b in boxes if b[2] != "open"}
    return tuple(c for c in criteria if (c.issue, c.number) not in ticked)


# The lane-work rules whose finding names the whole PR, not a line a later
# push may leave alone: every review measures them again over the full PR
# diff (#1343), so a thread one of them opened that a clean pass does not
# raise again is gone (#2156).
CRITERIA_COVERAGE = "criteria-coverage"
UNBACKED_CLAIMS = "unbacked-claims"
_REMEASURED = frozenset({CRITERIA_COVERAGE, UNBACKED_CLAIMS})
# Each check's own sentence, in the exact shape it writes it: the fixed
# opening, then the count or the `#N criterion K "` reference it renders.
_UNBACKED_WORDING_RE = re.compile(
    re.escape(UNBACKED_PREFIX) + r" \d+ box(?:es)? " + re.escape(UNBACKED_MARK) + ": ",
)
_UNMET_WORDING_RE = re.compile(re.escape(UNMET_PREFIX) + r' #\d+ criterion \d+ "')


def remeasured_by(rule_name: str, message: str) -> str | None:
    """The lane-work rule that wrote a finding with this rule and message,
    when every review measures it again; else None. A finding is matched by
    its check's own sentence, in the exact shape that check renders it,
    never by rule name alone: the model writes `intent-mismatch`, and any
    other producer may reuse a rule name, so a thread without that sentence
    stays carried (fail closed)."""
    if rule_name == UNBACKED_RULE and _UNBACKED_WORDING_RE.search(message):
        return UNBACKED_CLAIMS
    if rule_name == "intent-mismatch" and _UNMET_WORDING_RE.search(message):
        return CRITERIA_COVERAGE
    return None


def measured_cleanly(
    failed: Iterable[tuple[str, str]], *, inputs_complete: bool, has_criteria: bool,
) -> frozenset[str]:
    """The re-measured rules that ran this pass without raising, on inputs
    that let them judge again. Both read the PR body and the linked
    criteria, so neither counts when this pass could not read the current
    body or every linked ticket (`inputs_complete`), or had no criterion in
    scope: an earlier thread names a criterion, and a pass with none to
    read cannot say it is met (fail closed: the thread stays carried)."""
    if not (inputs_complete and has_criteria):
        return frozenset()
    return _REMEASURED - {name for name, _ in failed}


def _run_rule(
    name: str, rule: Callable[[], Iterable[Finding]],
    failed: list[tuple[str, str]] | None,
) -> list[Finding]:
    """One rule's findings. A rule that raises yields none, is logged once
    by name and exception kind, and is recorded in `failed`, so one rule
    cannot switch off the others or let the pass read as fully clear
    (#1834)."""
    try:
        return list(rule())
    except Exception as e:  # noqa: BLE001 - one rule must not abort the others
        kind = type(e).__name__
        log.warning("lane_work_rule_failed", extra={"rule": name, "kind": kind})
        if failed is not None:
            failed.append((name, kind))
        return []


def lane_work_findings(
    *,
    diff_text: str,
    hunks: tuple[DiffHunk, ...],
    file_contents: dict[str, str],
    base_line_counts: dict[str, int],
    boxes: Iterable[LinkedBox] | Callable[[], Iterable[LinkedBox]],
    pr_title: str | Callable[[], str],
    pr_body: str,
    changes: tuple[FileChange, ...] | None = None,
    health_issues: Iterable[int] = (),
    criteria_judge: CriteriaJudge | None = None,
    failed: list[tuple[str, str]] | None = None,
    repo: str = "",
    stacked: bool = False,
    removal_boxes: Iterable[str] = (),
    all_boxes: Iterable[LinkedBox] = (),
) -> tuple[Finding, ...]:
    """Every deterministic lane-work finding for one PR.

    `base_line_counts`: line count of each changed file at the base, by
    path (the old path for a rename); a file missing from it is skipped by
    the destructive-edit check, never guessed at. `changes` overrides the
    per-file statuses read from `diff_text` (the corpus runner passes the
    full counts of a diff it stores truncated). `health_issues`: linked
    issues that are health findings (`linked_issue.rendered_health_issues`);
    without it a PR title starting `Health:` marks one. `criteria_judge`
    decides the criteria the partial-delivery mapping cannot (#1389).
    Each rule runs apart: one that raises is appended to `failed` as
    (rule name, exception kind) and the rest still run (#1834). `repo`
    (`owner/name`) gates the HA bar check to `ha_bar.HA_OWNERS`. `stacked`:
    the PR targets a branch other than the default branch, whose own open
    work may deliver criteria this diff never shows, so partial delivery
    is not judged from it (#2142); the base PR is judged on its own.
    `removal_boxes`: see `scan_weakened_verification`.
    `all_boxes`: every linked box, whole. `boxes` holds only those that fit
    the model's block, so a claimed box past it named a rewritten file and
    the destructive-edit check still said that no box did (#1143)."""
    if changes is None:
        changes = file_changes(diff_text)
    boxes = tuple(boxes() if callable(boxes) else boxes)
    pr_title = pr_title() if callable(pr_title) else pr_title
    criteria = criteria_in_scope(boxes, pr_body)
    findings: list[Finding] = []

    def run(name: str, rule: Callable[[], Iterable[Finding]]) -> None:
        findings.extend(_run_rule(name, rule, failed))

    run(CRITERIA_COVERAGE, lambda: scan_criteria_coverage(
        hunks, file_contents, criteria=criteria,
        pr_title=pr_title, pr_body=pr_body,
        new_files=frozenset(c.path for c in changes if c.status == "added"),
        removed_files=frozenset(c.path for c in changes if c.status == "removed"),
        renamed=tuple(
            (c.previous_path, c.path) for c in changes
            if c.status == "renamed" and c.previous_path
        ),
    ))
    run("destructive-edit", lambda: scan_destructive_edits(
        changes, base_line_counts,
        criteria=(*criteria, *criteria_in_scope(all_boxes, pr_body)),
        pr_title=pr_title, hunks=hunks,
    ))
    run("weakened-verification", lambda: scan_weakened_verification(
        changes, hunks,
        criteria=criteria_in_scope(boxes, pr_body, claimed_states=_SAID_STATES),
        pr_title=pr_title, diff_text=diff_text,
        file_contents=file_contents, removal_boxes=removal_boxes,
    ))
    run("sanitizers", lambda: scan_sanitizers(changes, hunks))
    run("fabricated-results", lambda: scan_fabricated_results(changes, hunks))
    run("ha-bar", lambda: scan_ha_bar(hunks, file_contents, repo=repo))
    run(STATE_RACE, lambda: scan_state_races(hunks, file_contents))
    run(WILDCARD_GRANT, lambda: scan_wildcard_grants(hunks, file_contents))
    run(UNBACKED_CLAIMS, lambda: scan_unbacked_claims(
        pr_body, criteria=criteria, hunks=hunks,
    ))
    # A ticked box was delivered by an earlier slice; only open boxes can
    # name what this diff should have changed.
    run("wrong-target", lambda: scan_wrong_target(
        changes, hunks, criteria=_open_only(criteria, boxes), pr_title=pr_title,
    ))
    run("measurement-only", lambda: scan_measurement_only(
        changes, hunks, criteria=criteria, pr_title=pr_title, health_issues=health_issues,
    ))
    # Criteria coverage already reports every runtime criterion unmet when
    # nothing in the diff runs; partial delivery would say it again.
    if not stacked and not any(
        f.rule_name == "intent-mismatch" and f.severity == "high" for f in findings
    ):
        run("partial-delivery", lambda: scan_partial_delivery(
            _open_only(criteria, boxes), changes, hunks, judge=criteria_judge,
        ))
    doa = _run_rule("dead-on-arrival", lambda: scan_dead_on_arrival(
        changes, hunks, pr_body=pr_body, prior=tuple(findings),
        file_contents=file_contents, lane=is_lane_pr(pr_body),
    ), failed)
    return (*drop_superseded(findings, doa), *doa)
