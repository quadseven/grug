"""TPM persona — pure DoR rollup + GitHub Checks publisher.

Per spec 0002 (`evaluate_pull_request_is_pure_function_per_process_gate_concepts`):
`evaluate_pull_request(pr_body)` is pure (no IO). The GitHub POST lives
in `publish_tpm_evaluation(evaluation, *, ...)`, which is the only
impure surface. Split lets us replay/fuzz/test the rollup without
GitHub or AWS round-trips, and lets the spec's purity attestation
actually be true.

Publishing goes through the shared `publish_persona_check` seam (#549/#550),
which owns the token-retry transport, the publish-failure classification,
and the honest `record_check_verdict` call on BOTH paths — so a failed
check-run POST still leaves an errored Activity row (ADR-0003 "no lies").
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from github_checks_client import CheckConclusion

from personas.publish_check import PUBLISH_FAILED, publish_persona_check
from personas.tpm.dor_checks import (
    HARD_WRAPPED_BODY,
    CheckResult,
    IssueFactsFetcher,
    IssueFetcher,
    check_operator_hold,
    has_loom_footer,
    loom_footer_lane,
    run_all,
)
from personas.tpm.sibling_evidence import SiblingFetcher
from personas.tribe import CHECK_CHIEF


@dataclass(frozen=True)
class TpmEvaluation:
    """Persona-level rollup of dor_checks results.

    Distinct from CheckResult (per-check name + passed + detail) so
    callers don't have to know the magic name='overall' string. The
    `conclusion` field aligns with github_checks_client's
    CheckConclusion vocabulary so the GH POST shape stays explicit.
    Closes #104.
    """
    passed: bool
    results: tuple[CheckResult, ...]
    conclusion: CheckConclusion
    # Which Chief rule produced this rollup (grug#1251): one of the RULE_*
    # constants below. The check-run title names it, so a reader can tell
    # "skipped, and why" from "checked" without opening Details.
    rule: str = ""

    def __post_init__(self) -> None:
        # passed and conclusion are two encodings of the same rollup —
        # since #550 they feed the publish seam as INDEPENDENT params
        # (`conclusion` -> the check-run + Activity row, `passed` ->
        # `success_result`), so an incoherent hand-built instance would
        # publish a red check while returning "pass" to the dispatcher.
        # Same construction-boundary discipline as CheckRunResult's
        # status/conclusion invariant.
        # `neutral` is the one other coherent pairing: an agent-authored PR
        # Chief deliberately did not evaluate (passed, not earned).
        if self.passed != (self.conclusion in ("success", "neutral")):
            raise ValueError(
                f"TpmEvaluation incoherent: passed={self.passed} but "
                f"conclusion={self.conclusion!r}",
            )

# DD_SERVICE-derived namespace (grug-api / grug-webhook) — the same
# convention every other shared module uses. Pre-extraction this was the
# one hardcoded per-service divergence in the mirror set (ADR-0014).
log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.tpm")

_CHECK_NAME = CHECK_CHIEF

# Agent-authored PR markers. The fleet's coding agents open PRs through the
# operator's own account, so the author login alone cannot tell them apart
# from a person. What CAN: the harness appends a `claude.ai/code/session_...` link
# to every PR body it writes (660 of 667 marked PRs in a 7-day sample carry
# it as the final line); Claude Code's default PR attribution ends the body
# with a `Generated with [Claude Code](https://claude.com/claude-code)`
# footer; and
# `<!-- grug:agent-authored -->` is the explicit opt-in for any other agent
# tooling. Chief's Hunt Plan is a format gate for people; an agent
# reformatting its own body to satisfy it is pure churn, so such PRs get a
# NEUTRAL Chief (passes a required check) and Elder + Guard still review the
# code unchanged.
#
# grug#1251 narrowed that skip. Operator sessions must put the attribution
# footer on every PR, so "agent marker -> skip" meant Chief never checked an
# operator's plan at all (a missing `## Why` or an epic-less ticket merged
# silently). The marker now skips only where it was meant to: a fleet lane
# PR (agent marker + the Loom audit footer), the explicit
# `<!-- grug:agent-authored -->` opt-out, or an author who is not a trusted
# operator. A trusted operator's PR with the footer gets the full plan.
_AGENT_AUTHORED_RE = re.compile(
    r"https://claude\.ai/code/session_[A-Za-z0-9]+"
    r"|<!--\s*grug:agent-authored\s*-->"
    # Claude Code's default PR attribution footer. Matches the exact
    # markdown-link form only: a human writing "I used claude code to draft
    # this" in prose must NOT switch Chief off. No human-facing PR template
    # may carry this line, or every PR opened from it would skip Chief;
    # test_pr_template_is_not_agent_authored pins that for this repo.
    r"|Generated with \[Claude Code\]\(https://claude\.com/claude-code\)",
)
_OPT_OUT_RE = re.compile(r"<!--\s*grug:agent-authored\s*-->")

# The rule behind each rollup (TpmEvaluation.rule). Values are stable keys,
# not display text: the titles below are built from them.
RULE_CHECKED = "checked"
RULE_OPERATOR_CHECKED = "operator-checked"
RULE_SKIP_LOOM_LANE = "skip-loom-lane"
RULE_SKIP_OPT_OUT = "skip-opt-out"
RULE_SKIP_NOT_OPERATOR = "skip-not-operator"

# The lane an operator session names in its Loom audit footer. Fleet lanes
# use other names (claude, codex-2, spark-3, ...), so this one marks an
# operator session, which gets the plan check when its author is trusted
# (#1318).
OPERATOR_SESSION_LANE = "operator-session"

_SKIP_TITLES: dict[str, str] = {
    RULE_SKIP_LOOM_LANE: "Hunt Plan skipped - Loom lane PR",
    RULE_SKIP_OPT_OUT: "Hunt Plan skipped - agent opt-out marker",
    RULE_SKIP_NOT_OPERATOR: (
        "Hunt Plan skipped - agent-authored PR, author not an operator"
    ),
}
_SKIP_WHY: dict[str, str] = {
    RULE_SKIP_LOOM_LANE: (
        "it is a fleet lane PR (an agent marker plus the Loom audit footer "
        "`Loom ticket ...`). A footer naming lane `operator-session` is "
        "checked only when the author is a trusted operator"
    ),
    RULE_SKIP_OPT_OUT: (
        "the PR body carries the explicit `<!-- grug:agent-authored -->` "
        "opt-out"
    ),
    RULE_SKIP_NOT_OPERATOR: (
        "the PR body carries an agent-authored marker (a "
        "`claude.ai/code/session_` link or Claude Code's `Generated with "
        "[Claude Code]` footer) and its author is not a trusted operator "
        "(a human with owner, member or collaborator access)"
    ),
}
_OPERATOR_CHECKED_SUFFIX = " - operator PR, agent footer checked"

# A trusted operator is a human with write-level standing on the repo.
# GitHub's own `author_association` on the PR says so without an extra API
# call, on the webhook payload and on the REST pull object alike.
_OPERATOR_ASSOCIATIONS: frozenset[str] = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR"},
)


def is_agent_authored(pr_body: str) -> bool:
    """True when the PR body carries an agent-authored marker."""
    return bool(_AGENT_AUTHORED_RE.search(pr_body or ""))


def is_trusted_operator(pr: Mapping[str, Any] | None) -> bool:
    """True when the PR's author is a human owner, member or collaborator.

    Reads the PR object GitHub sends (webhook `pull_request`, or a REST
    pull). Unknown shape -> False, which keeps the pre-#1251 skip: an
    untrusted or unreadable author never turns a skip into a check.
    """
    if not isinstance(pr, Mapping):
        return False
    user = pr.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "User":
        return False
    return pr.get("author_association") in _OPERATOR_ASSOCIATIONS


def is_outside_human(pr: Mapping[str, Any] | None) -> bool:
    """True when the PR's author is a human WITHOUT write-level standing.

    A `User` whose `author_association` is known and is not owner, member
    or collaborator (a fork contributor, a first-time contributor, none).
    Such an author cannot skip the Hunt Plan with an agent marker or a
    Loom footer: anyone can paste those into a body (grug#1629). App
    authors (`Bot`) and an unreadable PR object are not outside humans, so
    the fleet's App-authored PRs keep their skip.
    """
    if not isinstance(pr, Mapping):
        return False
    user = pr.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "User":
        return False
    association = pr.get("author_association")
    if not isinstance(association, str) or not association:
        return False
    return association not in _OPERATOR_ASSOCIATIONS


def chief_rule(
    pr_body: str, *, author_trusted: bool, author_outsider: bool = False,
) -> str:
    """Pure: which Chief rule applies to this PR body and author.

    No agent marker -> checked. An outside human author (`is_outside_human`)
    is always checked: a marker, the opt-out or a Loom footer is text any
    fork contributor can paste, so none of them skips the check for that
    author (grug#1629). Otherwise, with a marker: the explicit opt-out
    skips. A Loom footer skips too, except a footer naming lane
    `operator-session` on a trusted operator's PR, which is checked
    (#1318); an untrusted author cannot use that lane name to get checked.
    Otherwise a trusted operator's PR is checked and an App author's is
    skipped (grug#1251).
    """
    body = pr_body or ""
    if not is_agent_authored(body):
        return RULE_CHECKED
    if author_outsider:
        return RULE_CHECKED
    if _OPT_OUT_RE.search(body):
        return RULE_SKIP_OPT_OUT
    if has_loom_footer(body):
        if author_trusted and loom_footer_lane(body) == OPERATOR_SESSION_LANE:
            return RULE_OPERATOR_CHECKED
        return RULE_SKIP_LOOM_LANE
    if author_trusted:
        return RULE_OPERATOR_CHECKED
    return RULE_SKIP_NOT_OPERATOR


def _skip_summary(rule: str) -> str:
    return (
        f"Chief did not check this Hunt Plan: {_SKIP_WHY[rule]}. Hunt Plan "
        "format checks apply to PRs written by people and by operator "
        "sessions. Elder and Guard still review the code."
    )
_ADVISORY_CHECKS: frozenset[str] = frozenset({"issue-link", "loom-footer", "in-scope"})


def _blocking_failures(
    results: Sequence[CheckResult], advisory_checks: frozenset[str] = _ADVISORY_CHECKS,
) -> list[CheckResult]:
    """Failed BLOCKING checks — the one predicate behind title, rollup,
    and `findings_count`. Advisory checks (issue-link, in-scope) don't gate,
    so they never count; keeping the predicate in one place stops the
    three call sites from drifting (#550 stage-1 audit). `advisory_checks`
    lets org/repo config promote an advisory check (in-scope) to blocking.
    """
    return [
        r for r in results
        if not r.passed and r.name != HARD_WRAPPED_BODY and r.name not in advisory_checks
    ]


# DISPLAY ONLY - the key stays. `CheckResult.name` is load-bearing:
# `_ADVISORY_CHECKS` keys off it to decide blocking-vs-warn, and Chief's
# issue-time remedy text keys off it too. Renaming the values would silently
# make `issue-link` blocking. Same split ADR-0002 draws for personas: the
# caveman name is what a human reads, the key is what code matches on.
_CHECK_DISPLAY: dict[str, str] = {
    "why": "why hunt",
    "acceptance": "what good look like",
    "estimate": "how big",
    "scope-fence": "where stop",
    "issue-link": "which ticket",
    "loom-footer": "loom mark",
    "in-scope": "in scope",
    "linked-issue-completeness": "ticket done",
    "linked-issue-epic": "which epic",
    "ticket-evidence": "box proof",
    "operator-hold": "wait for person",
    "plan": "plan first",
    HARD_WRAPPED_BODY: "body wrapping",
}


def check_display_name(key: str) -> str:
    """Caveman label for a check, falling back to the key.

    Falls back rather than raising: a check added without a label should show
    up looking plain, not take the whole Hunt Plan summary down with it.
    """
    return _CHECK_DISPLAY.get(key, key)


# How many failed checks the hold title names inline before falling back
# to the generic "- see Details for which". #994 pointed the title at
# Details after the operator could not tell why Chief failed; naming the
# checks finishes that intent when the failure is small enough to fit in a
# check-run title.
_NAMED_FAIL_LIMIT = 3


def _skipped(results: Sequence[CheckResult]) -> list[CheckResult]:
    """Checks that passed by fail-open without being evaluated (#782)."""
    return [r for r in results if r.skipped]


def _summary(
    results: list[CheckResult], advisory_checks: frozenset[str] = _ADVISORY_CHECKS,
) -> tuple[str, str]:
    """Build (title, summary) markdown for the check-run output.

    A skipped check (fail-open, #782) never blocks, but it is named in the
    title and dropped from the "all N" claim: "all 6 checks" over a check
    that never ran is exactly the silent pass the fail-open branch was
    never meant to be. `Hunt Plan ready - 5/6 checks (ticket done skipped)`
    tells the reader which row to distrust.
    """
    blocking = _blocking_failures(results, advisory_checks)
    skipped = _skipped(results)
    total = len(results)
    if not blocking:
        title = f"Hunt Plan ready - all {total} checks"
        if skipped:
            title = f"Hunt Plan ready - {total - len(skipped)}/{total} checks"
    elif len(blocking) <= _NAMED_FAIL_LIMIT:
        # The per-check breakdown lives in this check-run's own
        # `output.summary` (the table built below) - GitHub's PR checks
        # list shows just this title inline, so when the failure is small
        # enough the title names the failed checks directly (#994, and the
        # operator confusion behind "4/7 plan checks fail" on mod-overseer
        # #821). Larger failures keep the short pointer to Details so the
        # title stays a title.
        names = ", ".join(check_display_name(r.name) for r in blocking)
        title = (
            f"Hunt Plan hold - {len(blocking)}/{total} plan checks fail "
            f"({names}; see Details)"
        )
    else:
        # The per-check breakdown lives only in this check-run's own
        # `output.summary` (the table built below) - GitHub's PR checks
        # list shows just this title inline, so a reader who doesn't
        # click into "Details" sees a fail with no idea why. Relayed
        # live: three agents mistook a run of these for an outage before
        # finding the summary was the only place the reason lived.
        title = (
            f"Hunt Plan hold - {len(blocking)}/{total} plan checks fail "
            "- see Details for which"
        )
    if skipped:
        names = ", ".join(check_display_name(r.name) for r in skipped)
        title += f" ({names} skipped)"
    lines = ["| Check | Status | Detail |", "|---|---|---|"]
    for r in results:
        if r.skipped:
            icon = "skipped"
        elif r.passed:
            icon = "pass"
        elif r in blocking:
            icon = "fail"
        else:
            icon = "warn"
        lines.append(f"| {check_display_name(r.name)} | {icon} | {r.detail} |")
    return title, "\n".join(lines)


def evaluate_pull_request(
    pr_body: str,
    *,
    fetch_issue: IssueFetcher | None = None,
    fetch_issue_facts: IssueFactsFetcher | None = None,
    fetch_changed_files: Callable[[], list[str]] | None = None,
    fetch_siblings: SiblingFetcher | None = None,
    author_trusted: bool = False,
    author_outsider: bool = False,
    advisory_checks: frozenset[str] = _ADVISORY_CHECKS,
) -> TpmEvaluation:
    """Pure: run the DoR rules over pr_body and return the rollup.

    `chief_rule` decides first. A skip rule (a fleet Loom lane footer,
    explicit opt-out, or an agent marker from an author who is not a
    trusted operator) runs only the operator hold and needs no issue fetch.
    With no pending hold, it returns a NEUTRAL rollup with one skipped row.
    `author_trusted` comes from `is_trusted_operator` on the PR object at
    the impure call site; the default False keeps the
    pre-#1251 skip for a caller that cannot say. A trusted operator's
    footer naming lane `operator-session` is checked, not skipped (#1318).
    `author_outsider` comes from `is_outside_human`: an outside human's
    PR is checked whatever markers its body carries (grug#1629).

    No network IO, no AWS calls, no logging side-effects. Callers wrap
    the result in `publish_tpm_evaluation(...)` to POST the check-run.

    `fetch_issue` is passed through to check_linked_issue_completeness and
    check_in_scope; `fetch_issue_facts` to check_linked_issue_in_epic;
    `fetch_changed_files` to check_in_scope. When either is None, its
    check fails open (pass, marked `skipped`). `fetch_siblings` gives
    check_linked_issue_completeness the merged PRs on a ticket; None means
    no sibling evidence. Real callers build the
    fetchers via `personas.tpm.issue_fetcher.build_issue_fetcher`. The
    fetchers are parameters passed to the allowlisted `run_all` call.

    Hard-wrapped prose is always advisory. For other checks, org/repo config
    can pass a smaller `advisory_checks` set to promote `in-scope` to blocking.
    """
    rule = chief_rule(
        pr_body, author_trusted=author_trusted, author_outsider=author_outsider,
    )
    if rule not in (RULE_CHECKED, RULE_OPERATOR_CHECKED):
        hold = check_operator_hold(pr_body)
        if not hold.passed:
            return TpmEvaluation(
                passed=False, results=(hold,), conclusion="failure", rule=rule,
            )
        return TpmEvaluation(
            passed=True,
            results=(
                CheckResult(
                    "agent-authored", True, f"{rule}; plan checks skipped",
                    skipped=True,
                ),
            ),
            conclusion="neutral",
            rule=rule,
        )
    results = run_all(
        pr_body,
        fetch_issue=fetch_issue,
        fetch_issue_facts=fetch_issue_facts,
        fetch_changed_files=fetch_changed_files,
        fetch_siblings=fetch_siblings,
    )
    blocking = _blocking_failures(results, advisory_checks)
    conclusion: CheckConclusion = "success" if not blocking else "failure"
    return TpmEvaluation(
        passed=not blocking,
        results=tuple(results),
        conclusion=conclusion,
        rule=rule,
    )


def publish_tpm_evaluation(
    evaluation: TpmEvaluation,
    *,
    installation_id: int,
    owner: str,
    repo: str,
    head_sha: str,
    pr_number: int,
    advisory_checks: frozenset[str] = _ADVISORY_CHECKS,
) -> dict[str, str]:
    """Impure: POST `evaluation` to GitHub's Checks API via the shared seam.

    The seam (`publish_persona_check`, #549/#550) owns the token-retry
    transport (incl. the 401-revoked-token retry that used to live here,
    Codex post-review #50), classifies ANY publish failure into one
    `tpm_publish_failed` signal, and records the Check verdict on both
    paths — a publish failure now leaves an honest errored Activity row
    with `degraded_reason="check_publish_failed"` instead of no row at
    all (the pre-#550 gap). Returns `{"persona": "tpm", "result": ...}`
    where result is "pass"/"fail" on a clean publish, "publish_failed"
    otherwise.
    """
    if evaluation.conclusion == "neutral":
        skip_rule = (
            evaluation.rule if evaluation.rule in _SKIP_TITLES
            else RULE_SKIP_NOT_OPERATOR
        )
        title, summary = _SKIP_TITLES[skip_rule], _skip_summary(skip_rule)
    else:
        title, summary = _summary(list(evaluation.results), advisory_checks)
        if evaluation.rule == RULE_OPERATOR_CHECKED:
            title += _OPERATOR_CHECKED_SUFFIX
    log.info(
        "tpm_publishing",
        extra={
            "installation_id": installation_id,
            "repo": f"{owner}/{repo}",
            "pr_number": pr_number,
            "head_sha": head_sha[:8],
            "passed": evaluation.passed,
        },
    )
    # Chief's `findings_count` is the number of failed BLOCKING DoR checks
    # (0 on pass) — advisory checks (issue-link, loom-footer, in-scope) don't
    # gate, so they don't count toward the block/pass verdict; org/repo config
    # can shrink `advisory_checks` to promote `in-scope` to blocking. TPM never
    # degrades at the eval layer (conclusion is success|failure), so
    # `degraded_reason` stays None; only the seam's publish-failure
    # classification can set one.
    result_map = publish_persona_check(
        persona_key="tpm",
        persona_prefix="tpm",
        check_name=_CHECK_NAME,
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        conclusion=evaluation.conclusion,
        title=title,
        summary=summary,
        findings_count=len(_blocking_failures(evaluation.results, advisory_checks)),
        blocking=True,
        degraded_reason=None,
        success_result="pass" if evaluation.passed else "fail",
        publish_failed_log_name="tpm_publish_failed",
    )
    if result_map["result"] != PUBLISH_FAILED:
        # Static event name — DD monitors key on it. The failure-path
        # outcome log is the seam's `tpm_publish_failed` (same event name
        # the dispatcher emitted pre-migration), so `tpm_published` fires
        # ONLY on a real publish.
        log.info(
            "tpm_published",
            extra={
                "installation_id": installation_id,
                "repo": f"{owner}/{repo}",
                "pr_number": pr_number,
                "head_sha": head_sha[:8],
                "passed": evaluation.passed,
                "failed_checks": [r.name for r in evaluation.results if not r.passed],
                # Fail-open checks that never ran (#782): a pass with a
                # non-empty list here is a pass that was not fully earned.
                "skipped_checks": [r.name for r in _skipped(evaluation.results)],
            },
        )
    return result_map
