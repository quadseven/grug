"""Teller persona - PR walkthrough dispatch (#554, epic #522, T1432).

Fetch the diff + changed-file stats, call `summarize_pr` (best-effort,
degrades to the file list alone), estimate the effort line, and publish
the walkthrough to the Hunt Board's Walkthrough section and to the
`Grug - Teller` check-run summary. Teller posts no comment of its own
(every new comment is an email); a comment an older version left on an
open pull request is not touched. Never blocks. Runs off the ACK path via
the generic async-persona machinery (#77), same as Guard/Smasher.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import httpx
import private_code
from activity_log import record_check_verdict
from github_app_auth import with_install_token_retry
from github_checks_client import CheckRunResult, patch_check_run, post_check_run

from personas import hunt_recorder
from personas.code_reviewer.engine_private import pull_request_is_private
from personas.review_publish import is_diff_too_large
from personas.tribe import CHECK_TELLER
from personas.walkthrough.effort import estimate_effort
from personas.walkthrough.render import FileStat, walkthrough_body

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.walkthrough")

_API = "https://api.github.com"
_TIMEOUT = 10.0
_MAX_FILE_PAGES = 5  # 5 x 100 = 500 files max - a bound, not a guess


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _repo_path(owner: str, repo: str) -> str:
    return f"{quote(owner, safe='')}/{quote(repo, safe='')}"


def _fetch_pr_diff(token: str, owner: str, repo: str, pull_number: int) -> str:
    resp = httpx.get(
        f"{_API}/repos/{_repo_path(owner, repo)}/pulls/{pull_number}",
        headers={**_headers(token), "Accept": "application/vnd.github.diff"},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.text


def _pr_is_closed(token: str, owner: str, repo: str, pull_number: int) -> bool:
    """Whether the pull request is closed (merged or not) now. A failed read
    says False, so the walkthrough still posts as before."""
    try:
        resp = httpx.get(
            f"{_API}/repos/{_repo_path(owner, repo)}/pulls/{pull_number}",
            headers=_headers(token),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json().get("state") == "closed"
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def _fetch_pr_files(
    token: str,
    owner: str,
    repo: str,
    pull_number: int,
) -> tuple[list[FileStat], bool]:
    """Paginated `/files` fetch -> (FileStat list, truncated). GitHub's own
    endpoint caps at 3000 files - well above our _MAX_FILE_PAGES bound - so
    a monorepo migration or generated-file dump can legitimately exceed our
    cap. `truncated=True` when the cap was hit with a still-full last page,
    so the caller can say so honestly instead of presenting a truncated
    count as exact (no summary yet - filled in from the LLM response, if
    any, after)."""
    out: list[FileStat] = []
    truncated = False
    for page in range(1, _MAX_FILE_PAGES + 1):
        resp = httpx.get(
            f"{_API}/repos/{_repo_path(owner, repo)}/pulls/{pull_number}/files",
            params={"per_page": 100, "page": page},
            headers=_headers(token),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        batch = resp.json()
        out.extend(
            FileStat(
                path=str(f.get("filename", "")),
                additions=int(f.get("additions", 0)),
                deletions=int(f.get("deletions", 0)),
            )
            for f in batch
        )
        if len(batch) < 100:
            break
        if page == _MAX_FILE_PAGES:
            truncated = True
    return out, truncated


def _external_id(owner: str, repo: str, pull_number: int, head_sha: str) -> str:
    return f"grug-teller:{owner}/{repo}#{pull_number}:{head_sha}"


_PLACEHOLDER_TITLE = "Teller walking the diff"
_PLACEHOLDER_SUMMARY = (
    "Grug read the files. Teller now walks the diff and writes the summary. "
    "This check updates in place when Teller is done."
)


def _start_check_run(
    installation_id: int,
    owner: str,
    repo: str,
    pull_number: int,
    head_sha: str,
) -> int | None:
    """Post the `Grug - Teller` check run as `in_progress` before the slow
    summary call (grug#695), so the PR shows Teller working instead of
    nothing. Returns the new run's id, which the final publish PATCHes in
    place, or None when the post failed or returned no id: the final
    publish then creates the run as before. Never raises; the placeholder is
    a courtesy, the walkthrough is the work."""
    try:
        created = with_install_token_retry(
            installation_id,
            lambda token: post_check_run(
                token, owner, repo,
                CheckRunResult(
                    name=CHECK_TELLER, head_sha=head_sha, status="in_progress",
                    conclusion=None, title=_PLACEHOLDER_TITLE,
                    summary=_PLACEHOLDER_SUMMARY,
                ),
                external_id=_external_id(owner, repo, pull_number, head_sha),
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError, RuntimeError) as e:
        log.warning(
            "walkthrough_placeholder_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
        return None
    run_id = created.get("id") if isinstance(created, dict) else None
    if isinstance(run_id, int) and not isinstance(run_id, bool):
        return run_id
    log.warning(
        "walkthrough_placeholder_no_id",
        extra={"installation_id": installation_id, "pr": f"{owner}/{repo}#{pull_number}"},
    )
    return None


def _settle_placeholder(
    installation_id: int,
    owner: str,
    repo: str,
    pull_number: int,
    head_sha: str,
    run_id: int | None,
    *,
    conclusion: str,
    title: str,
    summary: str,
) -> None:
    """Resolve an in-progress placeholder to a terminal state on a path that
    publishes no walkthrough, so the check never sits on "walking" (grug#695
    criterion 5's rule, applied to Teller). Never raises: the check-run
    reconciler's stuck sweep is the backstop when this PATCH fails too."""
    if run_id is None:
        return
    try:
        with_install_token_retry(
            installation_id,
            lambda token: patch_check_run(
                token, owner, repo, run_id,
                CheckRunResult(
                    name=CHECK_TELLER, head_sha=head_sha, status="completed",
                    conclusion=conclusion,  # type: ignore[arg-type]
                    title=title, summary=summary,
                ),
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError, RuntimeError) as e:
        log.warning(
            "walkthrough_placeholder_settle_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo}#{pull_number}",
                "kind": type(e).__name__,
            },
        )


def _publish_check_run(
    token: str,
    owner: str,
    repo: str,
    pull_number: int,
    head_sha: str,
    title: str,
    body: str,
    run_id: int | None = None,
) -> None:
    result = CheckRunResult(
        name=CHECK_TELLER, head_sha=head_sha, status="completed",
        conclusion="success", title=title, summary=body,
    )
    if run_id is not None:
        # Update the placeholder in place: one Teller run per head, not two.
        patch_check_run(token, owner, repo, run_id, result)
        return
    post_check_run(
        token, owner, repo, result,
        external_id=_external_id(owner, repo, pull_number, head_sha),
    )


def _log_fetch_failed(
    e: Exception,
    *,
    phase: str,
    installation_id: int,
    owner: str,
    repo_name: str,
    pull_number: int,
) -> None:
    """Log a fetch failure with the PHASE it happened in + the real status
    code on an HTTPStatusError - "HTTPStatusError" alone can't distinguish
    a full auth outage from a page-3 rate limit, and both look identical
    without this."""
    extra: dict[str, Any] = {
        "installation_id": installation_id,
        "pr": f"{owner}/{repo_name}#{pull_number}",
        "phase": phase,
        "kind": type(e).__name__,
    }
    if isinstance(e, httpx.HTTPStatusError):
        extra["status_code"] = e.response.status_code
    log.warning("walkthrough_fetch_failed", extra=extra)


def _self_recover(
    installation_id: int,
    owner: str,
    repo_name: str,
    pull_number: int,
) -> None:
    """Enqueue ONE durable rerun on the SAME rerun lane Elder/Guard/Smasher
    use for an unhandled dispatch error (#554 peer review, CONFIRMED 3x -
    codex/poolside/spark independently). Teller's dispatch never raises
    (matching the sibling contract - see this function's docstring), so
    `_run_job`'s claim-then-dispatch ordering would otherwise consume the
    head-SHA claim on a transient fetch/publish failure with NOTHING
    published and no retry ever firing - permanently suppressing the
    walkthrough for that SHA. `rerun` is webhook-only (this shared module
    is also importable by the api service, where the rerun consumer never
    runs), so the import stays inside the function - same pattern as
    webhook_dispatch.py's async_dispatch import. Best-effort: an enqueue
    failure here must not turn a degrade path into a raise."""
    try:
        from rerun import enqueue_rerun  # lazy: webhook-only

        enqueue_rerun(
            install_id=installation_id,
            repo=f"{owner}/{repo_name}",
            pr_number=pull_number,
            persona="walkthrough",
        )
    except Exception as e:  # noqa: BLE001 - best-effort, never escalate a degrade
        log.warning(
            "walkthrough_self_recover_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )


def _emit_degraded_metric(degraded: bool) -> None:
    """Best-effort observability signal: repeated LLM-summary degradation
    is invisible on the Activity feed (conclusion stays "success" - see
    the call site), so a DD monitor needs its own gauge to catch it."""
    try:
        from observability import emit_gauge  # type: ignore

        emit_gauge("grug.teller.summary_degraded", 1 if degraded else 0)
    except Exception as e:  # noqa: BLE001 - telemetry never breaks the walkthrough
        # A silent swallow here would hide a real import/signature bug in
        # observability.emit_gauge indefinitely (FLINT) - debug, not
        # warning, since a missing gauge is never itself an operator page.
        log.debug(
            "walkthrough_emit_degraded_metric_failed",
            extra={"kind": type(e).__name__},
        )


def dispatch_walkthrough_review(
    payload: dict[str, Any],
    *,
    blocking: bool,
) -> dict[str, str]:
    """Entry point - one Teller walkthrough pass. `blocking` is unused
    (Teller has no blocking mode - registry requires the parameter for
    the shared async-job contract). Never raises on the guarded surfaces:
    every HTTPStatusError/RequestError/RuntimeError from the diff/files
    fetch or the comment publish degrades to a logged, structured result
    (fetch_failed/publish_failed), matching Smasher's dispatch guard for
    the token-exchange RuntimeError case."""
    del blocking  # advisory-only persona; kept for the shared call contract
    pr = payload["pull_request"]
    repo = payload["repository"]
    installation = payload["installation"]
    owner = repo["owner"]["login"]
    repo_name = repo["name"]
    pull_number = int(pr["number"])
    head_sha = pr["head"]["sha"]
    installation_id = int(installation["id"])
    started_at = hunt_recorder.now()

    # grug#1439: a PR the base-ref `.grug.yaml` `skip_prs` matches gets no
    # walkthrough comment. Lazy import: Elder's dispatch module owns the
    # base-ref config fetch, so both personas read the same file the same way.
    from personas.code_reviewer.dispatch import pr_skip_rule

    try:
        skip_rule = pr_skip_rule(
            pr, installation_id, owner, repo_name, repository=repo,
        )
    except RuntimeError:
        # Token exchange failed; the diff fetch below hits the same wall and
        # takes the established fetch_failed path.
        skip_rule = None
    if skip_rule is not None:
        log.info(
            "walkthrough_skipped_by_config",
            extra={"pr": f"{owner}/{repo_name}#{pull_number}", "rule": skip_rule},
        )
        return {
            "persona": "walkthrough", "result": "skipped_config",
            "skipped_by": skip_rule,
        }

    diff_text: str | None
    try:
        diff_text = with_install_token_retry(
            installation_id,
            lambda token: _fetch_pr_diff(token, owner, repo_name, pull_number),
        )
    except (httpx.HTTPStatusError, httpx.RequestError, RuntimeError) as e:
        if isinstance(e, httpx.HTTPStatusError) and is_diff_too_large(e):
            log.info(
                "walkthrough_diff_too_large_degrading",
                extra={
                    "installation_id": installation_id,
                    "pr": f"{owner}/{repo_name}#{pull_number}",
                },
            )
            diff_text = None
        else:
            _log_fetch_failed(
                e,
                phase="diff",
                installation_id=installation_id,
                owner=owner,
                repo_name=repo_name,
                pull_number=pull_number,
            )
            _self_recover(installation_id, owner, repo_name, pull_number)
            return {"persona": "walkthrough", "result": "fetch_failed"}

    try:
        files, files_truncated = with_install_token_retry(
            installation_id,
            lambda token: _fetch_pr_files(token, owner, repo_name, pull_number),
        )
    except (httpx.HTTPStatusError, httpx.RequestError, RuntimeError) as e:
        # The diff fetch above already succeeded and is discarded here -
        # acceptable (the whole walkthrough needs both), but the log must
        # say WHICH call failed so a diff-outage and a files-outage don't
        # look identical.
        _log_fetch_failed(
            e,
            phase="files",
            installation_id=installation_id,
            owner=owner,
            repo_name=repo_name,
            pull_number=pull_number,
        )
        _self_recover(installation_id, owner, repo_name, pull_number)
        return {"persona": "walkthrough", "result": "fetch_failed"}
    if files_truncated:
        # GitHub's own /files cap is 3000 - well above our _MAX_FILE_PAGES
        # bound - so a monorepo migration or generated-file dump can
        # legitimately exceed it. Every downstream number (line count,
        # effort estimate, comment text) is computed off the truncated
        # list; say so, never present it as exact.
        log.warning(
            "walkthrough_file_fetch_capped",
            extra={
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "files_seen": len(files),
            },
        )

    lines_changed = sum(f.additions + f.deletions for f in files)
    # grug#695: show Teller working before the slow summary call.
    run_id = _start_check_run(installation_id, owner, repo_name, pull_number, head_sha)
    degraded = False
    llm_summary = None
    if diff_text is not None:
        try:
            from llm_client import (
                PrContext, summarize_pr,  # lazy: heavy import, webhook+api both use this module
            )

            pr_context: PrContext = {
                "installation_id": installation_id,
                "repo": f"{owner}/{repo_name}",
                "pr_number": pull_number,
                "head_sha": head_sha,
                "repo_private": private_code.repo_private(payload),
            }
            if not private_code.private_or_unknown(pr_context):
                pr_context["engine_private"] = pull_request_is_private(
                    pr, installation_id=installation_id, owner=owner, repo=repo_name,
                )
            llm_summary = summarize_pr(
                diff_text, [f.path for f in files], installation_id, pr_context=pr_context,
            )
        except Exception as e:  # noqa: BLE001 - a summary hiccup must not drop the walkthrough
            log.warning(
                "walkthrough_summarize_failed",
                extra={
                    "pr": f"{owner}/{repo_name}#{pull_number}",
                    "kind": type(e).__name__,
                },
            )

    if llm_summary is not None:
        summary = llm_summary.summary
        blurbs = llm_summary.file_summaries
        model_effort = llm_summary.effort
        files = [
            FileStat(
                path=f.path,
                additions=f.additions,
                deletions=f.deletions,
                summary=blurbs.get(f.path),
            )
            for f in files
        ]
    else:
        degraded = True
        summary = None
        model_effort = None

    effort = estimate_effort(
        file_count=len(files),
        lines_changed=lines_changed,
        model_effort=model_effort,
    )

    # #675: possibly-related prior hunts. Best-effort and bounded (one list
    # call + at most 5 file fetches, all inside one 12s budget); a failure
    # just omits the section.
    related = []
    try:
        from personas.walkthrough.related import find_related_prs

        related = with_install_token_retry(
            installation_id,
            lambda token: find_related_prs(
                token,
                owner,
                repo_name,
                pull_number,
                [f.path for f in files],
                pr.get("title", ""),
            ),
        )
    except Exception as e:  # noqa: BLE001 - related hunts are enrichment
        log.info(
            "walkthrough_related_failed",
            extra={
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )

    # A walkthrough that lands after the merge is one more email with nothing
    # left to review: a lane pull request got one 6.5 minutes after it merged
    # (2026-10-18). Checked here, after the slow summary, not at the start.
    try:
        closed = with_install_token_retry(
            installation_id,
            lambda token: _pr_is_closed(token, owner, repo_name, pull_number),
        )
    except RuntimeError:
        closed = False
    if closed is True:
        log.info(
            "walkthrough_skipped_closed",
            extra={"pr": f"{owner}/{repo_name}#{pull_number}"},
        )
        _settle_placeholder(
            installation_id, owner, repo_name, pull_number, head_sha, run_id,
            conclusion="skipped",
            title="Teller skipped: pull request closed",
            summary="The pull request closed before Teller finished, so no walkthrough.",
        )
        return {"persona": "walkthrough", "result": "skipped_closed"}

    board_body = walkthrough_body(
        summary=summary,
        files=files,
        effort=effort,
        head_sha=head_sha,
        files_truncated=files_truncated,
    )
    # The check run has no Related context list of its own; the board does.
    body = walkthrough_body(
        summary=summary,
        files=files,
        effort=effort,
        head_sha=head_sha,
        files_truncated=files_truncated,
        related=related,
    )
    title = (
        f"Teller walked {'at least ' if files_truncated else ''}"
        f"{len(files)} file(s), effort={effort}"
    )

    try:
        with_install_token_retry(
            installation_id,
            lambda token: _publish_check_run(
                token, owner, repo_name, pull_number, head_sha, title, body,
                run_id=run_id,
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError, RuntimeError) as e:
        log.warning(
            "walkthrough_publish_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
        _settle_placeholder(
            installation_id, owner, repo_name, pull_number, head_sha, run_id,
            conclusion="neutral",
            title="Teller could not publish",
            summary="Teller could not publish its walkthrough. A retry is queued.",
        )
        _self_recover(installation_id, owner, repo_name, pull_number)
        return {"persona": "walkthrough", "result": "publish_failed"}

    # conclusion stays "success" - the walkthrough WAS published; degraded_reason
    # is reserved for "Grug could not evaluate at all" (Elder/Guard's LLM
    # outage), which overstates this case (the file table still delivers real
    # value). The summary text + a best-effort gauge (same shape as
    # ticket-compliance's _emit_metric) are the honest signal for "the
    # AI-authored prose fell back" without lying the OTHER way on the
    # Activity badge.
    _emit_degraded_metric(degraded)
    # Hunt Board (#1207): the walkthrough and related hunts live in the PR's
    # canonical review session. The summary call reports no model, so a
    # fallback summary is named as such rather than leaving a blank.
    hunt_recorder.record_walkthrough(
        hunt_recorder.PrRef(installation_id, owner, repo_name, pull_number),
        head_sha=head_sha,
        trigger=str(payload.get("action", "")),
        started_at=started_at,
        backend="",
        model="deterministic-fallback" if degraded else "",
        text=board_body,
        related=tuple(f"#{r.number} {r.title} ({r.reason})" for r in related),
    )
    record_check_verdict(
        install_id=installation_id,
        persona_key="walkthrough",
        repo=f"{owner}/{repo_name}",
        pr_number=pull_number,
        head_sha=head_sha,
        conclusion="success",
        summary=(
            f"Teller walked {'at least ' if files_truncated else ''}"
            f"{len(files)} file(s), effort={effort}"
            + (" (LLM summary degraded to fallback)" if degraded else "")
        ),
        findings_count=0,
        blocking=False,
    )
    return {"persona": "walkthrough", "result": "degraded" if degraded else "pass"}
