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
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

from activity_log import record_check_verdict
from github_app_auth import with_install_token_retry
from github_checks_client import CheckRunResult, post_check_run
from github_reviews_client import get_review_comments, post_review
from llm_client import _JUDGE_MAX_FINDINGS
from markdown_safety import neutralize_mentions
from personas.code_reviewer.diff_parser import DiffParseError, parse_diff
from personas import hunt_recorder
from personas.code_reviewer import hunt_link
from personas.code_reviewer.dispatch import build_review_result
from personas.code_reviewer.iac_scan import scan_iac
from personas.code_reviewer.persona import CodeReviewEvaluation, with_extra_findings
from personas.code_reviewer.sast import judge_candidates, scan_candidates
from personas.code_reviewer.sca import scan_dependencies
from personas.code_reviewer.secret_scan import scan_secrets
from personas.review_publish import (
    MAX_CONTEXT_FILES,
    ReviewMode,
    fetch_file_contents,
    fetch_pr_diff,
    pair_review_comments,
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


def _summary_markdown(evaluation: CodeReviewEvaluation) -> tuple[str, str]:
    """Guard-voice (title, summary) for the check-run output."""
    # Same closed caveman chip alphabet as Elder Markings (CR-dense scan).
    from personas.code_reviewer.dispatch import severity_chip

    if evaluation.degraded_reason:
        title = f"👁 Guard eyes clouded ({evaluation.degraded_reason})"
        return title, (
            "Grug Guard could not watch the pass this time. The mist: "
            f"`{evaluation.degraded_reason}`. This only counsel - merge "
            "not blocked."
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
    lies": degraded is never a pass). Best-effort publish."""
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
                external_id=f"grug-guard:{owner}/{repo}#{pull_number}:{head_sha}",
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
) -> CodeReviewEvaluation:
    """Run the four security candidate scanners and exploitability judge,
    degrading to neutral when coverage or evaluation fails with no confirmed
    findings."""
    # The security pipeline, moved VERBATIM from Elder's dispatch (#466):
    # four candidate sources -> ONE exploitability-judge pass (recall from
    # the engines, precision from the judge). Secrets FIRST so a committed
    # live credential survives the judge-budget truncation on a noisy PR.
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")
    try:
        candidates = (
            scan_secrets(hunks)
            + scan_candidates(hunks, file_contents=file_contents)
            + scan_dependencies(hunks)
            + scan_iac(hunks)
        )
        if len(candidates) > _JUDGE_MAX_FINDINGS:
            log.info(
                "security_candidates_truncated_to_judge_budget",
                extra={
                    "installation_id": installation_id,
                    "total": len(candidates),
                    "max": _JUDGE_MAX_FINDINGS,
                },
            )
            candidates = candidates[:_JUDGE_MAX_FINDINGS]
            degraded_reason = "security_candidates_truncated"
        judge_failed = False

        def _on_judge_status(ok: bool) -> None:
            nonlocal judge_failed
            if not ok:
                judge_failed = True

        security_findings = judge_candidates(
            candidates,
            hunks,
            installation_id,
            pr_context={
                "installation_id": installation_id,
                "repo": f"{owner}/{repo_name}",
                "pr_number": pull_number,
                "head_sha": head_sha,
            },
            file_contents=file_contents,
            judge_status=_on_judge_status,
        )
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
    if not evaluation.findings and degraded_reason is not None:
        return CodeReviewEvaluation(
            findings=(),
            conclusion="neutral",
            degraded_reason=degraded_reason,
        )
    return evaluation


def _record_guard_run(
    ref: hunt_recorder.PrRef, meta: hunt_recorder.RunMeta,
    evaluation: CodeReviewEvaluation, file_contents: dict[str, str],
    changed_paths: tuple[str, ...], comment_ids: hunt_link.CommentIds,
    check_run_id: int | None, coverage_issue: str | None,
) -> None:
    def anchors(prior):
        if evaluation.degraded_reason or coverage_issue:
            return {}
        return hunt_link.anchors_for(
            prior, file_contents, frozenset(changed_paths), delta=False, persona="guard",
        )

    hunt_recorder.record_run(
        ref, meta,
        findings=hunt_link.observe(
            evaluation.findings, file_contents, comment_ids, persona="guard",
        ),
        anchors=anchors, check_run_id=check_run_id,
        error=evaluation.degraded_reason or "",
    )


def _guard_comment_ids(
    ref: hunt_recorder.PrRef, review_id: int, findings,
) -> hunt_link.CommentIds:
    try:
        comments = with_install_token_retry(
            ref.install_id,
            lambda token: get_review_comments(
                token, ref.owner, ref.repo, pull_number=ref.pr_number, review_id=review_id,
            ),
        )
    except (httpx.HTTPError, RuntimeError, TypeError, ValueError) as exc:
        log.warning("guard_comment_ids_unavailable", extra={"kind": type(exc).__name__})
        return {}
    return {
        (finding.file, finding.rule_name, finding.line): comment_id
        for comment_id, finding in pair_review_comments(comments, findings)
    }


def dispatch_guard_review(
    payload: dict[str, Any], *, blocking: bool,
) -> dict[str, str]:
    """Entry point - one Guard security pass. Same never-raises degrade
    contract as Elder's `dispatch_code_review`: fetch/parse failures,
    scan failures, and publish 5xx all degrade to advisory neutral."""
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
    ref = hunt_recorder.PrRef(installation_id, owner, repo_name, pull_number)
    meta = hunt_recorder.RunMeta("guard", head_sha, action, hunt_recorder.now())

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

    evaluation = _evaluate_security(
        hunks,
        file_contents,
        installation_id=installation_id,
        owner=owner,
        repo_name=repo_name,
        pull_number=pull_number,
        head_sha=head_sha,
        degraded_reason=degraded_reason,
    )

    # Publish: check-run + inline review on independent surfaces, same
    # dual-publish discipline as Elder. The dedup path is SHARED (Elder's
    # helpers + the grug-rule comment markers), not forked.
    outcome = plan_publish(evaluation, mode=mode)
    conclusion, event = outcome.conclusion, outcome.event
    title, summary = _summary_markdown(evaluation)
    check_publish_failed = False
    check_run_id = None
    try:
        check_run = with_install_token_retry(
            installation_id,
            lambda token: post_check_run(
                token, owner, repo_name,
                CheckRunResult(
                    name=_CHECK_NAME, head_sha=head_sha, status="completed",
                    conclusion=conclusion, title=title, summary=summary,
                ),
                external_id=f"grug-guard:{owner}/{repo_name}#{pull_number}:{head_sha}",
            ),
        )
        check_run_id = (check_run or {}).get("id")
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

    review_publish_failed = False
    prior_keys: frozenset[str] = frozenset()
    if action in {"synchronize", "reopened"}:
        prior_keys, _dedup_degraded = prior_finding_keys(
            installation_id, owner, repo_name, pull_number,
        )
    comment_ids: hunt_link.CommentIds = {}
    review_result, posted_findings = build_review_result(
        evaluation, head_sha=head_sha, event=event, prior_keys=prior_keys,
        persona="guard",
    )
    if review_result is not None:
        try:
            posted = with_install_token_retry(
                installation_id,
                lambda token: post_review(
                    token, owner, repo_name,
                    pull_number=pull_number, result=review_result,
                ),
            )
            if review_id := (posted or {}).get("id"):
                comment_ids = _guard_comment_ids(ref, review_id, posted_findings)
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

    _record_guard_run(
        ref, meta, evaluation, file_contents, changed_paths, comment_ids,
        check_run_id, degraded_reason,
    )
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
