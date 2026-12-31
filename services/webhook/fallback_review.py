# WEBHOOK-ONLY (NOT mirrored): only the consumer runs Elder.
"""Review one fallback job inside the consumer (#2260).

On the SQS lane an outside connector runs the model and answers over a second
queue. A job that is a Postgres row has no connector: the consumer claims it,
asks the owned model through the in-cluster gateway (ADR-0009), and heals the
errored verdict itself.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from adapters.install_store import get_check_verdict
from adapters.pg_fallback_job_store import ClaimedJob
from cave_fallback import PAYLOAD_VERSION, publish_fallback_review, unpack_diff
from llm_client import PrContext, _review_deadline, review_diff
from review_evidence import ElderEvidence

log = logging.getLogger("grug.webhook.fallback_review")

# One attempt's budget for the model, inside the consumer's shutdown drain.
REVIEW_BUDGET_S = 600.0


class FallbackReviewFailed(RuntimeError):
    """The owned model gave no usable review: the job is due again later."""


def _still_unreviewed(install_id: int, head_sha: str) -> bool:
    """Whether what queued this job still stands: every model failed, and
    nothing was found.

    The stored `verdict` word cannot say so. It is "errored" for every
    degraded review, a partial one with a blocking finding included, and a
    check that needs no model can find something while all models fail. An
    advisory answer must replace neither, nor any red check: a repo that
    blocks on Elder stays blocked while no model answers (ADR-0023). No
    stored verdict means nothing to replace."""
    stored = get_check_verdict(install_id, head_sha, "elder")
    return stored is None or (
        stored.get("degraded_reason") == "all_failed"
        and stored["findings_count"] == 0
        and stored["conclusion"] == "neutral"
    )


def review_fallback_job(job: ClaimedJob) -> dict[str, Any]:
    """Review the job's diff, publish the answer, and return the row's result.

    Raises when there is no usable answer or it could not be published, so the
    worker gives the job back. When the row could not be finished after the
    publish, the next run finds the healed verdict and stops there. A verdict
    that lands in the seconds between the second look and the publish is the
    one gap left."""
    payload = job.payload
    if payload.get("payload_version") != PAYLOAD_VERSION:
        raise ValueError(f"unknown fallback payload version: {payload.get('payload_version')!r}")
    install_id = int(payload["install_id"])
    repo, pr_number = str(payload["repo"]), int(payload["pr_number"])
    head_sha = str(payload["head_sha"])
    if not _still_unreviewed(install_id, head_sha):
        return _skipped(repo, pr_number)

    # The context names no visibility on purpose: review_diff then stays on
    # self-hosted models, and this lane never spends on a cloud one.
    context: PrContext = {
        "installation_id": install_id, "repo": repo,
        "pr_number": pr_number, "head_sha": head_sha,
    }
    evidence = ElderEvidence(
        hunks=tuple(unpack_diff(payload["diff_ref"])), pr_context=context,
    )
    with _review_deadline(time.monotonic() + REVIEW_BUDGET_S):
        response = review_diff(evidence, install_id)
    # An empty answer that carries an error was cut short or is not trusted.
    # It must never read as a clean review.
    if response.kind != "reviewed" or (response.error and not response.findings):
        raise FallbackReviewFailed(f"{response.kind}: {response.error}"[:500])
    result: dict[str, Any] = {
        "model": response.model_name,
        "partial": response.error,
        "findings": [
            {
                "path": f.path, "line": f.line, "rule": f.rule,
                "severity": f.severity, "message": f.message,
            }
            for f in response.findings
        ],
    }
    # Asked again: the model may have taken minutes.
    if not _still_unreviewed(install_id, head_sha):
        return _skipped(repo, pr_number)
    publish_fallback_review(
        install_id=install_id, repo=repo, pr_number=pr_number,
        head_sha=head_sha, result=result,
    )
    return result


def _skipped(repo: str, pr_number: int) -> dict[str, Any]:
    log.info("elder_fallback_pg_already_reviewed", extra={"repo": repo, "pr": pr_number})
    return {"skipped": "already_reviewed"}
