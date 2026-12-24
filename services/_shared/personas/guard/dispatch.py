"""Guard persona dispatch (#466, epic #464 slice 2, ADR-0012).

The security suite that shipped INSIDE Elder - four deterministic
candidate sources (SAST `sast.py`, dependency-CVE `sca.py`, committed
secrets `secret_scan.py`, IaC misconfig `iac_scan.py`) feeding the ONE
exploitability judge (`judge_candidates`) - now posts its OWN check-run
("Grug - Guard") with its own advisory/blocking flag. Elder keeps the
LLM diff review; users can see, toggle, and (eventually) block on
security findings separately.

OWNERSHIP BY IMPORT, not file move (ADR-0012): the detector modules stay
under `personas/code_reviewer/` so the SAST benchmark harness, the
drift-lint pair list, and every historical import keep working; Guard is
their dispatch owner. The shared fetch/publish helpers are imported from
Elder's dispatch module for the same reason - extracting a shared
package is #77's job, re-triggered by this third persona.

Advisory-first contract mirrors Elder's: `blocking=False` (default per
RepoConfig.guard_blocking) forces neutral/COMMENT; degraded runs are
ALWAYS neutral ("no lies", ADR-0003) and recorded as errored Activity
rows.

A secret finding without a verdict is one thing more: the check says so and
Elder does not approve the head until a later Guard run has the verdict
(`personas.code_reviewer.secret_wait`).
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

import private_code
from activity_log import record_check_verdict
from adapters.install_store import is_elder_paused, is_persona_enabled
from github_app_auth import with_install_token_retry
from github_checks_client import CheckRunResult, post_check_run
from github_reviews_client import post_review
from llm_client import _JUDGE_MAX_FINDINGS, PrContext
from markdown_safety import neutralize_mentions
from personas.code_reviewer import secret_wait
from personas.code_reviewer.diff_parser import DiffParseError, parse_diff
from personas.code_reviewer.dispatch import (
    build_review_result, withdraw_approvals_awaiting_judge,
)
from personas.code_reviewer.engine_private import pull_request_is_private
from personas.code_reviewer.iac_scan import scan_iac
from personas.code_reviewer.persona import CodeReviewEvaluation, with_extra_findings
from personas.code_reviewer.sast import judge_candidates, scan_candidates
from personas.code_reviewer.sca import extract_changed_deps, scan_dependencies
from personas.code_reviewer.secret_scan import scan_secrets
from personas.code_reviewer.secret_wait import (
    Knows, guard_external_id, marked_summary, run_start, with_retries,
)
from personas.review_publish import (
    MAX_CONTEXT_FILES,
    ReviewMode,
    fetch_file_contents,
    fetch_pr_diff,
    plan_publish,
    prior_finding_keys,
)
from personas.tribe import CHECK_GUARD

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.guard")

_CHECK_NAME = CHECK_GUARD


def _md_code_span(text: str) -> str:
    """A path or rule name for a single backtick-wrapped table cell: no
    backtick may end the span early and no newline may add a row."""
    cleaned = (text or "").replace("`", "").replace("\r", " ").replace("\n", " ")
    return re.sub(r" +", " ", cleaned).strip() or "?"


def _md_table_cell(text: str) -> str:
    """Finding prose for a table cell. A finding message carries judge
    prose and the raw PR line, so a `|` would split the row, a newline
    would add one, an unterminated fence would swallow the rest of the
    summary, and a mention would notify a real account under the App's
    authority. Elder's Markings table applies the same rules."""
    cleaned = re.sub(r"`{3,}", "``", text or "")
    cleaned = neutralize_mentions(re.sub(r"~{3,}", "~~", cleaned))
    cleaned = cleaned.replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return re.sub(r" +", " ", cleaned).strip()


