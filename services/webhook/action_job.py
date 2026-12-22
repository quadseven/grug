# WEBHOOK-ONLY (NOT mirrored): mutating slash command jobs the re-run consumer runs.
"""Mutating slash command jobs (`/grug fix`, `/grug docstrings`, `/grug tests`, `/grug autofix`).

The webhook enqueues an action job with `rerun.enqueue_action`; the consumer's
`rerun._run_one` hands a job of kind `action` to `run_action_job` here. Moving
LLM generation and git commits onto the durable rerun queue keeps webhook
acknowledgments fast while serializing mutations per PR in the `action-pr`
FIFO group.

Failures after starting an action never raise past `run_action_job`: SQS
`grug-rerun-jobs.fifo` redrives on raise (`maxReceiveCount=5`), which could
re-run a partially committed mutation and produce duplicate commits. Instead,
the consumer posts the existing error reply on the PR, settles the command
comment's reaction via `_settle_command_reaction`, and returns a terminal
status so the message is deleted.
"""
from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import httpx

from github_app_auth import with_install_token_retry
from rerun import _GH_API, _gh_post, _settle_command_reaction

# Share the rerun logger so consumer action logs land with other queue jobs.
log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.rerun")

_ERROR_REPLIES: dict[str, str] = {
    "fix": (
        "Grug could not apply the suggestions. Nothing was committed. "
        "Comment `/grug fix` again. So speaks Grug."
    ),
    "autofix": (
        "Grug could not finish the agent pass. Check for an existing stacked pull request "
        "before retrying `/grug autofix`. So speaks Grug."
    ),
    "docstrings": (
        "Grug could not generate docstrings. Nothing was committed. "
        "Comment `/grug docstrings` again. So speaks Grug."
    ),
    "tests": (
        "Grug could not generate unit tests. Nothing was committed. "
        "Comment `/grug tests` again. So speaks Grug."
    ),
}

_DONE_STATUSES = frozenset({"dispatched", "no_op"})


def _post_error_reply(
    install_id: int, owner: str, repo_name: str, pr_number: int, verb: str,
) -> None:
    """Post the standard failure reply on the PR (best-effort, never raises)."""
    body = _ERROR_REPLIES[verb]
    url = (
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo_name, safe='')}"
        f"/issues/{pr_number}/comments"
    )
    try:
        with_install_token_retry(
            install_id, lambda t: _gh_post(t, url, {"body": body}),
        )
    except (httpx.HTTPError, RuntimeError) as exc:
        log.warning(
            "action_error_reply_failed",
            extra={
                "verb": verb,
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "kind": type(exc).__name__,
            },
        )


def _execute_action(
    verb: str, *, install_id: int, owner: str, repo_name: str, pr_number: int,
    head_sha: str, token_fn, comment_id: int,
) -> dict[str, Any]:
    """Dispatch one mutating action to its underlying implementation."""
    if verb == "fix":
        import autofix  # noqa: PLC0415 - lazy import keeps consumer cold-start lean

        return autofix.run_fix(
            install_id=install_id, owner=owner, repo=repo_name,
            pr_number=pr_number, head_sha=head_sha, token_fn=token_fn,
        )
    if verb == "autofix":
        from agent_autofix import run_agent_autofix

        return run_agent_autofix(
            install_id=install_id, owner=owner, repo=repo_name,
            pr_number=pr_number, head_sha=head_sha, token_fn=token_fn,
            comment_id=comment_id,
        )
    if verb == "docstrings":
        import docstring_action  # noqa: PLC0415 - lazy import keeps consumer cold-start lean

        return docstring_action.run_docstrings(
            install_id=install_id, owner=owner, repo=repo_name,
            pr_number=pr_number, head_sha=head_sha, token_fn=token_fn,
        )
    import test_action  # noqa: PLC0415 - lazy import keeps consumer cold-start lean

    return test_action.run_tests(
        install_id=install_id, owner=owner, repo=repo_name,
        pr_number=pr_number, head_sha=head_sha, token_fn=token_fn,
    )


def run_action(
    job: dict[str, Any], *, verb: str, install_id: int, repo_full: str,
    pr_number: int, head_sha: str,
) -> str:
    """Execute one mutating slash command in the consumer.

    Always returns a terminal status string without raising so SQS does not
    redrive a partially committed mutation.
    """
    owner, _, repo_name = repo_full.partition("/")
    if verb not in _ERROR_REPLIES:
        log.warning(
            "action_job_unknown_verb",
            extra={"verb": verb, "repo": repo_full, "pr": pr_number},
        )
        _settle_command_reaction(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            done=False,
        )
        return "skipped_action_verb"

    def token_fn(fn):
        return with_install_token_retry(install_id, fn)

    try:
        result = _execute_action(
            verb, install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha, token_fn=token_fn,
            comment_id=int(job.get("comment_id") or 0),
        )
    except Exception as exc:  # noqa: BLE001 - terminal failure; do not redrive a potentially committed mutation
        log.error(
            "action_job_failed",
            extra={
                "verb": verb,
                "repo": repo_full,
                "pr": pr_number,
                "kind": type(exc).__name__,
            },
            exc_info=True,
        )
        _post_error_reply(install_id, owner, repo_name, pr_number, verb)
        _settle_command_reaction(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            done=False,
        )
        return f"{verb}_failed"

    status = str(result.get("status", "dispatched")) if isinstance(result, dict) else "dispatched"
    done = status in _DONE_STATUSES
    _settle_command_reaction(
        job, install_id=install_id, owner=owner, repo_name=repo_name,
        done=done,
    )
    log.info(
        "action_job_done",
        extra={
            "verb": verb,
            "repo": repo_full,
            "pr": pr_number,
            "status": status,
        },
    )
    return status


def run_action_job(job: dict[str, Any]) -> str:
    """Run one decoded `action` job from the rerun queue."""
    return run_action(
        job,
        verb=str(job.get("verb", "")),
        install_id=int(job["install_id"]),
        repo_full=str(job["repo"]),
        pr_number=int(job["pr_number"]),
        head_sha=str(job.get("head_sha", "")),
    )