def _summary_markdown(
    evaluation: CodeReviewEvaluation, *, waits: bool = False, deps_unchecked: bool = False,
) -> tuple[str, str]:
    """Guard-voice (title, summary) for the check-run output. `deps_unchecked`
    says the PR pins packages nobody looked up, so the result never reads as
    if they were clean."""
    title, summary = _verdict_markdown(evaluation, waits=waits)
    if not deps_unchecked:
        return title, summary
    if not evaluation.findings and not evaluation.degraded_reason:
        title = "🪨 Guard find no evil in what it looked at (dependencies not checked)"
        summary = (
            "Grug Guard watch the diff for leaked secrets, weak code, and open "
            "doors. Nothing evil pass there."
        )
    return title, f"{summary}\n\n{_DEPS_NOT_CHECKED}"


_DEPS_NOT_CHECKED = (
    "Dependency check did not run: Guard looks up known advisories at a public "
    "service, and package names from a private repository are not sent there. "
    "The packages this pull request pins were not checked."
)


def _verdict_markdown(
    evaluation: CodeReviewEvaluation, *, waits: bool,
) -> tuple[str, str]:
    # Same closed caveman chip alphabet as Elder Markings (CR-dense scan).
    from personas.code_reviewer.dispatch import severity_chip

    if evaluation.degraded_reason:
        title = f"👁 Guard eyes clouded ({evaluation.degraded_reason})"
        return title, (
            "Grug Guard could not watch the pass this time. The mist: "
            f"`{evaluation.degraded_reason}`."
            + ("" if waits else " This only counsel - merge not blocked.")
        )
    if not evaluation.findings:
        title = "🪨 Guard find no evil"
        return title, (
            "Grug Guard watch the diff for leaked secrets, weak code, sick "
            "dependencies, and open doors. Nothing evil pass. Guard nod."
        )
    blocking = sum(
        1 for f in evaluation.findings if f.severity in ("high", "critical")
    )
    title = (
        f"🔥 Guard see evil - {blocking} blocking / "
        f"{len(evaluation.findings)} finding(s) in all"
    )
    rows = ["| Severity | File | Line | Rule | Message |", "|---|---|---|---|---|"]
    for f in evaluation.findings:
        rows.append(
            f"| {severity_chip(f.severity)} | `{_md_code_span(f.file)}` | {f.line} | "
            f"`{_md_code_span(f.rule_name)}` | {_md_table_cell(f.message)} |"
        )
    return title, "\n".join(rows)


def _publish_degraded(
    installation_id: int, owner: str, repo: str, pull_number: int,
    head_sha: str, *, reason: str,
) -> dict[str, str]:
    """Neutral Guard check-run for a run that could not evaluate ("no
    lies": degraded is never a pass). Best-effort publish. The run
    judged nothing, so the check carries no mark (`secret_wait`)."""
    evaluation = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason=reason,
    )
    title, summary = _summary_markdown(evaluation)
    try:
        with_install_token_retry(
            installation_id,
            lambda token: post_check_run(
                token, owner, repo,
                CheckRunResult(
                    name=_CHECK_NAME, head_sha=head_sha, status="completed",
                    conclusion="neutral", title=title, summary=summary,
                ),
                external_id=guard_external_id(owner, repo, pull_number, head_sha),
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.error(
            "guard_degraded_publish_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
    return {"persona": "guard", "result": "degraded"}


def _ask_elder_again(
    installation_id: int, repo_id: int, owner: str, repo_name: str,
    pull_number: int, head_sha: str, ended: str,
) -> None:
    """Queue a fresh Elder review of a head whose secret findings now have
    their verdicts, where Elder is on and not paused. The job is keyed by the
    wait that `ended`, so a second wait on the same head gets its own.
    Best-effort: `/grug improve` asks for the same."""
    pr = f"{owner}/{repo_name}#{pull_number}"
    try:
        if not is_persona_enabled(installation_id, repo_id, "code_reviewer") or is_elder_paused(
            install_id=installation_id, repo=f"{owner}/{repo_name}", pr_number=pull_number,
        ):
            return
        from rerun import enqueue_rerun  # lazy: webhook-only

        enqueue_rerun(
            install_id=installation_id, repo=f"{owner}/{repo_name}",
            pr_number=pull_number, persona="elder",
            dedup_key=f"guard-judged:{ended}:{head_sha}",
        )
        log.info("guard_judged_elder_review_queued", extra={"pr": pr})
    except Exception as e:  # noqa: BLE001 - logged; Guard's own result stands
        log.error(
            "guard_judged_elder_review_not_queued",
            extra={"pr": pr, "kind": type(e).__name__},
        )


def _settle_elder(
    installation_id: int, repo_id: int, owner: str, repo_name: str, pull_number: int,
    head_sha: str, *, knows: Knows, started: str, landed: bool,
) -> None:
    """Elder's side of this Guard run, once its check is posted, by what all
    Guard runs of the head say (`secret_wait`): a waiting head loses its
    approvals, and the end of a wait asks for a fresh review. When the runs
    cannot be read, this run goes by itself: one review too many is the
    cheap side.

    The state lives in the check, and Elder cannot see one that did not land.
    Where the head waits or waited, this raises then: the queue brings the
    job back a bounded number of times."""
    if not knows:
        return
    try:
        state = secret_wait.read_head_state(
            installation_id, owner, repo_name, pull_number, head_sha,
        ).including(knows, started)
        waits, ended = state.waits, state.ended_wait
    except Exception as e:  # noqa: BLE001 - this run's own word stands in
        log.warning(
            "guard_head_state_unreadable",
            extra={"pr": f"{owner}/{repo_name}#{pull_number}", "kind": type(e).__name__},
        )
        waits, ended = knows == "waits", started if knows == "judged" else ""
    if waits:
        withdraw_approvals_awaiting_judge(
            installation_id, owner, repo_name, pull_number, head_sha,
        )
    elif ended and landed:
        _ask_elder_again(
            installation_id, repo_id, owner, repo_name, pull_number, head_sha, ended,
        )
    if not landed and (waits or ended):
        raise RuntimeError("Guard's check with the state of a secret finding did not land")


def _evaluate_security(
    hunks: tuple[Any, ...],
    file_contents: dict[str, str],
    *,
    installation_id: int,
    owner: str,
    repo_name: str,
    pull_number: int,
    head_sha: str,
    degraded_reason: str | None,
    pull_request: dict[str, Any],
    pr_context: PrContext,
) -> tuple[CodeReviewEvaluation, Knows]:
    """Run the four security candidate scanners and exploitability judge,
    degrading to neutral when coverage or evaluation fails with no confirmed
    findings. The second value is what this run knows about the head's
    secret findings (`secret_wait`), beside any finding with its verdict."""
    knows: Knows = ""
    # The security pipeline, moved VERBATIM from Elder's dispatch (#466):
    # four candidate sources -> ONE exploitability-judge pass (recall from
    # the engines, precision from the judge). Secrets FIRST so a committed
    # live credential survives the judge-budget truncation on a noisy PR.
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")
    try:
        # A secret found here waits from now on, whatever breaks after it.
        secrets = tuple(scan_secrets(hunks))
        knows = "waits" if secrets else "judged"
        if extract_changed_deps(hunks) and not private_code.private_or_unknown(pr_context):
            # The advisory lookup leaves our machines, so the mark counts here too.
            pr_context["engine_private"] = pull_request_is_private(
                pull_request, installation_id=installation_id, owner=owner, repo=repo_name,
            )
        others = (
            scan_candidates(hunks, file_contents=file_contents)
            + (() if private_code.private_or_unknown(pr_context) else scan_dependencies(hunks))
            + scan_iac(hunks)
        )
        candidates = secrets + others
        if len(candidates) > _JUDGE_MAX_FINDINGS:
            log.info(
                "security_candidates_truncated_to_judge_budget",
                extra={
                    "installation_id": installation_id,
                    "total": len(candidates),
                    "max": _JUDGE_MAX_FINDINGS,
                },
            )
            # Every secret is judged, in calls of its own; the rest shares
            # what one call holds.
            candidates = secrets + others[:max(0, _JUDGE_MAX_FINDINGS - len(secrets))]
            degraded_reason = "security_candidates_truncated"
        judge_failed = False

        def _on_judge_status(ok: bool) -> None:
            nonlocal judge_failed
            if not ok:
                judge_failed = True

        unjudged_secrets: list[int] = []
        if candidates and "engine_private" not in pr_context:
            # An `engine:private` review's judge is the in-cluster one only,
            # in Guard as in Elder. An error here ends before any judge call.
            pr_context["engine_private"] = pull_request_is_private(
                pull_request, installation_id=installation_id, owner=owner, repo=repo_name,
            )
        security_findings = judge_candidates(
            candidates,
            hunks,
            installation_id,
            pr_context=pr_context,
            file_contents=file_contents,
            judge_status=_on_judge_status,
            secrets_unjudged=unjudged_secrets.append,
        )
        knows = "waits" if unjudged_secrets else "judged"
        if judge_failed:
            degraded_reason = "security_judge_failed"
        if security_findings:
            evaluation = with_extra_findings(evaluation, security_findings)
            log.info(
                "security_findings_merged",
                extra={
                    "installation_id": installation_id,
                    "pr": f"{owner}/{repo_name}#{pull_number}",
                    "count": len(security_findings),
                },
            )
    except Exception as e:  # noqa: BLE001 — the scan must not kill the check-run publish
        degraded_reason = "security_detection_failed"
        log.warning(
            "security_detection_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
    if knows == "waits" and degraded_reason is None:
        degraded_reason = "security_judge_failed"
    if not evaluation.findings and degraded_reason is not None:
        evaluation = CodeReviewEvaluation(
            findings=(),
            conclusion="neutral",
            degraded_reason=degraded_reason,
        )
    return evaluation, knows


def dispatch_guard_review(
    payload: dict[str, Any], *, blocking: bool,
) -> dict[str, str]:
    """Entry point - one Guard security pass. Same never-raises degrade
    contract as Elder's `dispatch_code_review`: fetch/parse failures,
    scan failures, and publish 5xx all degrade to advisory neutral. One
    exception: a check that did not land on a head where a secret finding
    waits or waited raises, so the job runs again."""
    mode: ReviewMode = "blocking" if blocking else "advisory"
    action = payload.get("action", "")
    pr = payload["pull_request"]
    repo = payload["repository"]
    installation = payload["installation"]
    owner = repo["owner"]["login"]
    repo_name = repo["name"]
    pull_number = int(pr["number"])
    head_sha = pr["head"]["sha"]
    installation_id = int(installation["id"])
    started = run_start()

    try:
        diff_text = with_install_token_retry(
            installation_id,
            lambda token: fetch_pr_diff(token, owner, repo_name, pull_number),
        )
        hunks = parse_diff(diff_text)
    except (httpx.HTTPStatusError, httpx.RequestError, DiffParseError) as e:
        log.warning(
            "guard_fetch_or_parse_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
        degraded = _publish_degraded(
            installation_id, owner, repo_name, pull_number, head_sha,
            reason="fetch_or_parse_failed",
        )
        record_check_verdict(
            install_id=installation_id,
            persona_key="guard",
            repo=f"{owner}/{repo_name}",
            pr_number=pull_number,
            head_sha=head_sha,
            conclusion="neutral",
            summary="Guard could not look — diff fetch/parse failed",
            findings_count=0,
            blocking=blocking,
            degraded_reason="fetch_or_parse_failed",
        )
        return degraded

    # Full-file context (#336) so the judge sees mitigations outside the
    # hunks - best-effort, diff-only on failure.
    changed_paths = tuple(dict.fromkeys(h.file_path for h in hunks))
    degraded_reason: str | None = (
        "security_files_truncated" if len(changed_paths) > MAX_CONTEXT_FILES else None
    )
    try:
        file_contents = with_install_token_retry(
            installation_id,
            lambda token: fetch_file_contents(
                token, owner, repo_name, changed_paths, head_sha
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.info(
            "guard_file_contents_unavailable",
            extra={"pr": f"{owner}/{repo_name}#{pull_number}", "error": str(e)},
        )
        file_contents = {}
        degraded_reason = "security_files_truncated"

    pr_context: PrContext = {
        "installation_id": installation_id,
        "repo": f"{owner}/{repo_name}",
        "pr_number": pull_number,
        "head_sha": head_sha,
    }
    repo_private = private_code.repo_private(payload)
    if repo_private is not None:
        pr_context["repo_private"] = repo_private
    evaluation, knows = _evaluate_security(
        hunks,
        file_contents,
        installation_id=installation_id,
        owner=owner,
        repo_name=repo_name,
        pull_number=pull_number,
        head_sha=head_sha,
        degraded_reason=degraded_reason,
        pull_request=pr,
        pr_context=pr_context,
    )
    deps_unchecked = (
        private_code.private_or_unknown(pr_context) and bool(extract_changed_deps(hunks))
    )

    # Publish: check-run + inline review on independent surfaces, same
    # dual-publish discipline as Elder. The dedup path is SHARED (Elder's
    # helpers + the grug-rule comment markers), not forked.
    outcome = plan_publish(evaluation, mode=mode)
    conclusion, event = outcome.conclusion, outcome.event
    title, summary = _summary_markdown(
        evaluation, waits=knows == "waits", deps_unchecked=deps_unchecked,
    )
    summary = marked_summary(summary, knows, started)
    check_publish_failed = False
    try:
        with_retries(lambda: with_install_token_retry(
            installation_id,
            lambda token: post_check_run(
                token, owner, repo_name,
                CheckRunResult(
                    name=_CHECK_NAME, head_sha=head_sha, status="completed",
                    conclusion=conclusion, title=title, summary=summary,
                ),
                external_id=guard_external_id(owner, repo_name, pull_number, head_sha),
            ),
        ))
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.error(
            "guard_check_run_publish_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
        check_publish_failed = True
    _settle_elder(
        installation_id, int(repo.get("id") or 0), owner, repo_name, pull_number, head_sha,
        knows=knows, started=started, landed=not check_publish_failed,
    )

    review_publish_failed = False
    prior_keys: frozenset[str] = frozenset()
    if action in {"synchronize", "reopened"}:
        prior_keys, _dedup_degraded = prior_finding_keys(
            installation_id, owner, repo_name, pull_number,
        )
    review_result, _posted_findings = build_review_result(
        evaluation, head_sha=head_sha, event=event, prior_keys=prior_keys,
        persona="guard",
    )
    if review_result is not None:
        try:
            with_install_token_retry(
                installation_id,
                lambda token: post_review(
                    token, owner, repo_name,
                    pull_number=pull_number, result=review_result,
                ),
            )
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            log.error(
                "guard_review_publish_failed",
                extra={
                    "installation_id": installation_id,
                    "pr": f"{owner}/{repo_name}#{pull_number}",
                    "kind": type(e).__name__,
                },
            )
            review_publish_failed = True

    outcome = outcome.settled(
        check_publish_failed=check_publish_failed,
        review_publish_failed=review_publish_failed,
    )
    record_check_verdict(
        install_id=installation_id,
        persona_key="guard",
        repo=f"{owner}/{repo_name}",
        pr_number=pull_number,
        head_sha=head_sha,
        conclusion=conclusion,
        summary=title,
        findings_count=len(evaluation.findings),
        blocking=blocking,
        degraded_reason=outcome.feed_degraded_reason,
    )
    return {
        "persona": "guard",
        "result": outcome.result,
    }
