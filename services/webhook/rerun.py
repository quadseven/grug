# WEBHOOK-ONLY (NOT mirrored): the SQS consumer for operator-triggered re-runs
# (#305, ADR-0004). The api service ENQUEUES (services/api/rerun.py); only the
# webhook image carries the persona-dispatch + GitHub-App machinery, so the
# consumer lives here - same split as the cave fallback (cave_fallback.py).
"""Re-run consumer (#305, ADR-0004) - grug's backfill for a dropped/`errored`
review.

`consumer.py` long-polls `grug-rerun-jobs.fifo` and routes each batch here. For each job the
consumer fetches the PR's **current** head + diff and re-runs the named persona
via the unchanged `dispatch_code_review`, which posts the check-run and upserts
the `CheckVerdictRecord` - healing the `errored` row in place if the head is
unchanged, appending a fresh row if the PR moved on.

Failure semantics differ from the cave result handler ON PURPOSE: a transient
infra failure (GitHub 5xx, fetch error) **raises** so the consumer retries via
the visibility timeout and, after `maxReceiveCount`, lands in the DLQ - the
operator-visible "this re-run is stuck" signal. Durable quiet-window reviews
also redrive partial/model/publish failures; explicit operator reruns preserve
the historical published-neutral completion behavior.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import boto3
import github_rest
import httpx
from adapters import pg_learn_shadow_store
from adapters.install_store import (
    get_repo_config,
    is_elder_paused,
    is_install_allowlisted,
    review_claim_remaining_seconds,
)  # type: ignore
from github_app_auth import (
    get_app_id,
    is_github_permission_denied,
    primary_rate_limit_reset_epoch,
    with_install_token_retry,
)
from github_budget import count_review_calls
from review_timing import ABANDONED_CHECK_TITLE, ELDER_STUCK_MINUTES, UNFINISHED_CHECK_TITLES
from observability import emit_count
from github_checks_client import (
    CheckRunResult,
    list_check_runs_for_ref,
    patch_check_run,
    post_check_run,
)
from personas import board_client
from personas.code_reviewer.dispatch import (
    RETRIED_DEGRADATIONS,
    SUPERSEDED_BY_LATER_RUN,
    _REVIEW_PERSONA_TAG,
    already_reviewed_before_enqueue as _dispatch_already_reviewed,
    dispatch_code_review,
)
from github_reviews_client import list_reviews
from bot_identity import is_own_check_run
from personas.code_reviewer.thread_resolver import is_grug
from personas.review_publish import PARTIAL_COVERAGE
from personas.code_reviewer.degraded_gate import (
    DEEP_TIMEOUT_MARKER, RERUN_SCHEDULED_MARKER,
    alert_operator_could_not_review,
    could_not_review_sentence,
    could_not_review_title,
    degraded_conclusion,
    degraded_lead_line,
    gate_sentence,
    lead_with_degraded_line,
)
from personas.code_reviewer.elder_review import (
    ReviewClaimLease,
    Transition,
    _MAX_ELDER_SETTLE_SECONDS,
    check_review_job_cancelled,
    decide_redrive,
    review_job_cancellation,
    review_snapshot_id,
    review_snapshot_id_from_pr,
    start_staleness_watch,
    stop_staleness_watch,
)
from personas.code_reviewer.markings import review_run_started
from personas.code_reviewer.engine_private import engine_private_labels, pull_request_is_private
from personas.guard.dispatch import dispatch_guard_review
from personas.smasher.dispatch import dispatch_smasher_review
from personas.walkthrough.dispatch import dispatch_walkthrough_review
from personas.tribe import CHECK_ELDER, acceptable_check_names
from rerun_personas import (
    CODE_REVIEWER as _CODE_REVIEWER,
    GUARD as _GUARD,
    RERUNNABLE as _RERUNNABLE,
    SMASHER as _SMASHER,
    TELLER as _TELLER,
)
from review_lifecycle import (
    ClaimState,
    Decision,
    NextStep,
    PrSnapshot,
    ReviewResult,
    decide as decide_review,
    pass_signals,
    rerun_pending,
)
from rerun_queue import (
    KIND_ACTION,
    KIND_ASK,
    KIND_LEARN,
    KIND_REVIEW,
    ElderRetryScheduled,
    InvalidJob,
    JobNotDue,
    QueueJob,
    ReviewClaimBusy,
    decode_job,
    encode_action,
    encode_ask,
    encode_learn,
    encode_rerun,
    encode_review,
)

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.rerun")

_GH_API = "https://api.github.com"
_FETCH_TIMEOUT = 15.0

_sqs = boto3.client("sqs")
# Queue URL injected by Pulumi (same env the consumer reads). Unset in
# local/dev/tests -> enqueue raises, surfaced as best-effort by the caller.
_RERUN_QUEUE_URL = os.getenv("GRUG_RERUN_QUEUE_URL", "")
_LEARN_SHADOW_SLOTS = threading.BoundedSemaphore(1)
# The review job's decisions (redrive, fail open, hold pending, the skip
# reason sets and the delivery bound) live in `review_lifecycle` (#1592).


def _now() -> float:
    """Wall clock, as a seam tests can pin."""
    return time.time()


def _write_learn_shadow(
    dedup_key: str,
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    comment_id: int,
    defer_count: int,
    is_requeue: bool,
) -> None:
    """Write an enabled, payload-free observation away from the webhook path."""
    try:
        decision = pg_learn_shadow_store.record_learn(
            dedup_key=dedup_key,
            install_id=install_id,
            repo=repo,
            pr_number=pr_number,
        )
    except Exception:  # noqa: BLE001 - observation must never affect the live send
        log.exception(
            "learn_pg_shadow_store_failed",
            extra={
                "install_id": install_id,
                "repo": repo,
                "pr": pr_number,
                "comment_id": comment_id,
                "defer_count": defer_count,
                "requeue": is_requeue,
                "kind": KIND_LEARN,
            },
        )
        return
    log.info(
        "learn_pg_shadow_result",
        extra={
            "repo": repo,
            "pr": pr_number,
            "comment_id": comment_id,
            "kind": KIND_LEARN,
            "decision": decision.decision,
            "live_dedup_window_seconds": pg_learn_shadow_store.LIVE_DEDUP_SECONDS,
            "shadow_age_seconds": decision.age_seconds,
            "live_window_expired": decision.live_window_expired,
            "defer_count": defer_count,
            "requeue": is_requeue,
            "stage": "requeue" if is_requeue else "deferral" if defer_count else "first",
        },
    )


def _launch_learn_shadow(
    dedup_key: str, *, install_id: int, repo: str, pr_number: int, comment_id: int,
    defer_count: int, is_requeue: bool,
) -> bool:
    """Start a bounded daemon observation; never wait for Postgres in a webhook."""
    if not _LEARN_SHADOW_SLOTS.acquire(blocking=False):
        log.warning("learn_pg_shadow_dropped", extra={"repo": repo, "kind": KIND_LEARN})
        return False

    def run() -> None:
        try:
            _write_learn_shadow(
                dedup_key,
                install_id=install_id,
                repo=repo,
                pr_number=pr_number,
                comment_id=comment_id,
                defer_count=defer_count,
                is_requeue=is_requeue,
            )
        finally:
            _LEARN_SHADOW_SLOTS.release()

    try:
        threading.Thread(target=run, name="learn-pg-shadow", daemon=True).start()
    except RuntimeError:
        _LEARN_SHADOW_SLOTS.release()
        log.exception("learn_pg_shadow_thread_start_failed", extra={"repo": repo})
        return False
    return True


# Lease, heartbeat, staleness-watch cadence and redrive-cap constants live in
# `personas.code_reviewer.elder_review`, the one home for the Elder lifecycle.
_ELDER_CHECK_NAME = CHECK_ELDER
_ELDER_CHECK_NAMES = frozenset(acceptable_check_names(CHECK_ELDER))


def enqueue_rerun(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    persona: str,
    not_before: float = 0.0,
    requeue_of: str = "",
    dedup_key: str = "",
    comment_id: int = 0,
    queued_at: float = 0.0,
    hold_started_at: float = 0.0,
    requested_head_sha: str = "",
    forced: bool = False,
) -> None:
    """Send a `RerunJob` to `grug-rerun-jobs` (the webhook-side producer used by
    Elder self-recovery, #418). Same job shape + FIFO dedup as the api producer:
    content-dedup on `(install, repo, pr, persona)` over the 5-min window, so a
    self-recover enqueue that races an operator re-run (or a second drop) for the
    same PR collapses to one job. `head_sha` is NOT in the key - a re-run always
    targets the PR's CURRENT head. Raises `RuntimeError` when the queue isn't
    configured (the caller treats enqueue as best-effort).

    `not_before` (grug#1270) keeps a command that the installation's exhausted
    hourly GitHub budget refused: the job carries the epoch second the budget
    resets at, and the consumer holds it until then instead of running it into
    the same wall. A deferred job gets its OWN dedup id - the plain
    `(install, repo, pr, persona)` id is still inside SQS's 5-minute dedup
    window when the deferral is sent, and a collapsed send would lose the
    command (the same trap the learn lane already handles).

    `dedup_key` (grug#1405) gives a job that must run even right after
    another re-run of the same PR its own dedup id: `/grug accept-removal`
    records state the earlier job never read, so collapsing into it would
    leave the check stale.

    `comment_id` (grug#1430) marks a COMMAND job: one a `/grug` comment
    asked for. It gets its own dedup id per comment, so a second command is
    never collapsed into the first by SQS, and it carries `queued_at` (when
    the command was queued; stamped now when not given) so the consumer can
    hold it behind a review in flight and coalesce it with a run that
    already served it. `hold_started_at` is when the consumer first held it,
    which bounds the hold.

    `forced` (#2268) marks a `/grug review`: Elder reviews the whole PR
    diff, on an unchanged approved head too."""
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    encoded = encode_rerun(
        install_id=install_id,
        repo=repo,
        pr_number=pr_number,
        persona=persona,
        not_before=not_before,
        requeue_of=requeue_of,
        dedup_key=dedup_key,
        comment_id=comment_id,
        queued_at=float(queued_at or _now()) if comment_id else 0.0,
        hold_started_at=hold_started_at,
        requested_head_sha=requested_head_sha,
        forced=forced,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())
    log.info(
        "rerun_enqueued",
        extra={
            "install_id": install_id, "repo": repo, "pr": pr_number,
            "persona": persona, "not_before": int(not_before),
            "comment_id": int(comment_id), "forced": forced,
        },
    )



def _elder_check_already_terminal_or_pending(
    *,
    install_id: int,
    owner: str,
    repo_name: str,
    head_sha: str,
) -> str | None:
    """Return a skip reason if re-posting in_progress would reopen a settled
    or already-pending Elder check on this head.

    FIFO SQS can accept a send while suppressing delivery for 5 minutes
    (same MessageDeduplicationId). Re-posting in_progress on that path can
    reopen a completed required check with no worker guaranteed to finish
    it. Listing the latest check-run for this name+head is the ground truth.
    """
    def _do(token: str) -> str | None:
        # List without check_name so legacy titles (Grug - Code Review /
        # em-dash variants) still count as Elder during the nomenclature
        # cutover; filter client-side with _ELDER_CHECK_NAMES.
        #
        # `list_check_runs_for_ref` walks the pages (filter=latest: one run
        # per name) and is the SAME listing the `grug:reviewing` label's
        # lifecycle reads, so the label and this guard can never disagree
        # about what is running on a head.
        runs = list_check_runs_for_ref(token, owner, repo_name, head_sha)
        for run in runs:
            if not is_own_check_run(run):
                continue
            if str(run.get("name") or "") not in _ELDER_CHECK_NAMES:
                continue
            status = str(run.get("status") or "")
            conclusion = str(run.get("conclusion") or "")
            if status in {"queued", "in_progress"}:
                return f"already_{status}"
            if status == "completed":
                # A FAIL-OPEN completion (grug-cr-open external_id) must not
                # suppress a fresh review's pending state: this enqueue IS
                # the worker that will re-complete the check, and leaving the
                # neutral standing keeps the merge button green with a real
                # review in flight (e.g. right after a freshness brownout).
                external = str(run.get("external_id") or "")
                if external.startswith("grug-cr-open:"):
                    return None
                # Any REAL completed conclusion is terminal (including
                # action_required / stale). Creating a NEW in_progress run
                # would reopen the required check with no worker guaranteed.
                return f"already_completed_{conclusion or 'unknown'}"
        return None

    try:
        return with_install_token_retry(install_id, _do)
    except Exception as error:  # noqa: BLE001 - visibility path; prefer post over silent skip on list failure
        log.warning(
            "elder_in_progress_check_list_failed",
            extra={
                "install_id": install_id,
                "repo": f"{owner}/{repo_name}",
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
            },
        )
        return None



def _complete_elder_check_open(
    *,
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    title: str,
    summary: str,
    conclusion: str = "neutral",
) -> bool:
    """Post a TERMINAL Elder check so required-status never sticks in_progress.

    Infra failure / GH brownout / superseded head must complete the required
    check with an honest title, never leave "in_progress" forever. A
    superseded head completes `neutral` (it is not the head that merges);
    a degraded exit on the current head passes `degraded_conclusion(...)`,
    which is `failure` when the repo's Elder is blocking (grug#1212,
    ADR-0023) and `neutral` in WARN mode. Never raises. Returns False
    only on a transient post failure (the completion did NOT land, so the
    check may still be stuck); callers on a current-head exit should redrive
    in that case rather than silently finishing the job."""
    if not (owner and repo_name and head_sha):
        # Nothing addressable to complete; retrying cannot help.
        return True
    check = CheckRunResult(
        name=_ELDER_CHECK_NAME,
        head_sha=head_sha,
        status="completed",
        conclusion=conclusion,  # type: ignore[arg-type]
        title=title,
        summary=summary,
    )
    try:
        with_install_token_retry(
            install_id,
            lambda token: post_check_run(
                token,
                owner,
                repo_name,
                check,
                external_id=(
                    f"grug-cr-open:{owner}/{repo_name}"
                    f"#{pr_number}:{head_sha}"
                ),
            ),
        )
        log.info(
            "elder_check_fail_open_completed",
            extra={
                "install_id": install_id,
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "conclusion": conclusion,
                "title": title[:80],
            },
        )
        return True
    except Exception as error:  # noqa: BLE001 - visibility path
        log.warning(
            "elder_check_fail_open_failed",
            extra={
                "install_id": install_id,
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
            },
        )
        return False


_REVIEW_TIMEOUT_REASON = "review_timeout"


def _timeout_close_target(job: QueueJob) -> tuple[str, str, str] | None:
    """(owner, repo_name, head_sha) for a well-formed review job, else None."""
    if not isinstance(job, QueueJob):
        return None
    if (
        isinstance(job.install_id, bool)
        or not isinstance(job.install_id, int)
        or job.install_id <= 0
        or not isinstance(job.repo, str)
        or not isinstance(job.pr_number, int)
        or isinstance(job.pr_number, bool)
        or job.pr_number <= 0
        or not isinstance(job.payload, dict)
    ):
        return None
    head_sha = job.payload.get("requested_head_sha")
    if not isinstance(head_sha, str) or not head_sha:
        return None
    owner, separator, repo_name = job.repo.partition("/")
    if not owner or not separator or not repo_name or "/" in repo_name:
        return None
    return owner, repo_name, head_sha


# Serialize competing local deliveries without retaining a key per revision.
# Separate consumers converge on the same check id even after a lost response.
_close_locks = tuple(threading.Lock() for _ in range(64))


def _settle_pending(
    install_id: int, owner: str, repo_name: str, pr_number: int, head_sha: str,
    verdict: Callable[[str], CheckRunResult],
) -> None:
    key = f"{owner}/{repo_name}#{pr_number}:{head_sha}"

    def close(token: str) -> None:
        for run in list_check_runs_for_ref(token, owner, repo_name, head_sha):
            if (
                run.get("head_sha") == head_sha
                and run.get("external_id") in {f"grug-cr-pending:{key}", f"grug-cr:{key}"}
                and run.get("name") in _ELDER_CHECK_NAMES
                and run.get("status") == "in_progress"
                and not run.get("conclusion")
                and is_grug((run.get("app") or {}).get("slug"))
                and type(run.get("id")) is int and run["id"] > 0
            ):
                patch_check_run(token, owner, repo_name, run["id"], verdict(run["name"]))

    with _close_locks[hash(key) % len(_close_locks)]:
        with_install_token_retry(install_id, close)


def _close_superseded(
    install_id: int, owner: str, repo_name: str, pr_number: int, head_sha: str,
) -> None:
    _settle_pending(
        install_id, owner, repo_name, pr_number, head_sha,
        lambda name: CheckRunResult(
            name=name, head_sha=head_sha, status="completed",
            conclusion="neutral", title="Elder superseded - new head",
            summary="A newer revision superseded this check. No approval was issued.",
        ),
    )


def close_timed_out_elder_check(job: QueueJob) -> None:
    """Close this job's pending check without replacing a completed verdict."""
    target = _timeout_close_target(job)
    if target is None:
        return
    owner, repo_name, head_sha = target

    def timeout(name: str) -> CheckRunResult:
        return CheckRunResult(
            name=name, head_sha=head_sha, status="completed",
            conclusion=degraded_conclusion(
                elder_blocking_for(job.install_id, owner, repo_name, job.pr_number),
            ),
            title="Elder review timed out",
            summary=lead_with_degraded_line(
                "The review worker exceeded its deadline and is restarting.",
                _REVIEW_TIMEOUT_REASON,
            ),
        )

    try:
        _settle_pending(job.install_id, owner, repo_name, job.pr_number, head_sha, timeout)
    except Exception as error:  # noqa: BLE001 - the watchdog must still return the job
        log.warning(
            "elder_review_timeout_publish_failed",
            extra={
                "repo": job.repo,
                "pr": job.pr_number,
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
                "error": str(error),
            },
            exc_info=True,
        )


def _parse_github_time(value: Any) -> float | None:
    """Epoch seconds for a GitHub ISO-8601 timestamp, or None if unusable."""
    text = str(value or "")
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _concluded_elder_checks(
    runs: list[dict[str, Any]], *, owner: str, repo_name: str,
    pr_number: int, head_sha: str, since: float,
) -> list[dict[str, Any]]:
    """The checks Elder's own review publication opened on `head_sha` (the
    `grug-cr:` external id dispatch stamps, on a run the Grug App itself
    created) that are completed, at or after `since`. A fail-open close, the
    pending placeholder and another App's look-alike run are not among them."""
    review_external_id = f"grug-cr:{owner}/{repo_name}#{pr_number}:{head_sha}"
    found = []
    for run in runs:
        if str(run.get("name") or "") not in _ELDER_CHECK_NAMES:
            continue
        if str(run.get("status") or "") != "completed":
            continue
        if str(run.get("external_id") or "") != review_external_id:
            continue
        if not is_grug(str((run.get("app") or {}).get("slug") or "")):
            continue
        completed_at = _parse_github_time(run.get("completed_at"))
        if completed_at is None or completed_at < since:
            continue
        found.append(run)
    return found


def _is_unfinished_elder_check(run: dict[str, Any]) -> bool:
    """Whether a concluded Elder check says the change was not reviewed whole.

    A pending re-run check that the poller or a held command closed as lost
    keeps Elder's external id, so only its title tells it from a verdict. A
    partial review says so in its first line."""
    output = run.get("output") or {}
    return str(output.get("title") or "") in UNFINISHED_CHECK_TITLES or str(
        output.get("summary") or ""
    ).startswith(degraded_lead_line(PARTIAL_COVERAGE))


def _settled_elder_check(
    runs: list[dict[str, Any]], *, owner: str, repo_name: str,
    pr_number: int, head_sha: str, since: float,
) -> dict[str, Any] | None:
    """The Elder check that a review run concluded on `head_sha` at or after
    `since`, or None.

    A check that says the change was not reviewed whole is not a verdict. A
    degraded check whose reason the queue retries (every model call failed,
    unparseable output) is not one either: its job raised on purpose so the
    review runs again."""
    retried_leads = tuple(
        degraded_lead_line(reason)
        for reason in sorted(RETRIED_DEGRADATIONS | {_REVIEW_TIMEOUT_REASON})
    )
    for run in _concluded_elder_checks(
        runs, owner=owner, repo_name=repo_name, pr_number=pr_number,
        head_sha=head_sha, since=since,
    ):
        summary = str((run.get("output") or {}).get("summary") or "")
        if not summary.startswith(retried_leads) and not _is_unfinished_elder_check(run):
            return run
    return None


def _rerun_scheduled_elder_check(
    runs: list[dict[str, Any]], *, owner: str, repo_name: str,
    pr_number: int, head_sha: str, since: float,
) -> str | None:
    """#2120: Return this job's pending re-run summary, if any.

    Only Elder's own marked `grug-cr:` run counts, so another app or an
    ordinary pending placeholder cannot make a replay review twice."""
    review_external_id = f"grug-cr:{owner}/{repo_name}#{pr_number}:{head_sha}"
    for run in runs:
        if str(run.get("name") or "") not in _ELDER_CHECK_NAMES:
            continue
        if str(run.get("status") or "") != "in_progress":
            continue
        if str(run.get("external_id") or "") != review_external_id:
            continue
        if not is_grug(str((run.get("app") or {}).get("slug") or "")):
            continue
        summary = str((run.get("output") or {}).get("summary") or "")
        started_at = _parse_github_time(run.get("started_at"))
        if RERUN_SCHEDULED_MARKER in summary and started_at is not None \
                and started_at >= since:
            return summary
    return None


def _posted_elder_review(
    reviews: list[dict[str, Any]], *, head_sha: str, since: float,
) -> dict[str, Any] | None:
    """Elder's review body on `head_sha`, submitted at or after `since`.

    Only a review the Grug App wrote counts: the persona tag is plain text
    that any reviewer can paste, and a pasted tag must never stand in for
    the review it imitates."""
    tag = _REVIEW_PERSONA_TAG.format("elder")
    for review in reversed(reviews):
        if not isinstance(review, dict):
            continue
        if not is_grug(str((review.get("user") or {}).get("login") or "")):
            continue
        if str(review.get("commit_id") or "") != head_sha:
            continue
        if tag not in str(review.get("body") or ""):
            continue
        submitted_at = _parse_github_time(review.get("submitted_at"))
        if submitted_at is not None and submitted_at >= since:
            return review
    return None


def _replay_conclusion(state: str) -> tuple[str, str, str]:
    """The check `(conclusion, title, summary sentence)` a replay concludes
    from the review state Elder already posted on the head (grug#2017).

    Under ADR-0028 Elder posts `APPROVED` only from a read-and-clean run
    that was not degraded, on the current head, so an approval concludes
    `success`, as a live run on that head would. `CHANGES_REQUESTED` is a
    blocking finding and concludes `failure`. Anything else (`COMMENTED`
    for a degraded, superseded or empty run, or a `DISMISSED` review) is
    not a verdict and stays `neutral`."""
    if state == "APPROVED":
        return (
            "success", "Elder clear - review posted before restart",
            "It approved this commit.",
        )
    if state == "CHANGES_REQUESTED":
        return "failure", "Elder requested changes", "It requested changes."
    return "neutral", "Elder review posted", "It requested no changes."


def _run_started_since(text: str, since: float) -> bool:
    """Whether the run marker in `text` (#1764) names a start at or after
    `since`; False without a marker."""
    started = review_run_started(text)
    return started is not None and started.timestamp() >= since


def _elder_run_posted_since(
    reviews: list[dict[str, Any]], *, head_sha: str, since: float,
) -> bool:
    """True when an Elder run that started at or after `since` posted a
    review on `head_sha`. The start comes from the review's run marker
    (#1764), never its post time."""
    tag = _REVIEW_PERSONA_TAG.format("elder")
    for review in reviews or ():
        if (
            not isinstance(review, dict)
            or str(review.get("commit_id") or "") != head_sha
            or not is_grug(str((review.get("user") or {}).get("login") or ""))
            or tag not in str(review.get("body") or "")
        ):
            continue
        if _run_started_since(str(review.get("body") or ""), since):
            return True
    return False


def _replayed_review_status(
    *,
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    receive_count: int,
    first_received_at: float,
    retry_context: dict[str, bool] | None = None,
    forced_due_at: float | None = None,
) -> str | None:
    """grug#1275: make replaying an interrupted Elder review idempotent.

    A consumer killed after Elder published (a rollout's SIGTERM, a lost
    lease, a crash before the claim settled or the message was deleted)
    hands the same message back to the queue, and running it again would
    post a second review body and a second check conclusion on the head.
    GitHub is the ground truth for what the earlier delivery of THIS
    message already did: anything Elder published on this head since the
    message was first received came from it (the FIFO group runs one job
    per PR at a time).

    Returns None when the review must run: a first delivery (no extra
    GitHub reads), an unknown first-receive time, nothing published yet, or
    only a check that says the change was not reviewed whole.
    Returns `replay_already_reviewed` when the check is concluded; the
    caller settles without dispatching. Returns `replay_review_posted` when
    the review body landed but its check did not: the check is concluded
    from that review, never by posting a second one. Raises if that
    conclusion cannot be written, so the redelivery tries again rather than
    leave the check `in_progress`. A failed read raises too: guessing
    "nothing posted" is exactly how the duplicate happened.

    `forced_due_at` is set for a forced job (#2268) and is the time it was
    held until (0 when it was not held). A held job is received once before
    it is due, so the review it waited for also ended after the first
    receive. That review is not the forced one: only a check or a review
    whose run marker says it started once the job was due counts as what
    this message did. A check's end alone does not tell: the review waited
    for may end between the due time and the next receive."""
    if receive_count < 2 or first_received_at <= 0 or not head_sha:
        return None
    since = first_received_at
    runs = with_install_token_retry(
        install_id,
        lambda token: list_check_runs_for_ref(token, owner, repo_name, head_sha),
    )
    pending = _rerun_scheduled_elder_check(
        runs, owner=owner, repo_name=repo_name, pr_number=pr_number,
        head_sha=head_sha, since=first_received_at,
    )
    if pending:
        # A delivery count alone cannot distinguish a slow reasoner from a
        # deferred job or a Tier-1 failure. Reuse the authenticated check.
        if retry_context is not None and DEEP_TIMEOUT_MARKER in pending:
            retry_context["prior_deep_timeout"] = True
        return None
    if forced_due_at is not None:
        since = max(first_received_at, forced_due_at)
        check = _settled_elder_check(
            runs, owner=owner, repo_name=repo_name, pr_number=pr_number,
            head_sha=head_sha, since=since,
        )
        summary = str(((check or {}).get("output") or {}).get("summary") or "")
        if not _run_started_since(summary, since) and not _elder_run_posted_since(
            with_install_token_retry(
                install_id,
                lambda token: list_reviews(token, owner, repo_name, pull_number=pr_number),
            ),
            head_sha=head_sha, since=since,
        ):
            return None
    settled = _settled_elder_check(
        runs, owner=owner, repo_name=repo_name, pr_number=pr_number,
        head_sha=head_sha, since=since,
    )
    if settled is not None:
        log.info(
            "elder_review_replay_already_reviewed",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "check_run_id": settled.get("id"),
                "receive_count": receive_count,
            },
        )
        return "replay_already_reviewed"
    if any(_is_unfinished_elder_check(run) for run in _concluded_elder_checks(
        runs, owner=owner, repo_name=repo_name, pr_number=pr_number,
        head_sha=head_sha, since=first_received_at,
    )):
        # The review body such a pass posted is not a review of the whole
        # change, so nothing is concluded from it: this delivery is the
        # re-run that check still owes.
        log.info(
            "elder_review_replay_unfinished",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "receive_count": receive_count,
            },
        )
        return None
    reviews = with_install_token_retry(
        install_id,
        lambda token: list_reviews(token, owner, repo_name, pull_number=pr_number),
    )
    review = _posted_elder_review(
        reviews, head_sha=head_sha, since=since,
    )
    if review is None:
        return None
    conclusion, title, outcome = _replay_conclusion(str(review.get("state") or ""))
    review_url = str(review.get("html_url") or "")
    posted = _complete_elder_check_open(
        install_id=install_id,
        owner=owner,
        repo_name=repo_name,
        pr_number=pr_number,
        head_sha=head_sha,
        title=title,
        summary=(
            "Elder's review of this commit was posted before its consumer "
            "restarted, so this check is concluded from that review instead "
            "of posting a second one"
            + (f": {review_url}" if review_url else ".")
            + f" {outcome}"
        ),
        conclusion=conclusion,
    )
    if not posted:
        raise RuntimeError("Elder replay check completion did not land")
    log.info(
        "elder_review_replay_concluded_from_review",
        extra={
            "repo": f"{owner}/{repo_name}",
            "pr": pr_number,
            "head_sha": head_sha[:8],
            "review_id": review.get("id"),
            "receive_count": receive_count,
        },
    )
    return "replay_review_posted"


def _post_elder_in_progress_check(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    head_sha: str,
    settle_seconds: int,
) -> None:
    """Best-effort: mark `Grug - Code Review` in_progress for this head.

    Elder is durable + settle-windowed; a deep review routinely takes minutes
    and can be mid-flight-cancelled/re-enqueued when base/title/body moves.
    Without an in_progress check, GitHub required-status rulesets treat the
    PR as BLOCKED ("check missing") for the entire queue+LLM window - the
    failure mode agents keep reading as "Grug Code Review never ran".

    Failures here MUST NOT fail the enqueue: the durable SQS job is the
    correctness path; the pending check is a visibility/UX gate only.
    """
    if "/" not in repo:
        log.warning(
            "elder_in_progress_check_bad_repo",
            extra={"install_id": install_id, "repo": repo, "pr": pr_number},
        )
        return
    owner, repo_name = repo.split("/", 1)
    if not (owner and repo_name and head_sha):
        log.warning(
            "elder_in_progress_check_missing_ids",
            extra={
                "install_id": install_id,
                "repo": repo,
                "pr": pr_number,
                "head_sha": head_sha[:8] if head_sha else "",
            },
        )
        return
    skip_reason = _elder_check_already_terminal_or_pending(
        install_id=install_id,
        owner=owner,
        repo_name=repo_name,
        head_sha=head_sha,
    )
    if skip_reason:
        log.info(
            "elder_in_progress_check_skipped",
            extra={
                "install_id": install_id,
                "repo": repo,
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "reason": skip_reason,
            },
        )
        return
    settle_line = (
        "Swift Hunt: no quiet wait - deep review starts now."
        if settle_seconds <= 0
        else (
            f"Quiet window {settle_seconds}s, then dual-arm deep review "
            "(coder + reasoner on the Cave)."
        )
    )
    check = CheckRunResult(
        name=_ELDER_CHECK_NAME,
        head_sha=head_sha,
        status="in_progress",
        conclusion=None,
        title="Elder is reading the markings",
        summary=(
            f"{settle_line}\n\n"
            "Grug posts this check as soon as the durable review is queued so "
            "required-status rulesets show **pending**, never 'missing'. "
            "Lore (prior findings), Omen (runtime signal), and cross-file "
            "context ride the same pass. Mid-flight cancels re-enqueue when "
            "base/head or real author intent change."
        ),
    )
    try:
        with_install_token_retry(
            install_id,
            lambda token: post_check_run(
                token,
                owner,
                repo_name,
                check,
                external_id=(
                    f"grug-cr-pending:{owner}/{repo_name}"
                    f"#{pr_number}:{head_sha}"
                ),
            ),
        )
    except Exception as error:  # noqa: BLE001 - visibility only; never fail enqueue
        log.warning(
            "elder_in_progress_check_failed",
            extra={
                "install_id": install_id,
                "repo": repo,
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
            },
        )
        return
    log.info(
        "elder_in_progress_check_posted",
        extra={
            "install_id": install_id,
            "repo": repo,
            "pr": pr_number,
            "head_sha": head_sha[:8],
            "settle_seconds": settle_seconds,
        },
    )


def enqueue_review(
    *,
    install_id: int,
    repo: str,
    pr_number: int,
    requested_base_sha: str,
    requested_head_sha: str,
    requested_title: str,
    requested_body: str,
    settle_seconds: int,
    redrive_count: int = 0,
) -> None:
    """Enqueue one normal Elder review on the durable consumer lane.

    This differs from an operator/self-recovery rerun: FIFO dedup covers the
    complete review input, not only the head. The consumer still fetches the
    current PR before and after settling, so queued title/body text is never
    trusted as the source of review evidence.

    After a successful SQS send, posts a best-effort in_progress
    `Grug - Code Review` check so required-status rulesets show pending
    rather than "check never ran" while the durable lane works.
    """
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    if not requested_head_sha:
        raise ValueError("requested_head_sha must be non-empty")
    requested_snapshot_id = review_snapshot_id(
        base_sha=requested_base_sha,
        head_sha=requested_head_sha,
        title=requested_title,
        body=requested_body,
    )
    settle = min(_MAX_ELDER_SETTLE_SECONDS, max(0, int(settle_seconds)))
    encoded = encode_review(
        install_id=install_id,
        repo=repo,
        pr_number=pr_number,
        requested_head_sha=requested_head_sha,
        requested_snapshot_id=requested_snapshot_id,
        settle_seconds=settle,
        redrive_count=redrive_count,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())
    log.info(
        "elder_review_enqueued",
        extra={
            "install_id": install_id,
            "repo": repo,
            "pr": pr_number,
            "head_sha": requested_head_sha[:8],
            "snapshot_id": requested_snapshot_id[:11],
            "settle_seconds": settle,
            "redrive_count": redrive_count,
        },
    )
    # After SQS only: a pre-send check would hang forever if enqueue failed.
    _post_elder_in_progress_check(
        install_id=install_id,
        repo=repo,
        pr_number=pr_number,
        head_sha=requested_head_sha,
        settle_seconds=settle,
    )

# Persona rerun sets + dispatch-routing groups come from the shared
# rerun_personas module (imported at the top) so the API request validator and
# this consumer cannot drift (#581): a rerunnable persona the request rejects
# would be a dead capability - exactly the Teller bug that motivated the split.
# The static TPM check is requestable but logged + skipped below (deliberate).


def enqueue_ask(*, install_id: int, repo: str, pr_number: int, comment_id: int, question: str, reply_to_comment_id: int = 0) -> None:
    """Enqueue a `/grug ask` job (#528) so the heavy LLM Q&A runs in the
    consumer, NOT inline in the webhook ACK path. Dedup keys on comment_id
    (each question is distinct - unlike a persona rerun), so a re-delivered
    comment collapses but two different questions do not.

    `reply_to_comment_id` (#822) is the review-thread root when the question
    was asked inside a review thread; the consumer then answers IN that
    thread with its hunk as context. 0 = a plain PR comment (top-level)."""
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    encoded = encode_ask(
        install_id=install_id, repo=repo, pr_number=pr_number,
        comment_id=comment_id, question=question,
        reply_to_comment_id=reply_to_comment_id,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())
    log.info("ask_enqueued", extra={"install_id": install_id, "repo": repo,
                                    "pr": pr_number, "comment_id": comment_id})


def enqueue_action(
    *,
    verb: str,
    install_id: int,
    repo: str,
    pr_number: int,
    comment_id: int,
    head_sha: str,
) -> None:
    """Enqueue a mutating slash command (`/grug fix`, `/grug docstrings`,
    `/grug tests`) so LLM generation and git commits run in the consumer,
    NOT inline in the webhook ACK path. Dedup keys on comment_id and
    serializes per PR in the dedicated `action-pr` FIFO group."""
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    encoded = encode_action(
        verb=verb,
        install_id=install_id,
        repo=repo,
        pr_number=pr_number,
        comment_id=comment_id,
        head_sha=head_sha,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())
    log.info(
        "action_enqueued",
        extra={
            "verb": verb,
            "install_id": install_id,
            "repo": repo,
            "pr": pr_number,
            "comment_id": comment_id,
        },
    )


def enqueue_learn(
    *, install_id: int, repo: str, pr_number: int, comment_id: int,
    parent_comment_id: int, reply_text: str, author: str = "",
    defer_count: int = 0, not_before: float = 0.0, first_deferred_at: float = 0.0,
    requeue_of: str = "",
) -> None:
    """Enqueue a learnings-classification job (#670, ADR-0020) so the LLM
    classifier runs in the consumer, NOT inline in the webhook ACK path.
    `comment_id` is the maintainer's REPLY (the dedup key - a re-delivered
    reply collapses); `parent_comment_id` is grug's finding it answers;
    `author` is the maintainer who taught it (the reply's sender). Runs in
    its OWN FIFO group so a slow classify never serializes with /grug ask.

    `defer_count`/`not_before`/`first_deferred_at` are set only when a job
    is re-enqueued because every classifier backend was rate limited or
    down; the consumer holds it until `not_before`. `requeue_of` is the SQS
    message id of a not-yet-due copy being replaced by a fresh one."""
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    encoded = encode_learn(
        install_id=install_id, repo=repo, pr_number=pr_number,
        comment_id=comment_id, parent_comment_id=parent_comment_id,
        reply_text=reply_text, author=author, defer_count=defer_count,
        not_before=not_before, first_deferred_at=first_deferred_at,
        requeue_of=requeue_of,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())
    if os.getenv("GRUG_RERUN_PG_SHADOW_KIND", "").strip() == "learn":
        _launch_learn_shadow(
            encoded.dedup_id,
            install_id=install_id,
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            defer_count=defer_count,
            is_requeue=bool(requeue_of),
        )
    log.info("learn_enqueued", extra={"install_id": install_id, "repo": repo,
                                      "pr": pr_number, "comment_id": comment_id})


def read_repo_private(install_id: int, repo_full: str) -> bool | None:
    """The repo's visibility from GitHub, for a job whose message carries only
    coordinates. None when it cannot be read, which counts as private."""
    owner, _, name = repo_full.partition("/")
    url = f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
    try:
        private = with_install_token_retry(
            install_id, lambda token: _gh_get(token, url),
        ).get("private")
    except Exception as e:  # noqa: BLE001 - unknown is the safe answer
        log.warning("repo_visibility_unreadable",
                    extra={"repo": repo_full, "kind": type(e).__name__})
        return None
    return private if isinstance(private, bool) else None


def read_code_privacy(install_id: int, repo_full: str, pr_number: int) -> dict[str, bool | None]:
    """What `private_code.private_or_unknown` asks about a pull request, for a
    job whose message carries only coordinates: the repo's visibility, and in
    a public repo the `engine:private` mark. A pull request that cannot be
    read counts as marked."""
    repo_private = read_repo_private(install_id, repo_full)
    if repo_private is not False:
        return {"repo_private": repo_private}
    owner, _, name = repo_full.partition("/")
    url = f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{pr_number}"
    try:
        marked = pull_request_is_private(
            with_install_token_retry(install_id, lambda token: _gh_get(token, url)),
            installation_id=install_id, owner=owner, repo=name,
        )
    except Exception as e:  # noqa: BLE001 - unknown is the safe answer
        log.warning("engine_private_unreadable",
                    extra={"repo": repo_full, "pr": pr_number, "kind": type(e).__name__})
        marked = True
    return {"repo_private": repo_private, "engine_private": marked}


def _gh_get(token: str, url: str) -> dict[str, Any]:
    resp = httpx.get(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=_FETCH_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _gh_post(token: str, url: str, json_body: dict[str, Any]) -> dict[str, Any]:
    """POST and return the created object (a comment or reaction carries
    the `id` a later PATCH or DELETE needs, #695). A body that is not a
    JSON object reads as {}: the write itself already succeeded."""
    resp = httpx.post(
        url, json=json_body,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=_FETCH_TIMEOUT,
    )
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _gh_delete(token: str, url: str) -> None:
    resp = httpx.delete(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=_FETCH_TIMEOUT,
    )
    resp.raise_for_status()


def _comment_react(
    install_id: int, base: str, comment_id: int, in_thread: bool, content: str,
) -> int:
    """React to a `/grug` comment; the reaction's id, 0 when not set.

    A top-level command is an issue comment and an in-thread ask (#822) is
    a review comment, so the reaction lives under issues/ or pulls/.
    GitHub answers a reaction that already exists with that same reaction,
    id included. Best-effort: the reaction is a signal, the command's work
    is the answer."""
    if not comment_id:
        return 0
    kind = "pulls" if in_thread else "issues"
    url = f"{base}/{kind}/comments/{comment_id}/reactions"
    try:
        made = with_install_token_retry(
            install_id, lambda t: _gh_post(t, url, {"content": content}),
        )
    except (httpx.HTTPError, RuntimeError) as e:
        log.warning("comment_reaction_failed", extra={
            "comment_id": comment_id, "content": content, "kind": type(e).__name__})
        return 0
    return int((made or {}).get("id") or 0)


def _comment_unreact(
    install_id: int, base: str, comment_id: int, in_thread: bool, reaction_id: int,
) -> None:
    """Take Grug's eyes off a `/grug` comment once the work is over."""
    if not (comment_id and reaction_id):
        return
    kind = "pulls" if in_thread else "issues"
    url = f"{base}/{kind}/comments/{comment_id}/reactions/{reaction_id}"
    try:
        with_install_token_retry(install_id, lambda t: _gh_delete(t, url))
    except (httpx.HTTPError, RuntimeError) as e:
        log.warning("comment_unreact_failed", extra={
            "comment_id": comment_id, "kind": type(e).__name__})


# grug#1620: the results that count as a finished `/grug improve` or
# `/grug test-gaps`. A verdict, passing or failing, is what the commenter
# asked for; `review_rejected` still concluded the check with one. A
# skipped, degraded, disabled or unpublished run is not a finished command.
_COMMAND_DONE_RESULTS = frozenset({"pass", "fail", "review_rejected"})


def _command_done(result: Any, *, forced: bool = False) -> bool:
    """True when a persona dispatch result is a finished command. A run that
    stood down for a later run's verdict on the head was answered by that
    verdict (#2160). A forced run (#2268) is finished by its own result
    only."""
    return isinstance(result, dict) and (
        str(result.get("result", "")) in _COMMAND_DONE_RESULTS
        or (not forced and result.get("degraded_reason") == SUPERSEDED_BY_LATER_RUN)
    )


def _settle_command_reaction(
    job: dict[str, Any], *, install_id: int, owner: str, repo_name: str,
    done: bool,
) -> None:
    """Swap the eyes the webhook put on a command comment for the outcome
    (grug#1620, criterion 2 of #695): +1 when done, -1 otherwise.

    The job carries the comment id but not the eyes reaction's id, so the
    eyes are POSTed again: GitHub answers with the reaction already there,
    whose id the DELETE needs. A job with no comment id (self-recovery, an
    API re-run) has no comment to react on. Never raises."""
    comment_id = int(job.get("comment_id", 0) or 0)
    if not comment_id:
        return
    base = f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo_name, safe='')}"
    eyes_id = _comment_react(install_id, base, comment_id, False, "eyes")
    _comment_react(install_id, base, comment_id, False, "+1" if done else "-1")
    _comment_unreact(install_id, base, comment_id, False, eyes_id)


_INSTALL_REPOS_TTL_S = 300.0
_install_repos: dict[int, tuple[float, frozenset[str]]] = {}
_install_repos_lock = threading.Lock()


def _repo_on_installation(install_id: int, repo_full: str) -> bool:
    """Is `repo_full` on the installation's repository list (grug#2275)?

    A repo taken off the installation stays readable when it is public, so
    a review of it runs the model in full and only then meets a 403 on
    every publish. The list is read once per installation every five
    minutes. A failed read keeps the job: a GitHub blip must not drop a
    review the installation can still post."""
    now = time.monotonic()
    with _install_repos_lock:
        cached = _install_repos.get(install_id)
    if cached is None or now - cached[0] >= _INSTALL_REPOS_TTL_S:
        try:
            rows = with_install_token_retry(
                install_id,
                lambda tok: github_rest.paginate_all(
                    tok, f"{_GH_API}/installation/repositories",
                    item_key="repositories", max_pages=None,
                ),
            )
        except Exception as e:  # noqa: BLE001 - fail open, the job runs as before
            log.warning(
                "rerun_installation_repos_unreadable",
                extra={"install_id": install_id, "kind": type(e).__name__},
            )
            return True
        cached = (now, frozenset(str(row.get("full_name") or "").lower() for row in rows))
        with _install_repos_lock:
            _install_repos[install_id] = cached
    return repo_full.lower() in cached[1]


def _run_one(
    body: str, *, receive_count: int = 0, message_id: str = "",
    first_received_at: float = 0.0,
) -> str:
    """Re-run ONE job. Raises on an infra fetch failure (-> ESM retry -> DLQ).
    Returns a short status for the batch summary log.

    A body `decode_job` rejects (malformed JSON, a missing or unknown
    `schema_version`, an unknown kind, a missing key field) is logged as
    `rerun_job_rejected` and returns `rejected_invalid`, so the consumer
    acks it: a retry cannot repair the body, and redriving it only
    crash-loops it into the DLQ (#579). This is the protocol's one redrive
    decision; `rerun_queue` documents it.

    Keyed by `repo` ("owner/name") - what the Activity row (the trigger) carries
    - NOT a repo_id; the repo_id (for the RepoConfig lookup) is derived from the
    PR's `base.repo.id` in the same fetch."""
    try:
        decoded = decode_job(body)
    except InvalidJob as e:
        log.error(
            "rerun_job_rejected",
            extra={
                "reason": e.reason,
                "error_kind": type(e).__name__,
                "message_id": message_id,
                "receive_count": receive_count,
                "body_len": len(body or ""),
                "redrive": False,
            },
        )
        return "rejected_invalid"
    job = decoded.payload
    install_id = decoded.install_id
    repo_full = decoded.repo  # "owner/name"
    pr_number = decoded.pr_number
    if not is_install_allowlisted(install_id):
        log.info(
            "rerun_skipped_not_allowlisted",
            extra={
                "install_id": install_id,
                "kind": decoded.kind,
                "persona": decoded.persona,
                "repo": repo_full,
                "pr": pr_number,
                "message_id": message_id,
            },
        )
        return "skipped_not_allowlisted"
    if not _repo_on_installation(install_id, repo_full):
        # grug#2275: every write to a repo off the installation answers 403,
        # so the job is dropped before the PR read and any model call.
        log.info(
            "rerun_skipped_repo_not_installed",
            extra={
                "install_id": install_id,
                "kind": decoded.kind,
                "persona": decoded.persona,
                "repo": repo_full,
                "pr": pr_number,
                "message_id": message_id,
            },
        )
        return "skipped_repo_not_installed"
    if decoded.kind == KIND_ASK:
        # Imported here: ask_job, learn_job, and action_job import rerun's
        # GitHub helpers and enqueue functions, so a top-level import would
        # be a cycle (#1592).
        import ask_job  # noqa: PLC0415 - avoid circular import with rerun helpers
        return ask_job.run_ask_job(job)
    if decoded.kind == KIND_ACTION:
        import action_job  # noqa: PLC0415 - avoid circular import with rerun helpers
        return action_job.run_action_job(job)
    if decoded.kind == KIND_LEARN:
        import learn_job  # noqa: PLC0415 - avoid circular import with rerun helpers
        return learn_job.run_learn_job(
            job, receive_count=receive_count, message_id=message_id,
        )
    if decoded.kind == KIND_REVIEW:
        return _run_hot_review(
            job, install_id, repo_full, pr_number, receive_count=receive_count,
            first_received_at=first_received_at, message_id=message_id,
        )
    persona = decoded.persona

    if persona not in _RERUNNABLE:
        # Not an infra failure - don't retry/DLQ a persona we don't drive yet.
        log.info(
            "rerun_unsupported_persona",
            extra={"persona": persona, "repo": repo_full, "pr": pr_number},
        )
        return "skipped_persona"

    owner, _, repo_name = repo_full.partition("/")
    # A job the installation's exhausted GitHub budget refused carries the
    # epoch second the budget resets at (grug#1270). It is HELD until then
    # instead of being run into the same wall - and never dropped.
    deferred = _deferred_rerun_status(job, receive_count, message_id)
    if deferred:
        return deferred
    # Fetch the PR's CURRENT head (+ the repo id, for RepoConfig). A 5xx/
    # RequestError raises -> ESM retry -> DLQ. with_install_token_retry refreshes
    # a stale token once.
    try:
        pr = _fetch_current_pr(install_id, owner, repo_name, pr_number)
    except httpx.HTTPStatusError as error:
        # An exhausted budget defers every persona until the reset (grug#2020),
        # not only the hot review: a raise here redrove the job to the DLQ.
        deferred = _defer_rerun_for_budget_reset(
            job, error, install_id=install_id, repo_full=repo_full,
            pr_number=pr_number, persona=persona, message_id=message_id,
        )
        if deferred:
            return deferred
        if persona not in _CODE_REVIEWER:
            raise
        head_sha = str(job.get("requested_head_sha") or "")
        if not _complete_forbidden_pr_read(
            error, install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha,
        ):
            raise
        _settle_command_reaction(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            done=False,
        )
        return decide_review(job, None).status
    repo_id = int(pr["base"]["repo"]["id"])

    payload = _review_payload(
        install_id=install_id,
        owner=owner,
        repo_name=repo_name,
        pr_number=pr_number,
        pr=pr,
        action="rerun",
    )
    cfg = get_repo_config(install_id, repo_id)
    # Neither dispatch raises a wire exception: each fetches the diff, re-runs
    # its persona, publishes, and upserts the verdict (heal-in-place on an
    # unchanged head, append on a moved-on PR). A repeat outage degrades to a
    # published `errored` row - the job still completed. Guard alone raises when
    # a check that holds or frees Elder's approval did not land: this message
    # runs again.
    if persona in _GUARD:
        dispatch_guard_review(
            payload, blocking=bool(cfg.get("guard_blocking", False)),
        )
    elif persona in _SMASHER:
        # Smasher is advisory-only (no blocking flag); the global master switch
        # is re-checked inside dispatch_smasher_review.
        result = dispatch_smasher_review(payload, blocking=False)
        _settle_command_reaction(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            done=_command_done(result),
        )
    elif persona in _TELLER:
        # Teller has no blocking mode (comment-only, no blocking_flag).
        dispatch_walkthrough_review(payload, blocking=False)
    else:
        # grug#1430: a command job waits behind a review in flight, and a
        # command an earlier run already served completes as coalesced.
        head_sha = str((pr.get("head") or {}).get("sha") or "")
        if str(pr.get("state") or "open") != "open":
            # grug#2160: a command queued before a merge or close reviews
            # nothing: its review would only email a verdict nobody can act on.
            log.info(
                "rerun_skipped_pr_closed",
                extra={"repo": repo_full, "pr": pr_number, "head_sha": head_sha[:8],
                       "merged": bool(pr.get("merged"))},
            )
            _settle_command_reaction(
                job, install_id=install_id, owner=owner, repo_name=repo_name,
                done=False,
            )
            return "rerun_skipped_pr_closed"
        queued = _command_queue_status(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha, message_id=message_id,
            receive_count=receive_count, first_received_at=first_received_at,
        )
        if queued:
            # grug#1620: a coalesced command was served and one past the
            # hold cap was not; a held one is still waiting, eyes and all.
            if queued in _COMMAND_SETTLED_STATUSES:
                _settle_command_reaction(
                    job, install_id=install_id, owner=owner,
                    repo_name=repo_name,
                    done=_COMMAND_SETTLED_STATUSES[queued],
                )
            return queued
        # grug#1275: a redelivery of a re-run whose earlier delivery already
        # published on this head settles from what it published.
        retry_context: dict[str, bool] = {}
        forced = _is_forced(job)
        replayed = _replayed_review_status(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha,
            receive_count=receive_count, first_received_at=first_received_at,
            retry_context=retry_context,
            forced_due_at=float(job.get("not_before", 0) or 0) if forced else None,
        )
        if replayed:
            _settle_command_reaction(
                job, install_id=install_id, owner=owner,
                repo_name=repo_name, done=True,
            )
            return replayed
        started_at = _now()
        # Elder re-run: the `grug:reviewing` label rides it (grug#1270).
        result = _dispatch_elder_rerun(
            {
                **payload, **retry_context, "forced": forced,
                # #2342: a requeued copy keeps this time, so every pass of one
                # forced review shares its finished cohorts.
                "forced_at": float(job.get("queued_at", 0) or 0),
                "queue_message_id": message_id,
            },
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, pr=pr, cfg=cfg,
            receive_count=receive_count,
        )
        # Recorded only once the run returned: a record written at the start
        # let a run killed by a restart coalesce its own redelivery, dropping
        # the command with a +1 (grug#1983).
        done = _command_done(result, forced=forced)
        _record_command_run(
            job, install_id=install_id, repo_full=repo_full,
            pr_number=pr_number, head_sha=head_sha, started_at=started_at,
            forced=forced and done,
        )
        _settle_command_reaction(
            job, install_id=install_id, owner=owner, repo_name=repo_name,
            done=done,
        )
    log.info(
        "rerun_dispatched",
        extra={"repo": f"{owner}/{repo_name}", "pr": pr_number, "persona": persona},
    )
    return "dispatched"


def _mark_reviewing_label(
    *, install_id: int, owner: str, repo_name: str, pr_number: int,
) -> bool:
    """Put the `grug:reviewing` label on the PR while Elder re-reviews it.

    True when the PR carries the label afterwards.

    The label is the visible sign, the Elder CHECK RUN is the truth
    (grug#1270), so a failed write must not fail the review - but it must
    not look like a sign that is up either: a refused write is logged as an
    ERROR and reported as False, so the reader of the log can tell a
    missing sign from a raised one."""
    from review_label import add_reviewing_label

    def _do(token: str) -> bool:
        return add_reviewing_label(
            token=token, owner=owner, repo=repo_name, pr_number=pr_number,
        )

    try:
        attached = bool(with_install_token_retry(install_id, _do))
    except httpx.HTTPError as error:
        log.error(
            "reviewing_label_mark_failed",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "kind": type(error).__name__,
            },
            exc_info=True,
        )
        return False
    if not attached:
        log.error(
            "reviewing_label_mark_refused",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number},
        )
    return attached


def _clear_reviewing_label(
    *, install_id: int, owner: str, repo_name: str, pr_number: int, head_sha: str,
) -> bool:
    """Take the `grug:reviewing` label off the PR now that Elder concluded.

    The CHECK RUN is the source of truth: the label goes only when the Elder
    check on this head reached a terminal conclusion - success, failure and a
    degraded neutral all end the review. A check that is still running, or a
    GitHub that cannot be read, keeps the label; the consumer's sweep clears
    it later if the review really is over (grug#1270).

    True when the PR does not carry the label afterwards. A refused removal
    is logged as an ERROR: a sign that stays up on a head Elder already
    finished would tell every later reader that Elder is busy."""
    from review_label import elder_check_conclusion, remove_reviewing_label

    def _conclusion(token: str) -> str:
        return elder_check_conclusion(
            token=token, owner=owner, repo=repo_name, head_sha=head_sha,
        )

    def _remove(token: str) -> bool:
        return remove_reviewing_label(
            token=token, owner=owner, repo=repo_name, pr_number=pr_number,
        )

    try:
        conclusion = str(with_install_token_retry(install_id, _conclusion) or "")
    except httpx.HTTPError as error:
        log.error(
            "reviewing_label_clear_failed",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
            },
            exc_info=True,
        )
        return False
    if not conclusion:
        # The check has not concluded (or could not be read): the sign
        # stays, and the sweep clears it if the review really is over.
        return False
    try:
        removed = bool(with_install_token_retry(install_id, _remove))
    except httpx.HTTPError as error:
        log.error(
            "reviewing_label_clear_failed",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "kind": type(error).__name__,
            },
            exc_info=True,
        )
        return False
    log.info(
        "reviewing_label_cleared",
        extra={
            "repo": f"{owner}/{repo_name}",
            "pr": pr_number,
            "head_sha": head_sha[:8],
            "conclusion": conclusion,
            "removed": removed,
        },
    )
    if not removed:
        log.error(
            "reviewing_label_clear_refused",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "conclusion": conclusion,
            },
        )
    return removed


def _deferred_rerun_status(
    job: dict[str, Any], receive_count: int, message_id: str,
) -> str | None:
    """The status of a job the installation's GitHub budget refused, or None
    when the job is due (or was never deferred).

    A deferred job is HELD until it is due - never dropped, and never run
    into the same wall (grug#1270)."""
    not_before = float(job.get("not_before", 0) or 0)
    if not_before <= 0:
        return None
    remaining = not_before - _now()
    if remaining <= 0:
        return None
    return _hold_or_requeue_deferred(job, remaining, receive_count, message_id)


def _is_forced(job: dict[str, Any]) -> bool:
    """Whether `job` is a `/grug review` (#2268). Only a literal true counts,
    so a job queued without the mark reads as not forced."""
    return job.get("forced") is True


def _command_fields(job: dict[str, Any]) -> dict[str, Any]:
    """The command identity a requeued copy of `job` must keep (grug#1430):
    the same comment, queued time, hold start, last known head, and the
    forced mark (#2268)."""
    forced = {"forced": True} if _is_forced(job) else {}
    if not job.get("comment_id"):
        return forced
    return {
        **forced,
        "comment_id": int(job["comment_id"]),
        "queued_at": float(job.get("queued_at", 0) or 0),
        "hold_started_at": float(job.get("hold_started_at", 0) or 0),
        "requested_head_sha": str(job.get("requested_head_sha") or ""),
    }


# grug#1430: a command job waits behind an Elder review in flight on the
# same head, polled this often.
_COMMAND_HOLD_POLL_SECONDS = 60
# grug#1447: an Elder run in progress longer than the check-run sweeper's
# stuck-run cutoff (grug#947) has no
# worker left; a command does not wait on it. The hold is bounded by the
# same cutoff, so one orphaned run always ends by that rule before the cap.
_ELDER_RUN_ABANDONED_SECONDS = ELDER_STUCK_MINUTES * 60
_COMMAND_HOLD_MAX_SECONDS = _ELDER_RUN_ABANDONED_SECONDS


def _elder_run_in_flight(
    install_id: int, owner: str, repo_name: str, head_sha: str,
) -> dict[str, Any] | None:
    """The Elder check run queued or in progress on `head_sha`, or None.
    An unreadable listing is NOT a review in flight: holding on a guess
    could hold the command until the cap for nothing."""
    def _do(token: str) -> dict[str, Any] | None:
        for run in list_check_runs_for_ref(token, owner, repo_name, head_sha):
            if not is_own_check_run(run):
                continue
            if str(run.get("name") or "") not in _ELDER_CHECK_NAMES:
                continue
            if str(run.get("status") or "") in {"queued", "in_progress"}:
                return run
        return None

    try:
        return with_install_token_retry(install_id, _do)
    except Exception as error:  # noqa: BLE001 - unreadable reads as not running
        log.warning(
            "rerun_command_check_state_failed",
            extra={"repo": f"{owner}/{repo_name}", "kind": type(error).__name__},
        )
        return None


def _run_age_seconds(run: dict[str, Any], now: float) -> float | None:
    """Seconds since `run` started, or None when it carries no usable
    `started_at` (an unknown age is never read as abandoned)."""
    started_at = str(run.get("started_at") or "")
    if not started_at:
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return now - started.timestamp()


def _answer_command(
    *, install_id: int, owner: str, repo_name: str, pr_number: int, body: str,
) -> bool:
    """Reply on the PR for a held command. True when the reply landed."""
    from interactive import _reply  # type: ignore

    return _reply(
        lambda fn: with_install_token_retry(install_id, fn),
        owner, repo_name, pr_number, body,
    )


def _supersede_abandoned_run(
    run: dict[str, Any], *, install_id: int, owner: str, repo_name: str,
    pr_number: int, head_sha: str, age_s: float,
) -> None:
    """Close an Elder run that lost its worker and say so on the PR
    (grug#1447). Both are best-effort: the fresh review that follows posts
    its own check, which replaces this one either way."""
    minutes = int(age_s // 60)
    result = CheckRunResult(
        name=str(run.get("name") or _ELDER_CHECK_NAME),
        head_sha=str(run.get("head_sha") or head_sha),
        status="completed",
        conclusion="failure",
        title=ABANDONED_CHECK_TITLE,
        summary=(
            f"This Elder run was in progress for {minutes} minutes with no "
            f"conclusion, past the {ELDER_STUCK_MINUTES}-minute "
            "cutoff, so its worker is gone. It is not a real finding. A "
            "queued `/grug` command superseded it with a fresh review of "
            "this commit, whose check replaces this one."
        ),
    )
    run_id = run.get("id")
    if not isinstance(run_id, int):
        # A listing row with no usable id cannot be PATCHed; the fresh
        # review's own check still replaces it.
        log.warning(
            "rerun_command_abandoned_close_skipped",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number},
        )
    else:
        try:
            with_install_token_retry(
                install_id,
                lambda tok: patch_check_run(tok, owner, repo_name, run_id, result),
            )
        except Exception as error:  # noqa: BLE001 - the fresh review replaces it anyway
            log.warning(
                "rerun_command_abandoned_close_failed",
                extra={"repo": f"{owner}/{repo_name}", "pr": pr_number,
                       "kind": type(error).__name__},
            )
    # Not raised on a miss: a redelivery would find the run already closed
    # and could start a second review. The fresh review's own check and
    # board comment are the fallback sign; the miss is logged.
    if not _answer_command(
        install_id=install_id, owner=owner, repo_name=repo_name,
        pr_number=pr_number,
        body=(
            f"Elder's review of {head_sha[:8]} stopped: its check was in "
            f"progress for {minutes} minutes with no worker. Grug marked it "
            "abandoned and started a fresh review for the queued command."
        ),
    ):
        log.warning(
            "rerun_command_abandoned_reply_failed",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number,
                   "head_sha": head_sha[:8]},
        )


def _command_already_served(
    job: dict[str, Any], *, install_id: int, repo_full: str, pr_number: int,
    head_sha: str,
) -> bool:
    """True when a command-triggered Elder run of this same head started
    after this command was queued: that run read everything the commenter
    changed, so a second review would only repeat it. A store error is NOT
    served - a repeat review beats a lost one.

    A forced command (#2268) is served by a forced run only: any other run
    may have answered from the stored verdict or read a delta."""
    from adapters.install_store import get_elder_command_run  # type: ignore

    queued_at = float(job.get("queued_at", 0) or 0)
    if queued_at <= 0 or not head_sha:
        return False
    try:
        last = get_elder_command_run(
            install_id=install_id, repo=repo_full, pr_number=pr_number,
        )
    except Exception as error:  # noqa: BLE001 - not served on a store error
        log.warning(
            "rerun_command_run_lookup_failed",
            extra={"repo": repo_full, "pr": pr_number, "kind": type(error).__name__},
        )
        return False
    forced = _is_forced(job)
    if (
        last and last["head_sha"] == head_sha and last["started_at"] >= queued_at
        and (not forced or last.get("forced") is True)
    ):
        return True
    return not forced and _verdict_since_command(
        install_id=install_id, repo_full=repo_full, pr_number=pr_number,
        head_sha=head_sha, queued_at=queued_at,
    )


_VERDICT_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED"})


def _verdict_since_command(
    *, install_id: int, repo_full: str, pr_number: int, head_sha: str,
    queued_at: float,
) -> bool:
    """True when an Elder verdict review stands on `head_sha` from a run that
    started at or after `queued_at`, whatever started that run (grug#2160).

    The command store records only command-triggered runs, so a review a
    body or ticket edit started after the command was queued did not count,
    and the command ran a second review of the same head and inputs. The run
    start comes from the review's marker (#1764), never its post time. A
    failed listing is NOT served: a repeat review beats a lost one."""
    owner, _, repo_name = repo_full.partition("/")
    try:
        reviews = with_install_token_retry(
            install_id,
            lambda token: list_reviews(token, owner, repo_name, pull_number=pr_number),
        )
    except Exception as error:  # noqa: BLE001 - not served on a read error
        log.warning(
            "rerun_command_verdict_lookup_failed",
            extra={"repo": repo_full, "pr": pr_number, "kind": type(error).__name__},
        )
        return False
    tag = _REVIEW_PERSONA_TAG.format("elder")
    for review in reviews or ():
        if (
            not isinstance(review, dict)
            or review.get("state") not in _VERDICT_STATES
            or str(review.get("commit_id") or "") != head_sha
            or not is_grug(str((review.get("user") or {}).get("login") or ""))
            or tag not in str(review.get("body") or "")
        ):
            continue
        started = review_run_started(review.get("body"))
        if started is not None and started.timestamp() >= queued_at:
            return True
    return False


def _command_queue_status(
    job: dict[str, Any], *, install_id: int, owner: str, repo_name: str,
    pr_number: int, head_sha: str, message_id: str,
    receive_count: int = 0, first_received_at: float = 0.0,
) -> str | None:
    """Coalesce or hold a COMMAND job (grug#1430), or None to run it now.

    - coalesced: a command-triggered run of this head that started after the
      command was queued already served it, or any Elder run that did so
      posted a verdict on the head (grug#2160); the job completes without a
      second review. A forced command counts forced runs only (#2268).
    - held: an Elder review is in flight on this head. The job goes back on
      the queue (its own group, so it stays behind the in-flight work) with
      a short `not_before`, keeping its identity, until that review ends.
      It is never dropped: a failed requeue raises, and SQS redelivers the
      original.
    - superseded (returns None): the in-flight run is older than the
      stuck-run cutoff, so its worker is gone; it is closed as abandoned
      and the command runs now (grug#1447).
    - hold_cap_reached: held for the full cap; the command is not run and
      Grug says so on the PR with the next step (grug#1447).
    - owed re-run (returns None): an earlier delivery of this same message
      degraded and posted the pending re-run check, so this redelivery is
      the re-run that check waits for, and it runs now (grug#2254)."""
    if not job.get("comment_id"):
        return None
    repo_full = f"{owner}/{repo_name}"
    coords = {"repo": repo_full, "pr": pr_number, "head_sha": head_sha[:8],
              "comment_id": int(job["comment_id"])}
    if _command_already_served(
        job, install_id=install_id, repo_full=repo_full, pr_number=pr_number,
        head_sha=head_sha,
    ):
        log.info("rerun_command_coalesced", extra=coords)
        return "rerun_coalesced"
    run = _elder_run_in_flight(install_id, owner, repo_name, head_sha) if head_sha else None
    if run is None:
        return None
    # A held copy that came before it was due spent that receive on waiting. It
    # ran nothing then, so a pending check from that time is another job's.
    due = float(job.get("not_before", 0) or 0)
    waited = 0 < first_received_at < due
    if receive_count >= (3 if waited else 2) and first_received_at > 0 and _rerun_scheduled_elder_check(
        [run], owner=owner, repo_name=repo_name, pr_number=pr_number,
        head_sha=head_sha, since=max(first_received_at, due),
    ):
        # grug#2254: only this job concludes that check, so holding behind
        # it waited until the hold cap dropped the command.
        log.info(
            "rerun_command_runs_its_scheduled_rerun",
            extra={**coords, "receive_count": receive_count},
        )
        return None
    now = _now()
    age = _run_age_seconds(run, now)
    # Strictly past the cutoff, as the sweeper reads it. A held command was
    # queued after its run started, so the run's age always passes the
    # cutoff before the hold reaches the same cap.
    if age is not None and age > _ELDER_RUN_ABANDONED_SECONDS:
        # grug#1447: the run lost its worker; waiting on it is waiting on
        # nothing. Close it and run the command now.
        log.warning(
            "rerun_command_superseded_abandoned_run",
            extra={**coords, "run_age_s": int(age)},
        )
        _supersede_abandoned_run(
            run, install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha, age_s=age,
        )
        return None
    hold_started = float(job.get("hold_started_at", 0) or 0) or now
    if now - hold_started >= _COMMAND_HOLD_MAX_SECONDS:
        held_min = int((now - hold_started) // 60)
        log.warning(
            "rerun_command_hold_cap_reached",
            extra={**coords, "held_s": int(now - hold_started)},
        )
        # grug#1447: the end of a hold is answered, never silent. A reply
        # that did not land raises, so SQS redelivers and it is tried again.
        if not _answer_command(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number,
            body=(
                f"Grug held a queued `/grug` command for {held_min} minutes "
                f"behind an Elder review of {head_sha[:8]} that has not "
                "ended, so the command was not run. Next step: comment "
                f"`/grug {'review' if _is_forced(job) else 'improve'}` again "
                "once the Elder check on this commit "
                "concludes, or push a new commit to start a fresh review."
            ),
        ):
            raise RuntimeError("hold-cap reply did not land")
        return "rerun_hold_cap_reached"
    fields = _command_fields(job)
    fields["hold_started_at"] = hold_started
    fields["requested_head_sha"] = head_sha
    enqueue_rerun(
        install_id=install_id, repo=repo_full, pr_number=pr_number,
        persona=str(job.get("persona", "elder")),
        not_before=now + _COMMAND_HOLD_POLL_SECONDS,
        requeue_of=message_id or uuid.uuid4().hex,
        **fields,
    )
    log.info(
        "rerun_command_held_behind_review",
        extra={**coords, "held_s": int(now - hold_started)},
    )
    return "rerun_held_behind_review"


# grug#1620: the queue statuses that end a command without a fresh run,
# and whether each one counts as done.
_COMMAND_SETTLED_STATUSES = {
    "rerun_coalesced": True,
    "rerun_hold_cap_reached": False,
}


def _record_command_run(
    job: dict[str, Any], *, install_id: int, repo_full: str, pr_number: int,
    head_sha: str, started_at: float, forced: bool = False,
) -> None:
    """Record the start time of a command-triggered Elder run that returned,
    so commands queued before it coalesce into it (#1430). `forced`: a
    forced run that ended with its own result (#2268), the only kind that
    serves another forced command. Best-effort: a missing row only costs a
    repeat review."""
    if not job.get("comment_id") or not head_sha:
        return
    from adapters.install_store import record_elder_command_run  # type: ignore

    try:
        record_elder_command_run(
            install_id=install_id, repo=repo_full, pr_number=pr_number,
            head_sha=head_sha, started_at=started_at, forced=forced,
        )
    except Exception as error:  # noqa: BLE001 - best-effort coalescing record
        log.warning(
            "rerun_command_run_record_failed",
            extra={"repo": repo_full, "pr": pr_number, "kind": type(error).__name__},
        )


def _hold_or_requeue_deferred(
    job: dict[str, Any], remaining: float, receive_count: int, message_id: str,
) -> str:
    """Hold a deferred job until it is due, or replace the copy.

    SQS FIFO cannot delay a single message, so a job the GitHub budget
    refused is enqueued at once and held HERE until it is due (grug#1270).
    The first early arrival is a hold - one receive, not a failure. A REPEAT
    means the visibility call did not take, so the job is replaced by a fresh
    copy: otherwise the message would burn its receive budget and dead-letter
    a command that was never dropped."""
    if receive_count < 2:
        raise JobNotDue(remaining)
    enqueue_rerun(
        install_id=int(job["install_id"]),
        repo=str(job["repo"]),
        pr_number=int(job["pr_number"]),
        persona=str(job.get("persona", "elder")),
        not_before=float(job.get("not_before", 0) or 0),
        requeue_of=message_id,
        **_command_fields(job),
    )
    log.info(
        "rerun_deferred_requeued",
        extra={
            "repo": str(job["repo"]),
            "pr": int(job["pr_number"]),
            "persona": str(job.get("persona", "elder")),
            "remaining_s": int(remaining),
        },
    )
    return "rerun_deferred_requeued"


def _dispatch_redrive(
    status: str, result: dict[str, Any], receive_count: int,
) -> RuntimeError:
    """Only dispatch can request a short retry. ReviewResult also infers
    retries for transient failures, which need the ordinary queue backoff."""
    if (
        result.get("result") == "skipped"
        and result.get("rerun_scheduled") in (True, "true")
        and rerun_pending(receive_count)
    ):
        return ElderRetryScheduled(status)
    return RuntimeError(status)


def _dispatch_elder_rerun(
    payload: dict[str, Any], *, install_id: int, owner: str, repo_name: str,
    pr_number: int, pr: dict[str, Any], cfg: dict[str, Any],
    receive_count: int = 0,
) -> dict[str, Any]:
    """Run Elder on the re-run, label the PR while it runs, and clear the
    label when the Elder check concludes. Returns Elder's dispatch result.

    The `grug:reviewing` label goes on as the re-run STARTS, not only when
    it was queued: a command held back by the GitHub budget carries no sign
    until it finally runs, and the sign must be there while Elder works
    (grug#1270).

    The label comes off in a `finally`: a review that RAISED is a review
    that is over, and a `grug:reviewing` label left on it would tell every
    later reader - and the command path - that Elder is still busy."""
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    snapshot_id = review_snapshot_id_from_pr(pr)
    claim_args = {
        "install_id": install_id,
        "repo": f"{owner}/{repo_name}",
        "pr_number": pr_number,
        "persona": "code_reviewer_rerun",
        "head_sha": snapshot_id,
    }
    claim_status, lease = ReviewClaimLease.acquire(claim_args)
    if claim_status != "acquired" or lease is None:
        log.info(
            "elder_rerun_claim_busy",
            extra={
                "repo": f"{owner}/{repo_name}",
                "pr": pr_number,
                "head_sha": head_sha[:8],
                "snapshot_id": snapshot_id[:11],
                "claim_status": claim_status,
            },
        )
        raise _claim_busy(claim_args)

    cancellation = review_job_cancellation.get()
    try:
        _mark_reviewing_label(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number,
        )
        check_review_job_cancelled()
        watch = start_staleness_watch(
            install_id, owner, repo_name, pr_number, head_sha,
            fetch_pr_if_changed=_fetch_pr_if_changed,
            cancel=cancellation.inference if cancellation is not None else None,
        )
        try:
            result = dispatch_code_review(
                payload,
                blocking=bool(cfg.get("code_reviewer_blocking", False)),
                cancel_event=watch.cancel,
                rerun_pending=rerun_pending(receive_count),
            )
        finally:
            stop_staleness_watch(watch)
        # No deadline check here (#2232): dispatch looks at the deadline right
        # before it publishes, so a returned result is already on GitHub or
        # asks for a redrive below. Raising now would post the review twice.
        if isinstance(result, dict) and (
            result.get("rerun_scheduled")
            or (result.get("result") == "publish_failed" and rerun_pending(receive_count))
        ):
            raise _dispatch_redrive(
                f"Elder rerun needs redrive ({result.get('degraded_reason') or result.get('result')})",
                result, receive_count,
            )
        lease.settle(Transition.RELEASE, "after rerun")
        return result
    except ElderRetryScheduled:
        # A failed release must keep the normal backoff as the claim may still be held.
        lease.settle(Transition.RELEASE, "before scheduled retry")
        raise
    except Exception:
        lease.abort()
        raise
    finally:
        lease.close()
        # Elder concluded: the sign goes with it. The CHECK RUN is the source
        # of truth - success, failure and a degraded neutral all end the
        # review.
        _clear_reviewing_label(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha,
        )


def _current_pr_url(owner: str, repo_name: str, pr_number: int) -> str:
    return f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo_name, safe='')}/pulls/{pr_number}"


def _fetch_current_pr(
    install_id: int, owner: str, repo_name: str, pr_number: int,
) -> dict[str, Any]:
    return with_install_token_retry(
        install_id,
        lambda tok: _gh_get(tok, _current_pr_url(owner, repo_name, pr_number)),
    )


def already_reviewed_before_enqueue(
    *, install_id: int, owner: str, repo_name: str, pr_number: int, head_sha: str,
) -> dict[str, Any] | None:
    """`/grug improve` on an idle head, before it is queued (#2268): the
    structured already-reviewed result when the PR's current head is one
    Elder passed unchanged, else None so the command enqueues as before.

    Built from the consumer's own inputs (`_review_payload`, the repo config
    the consumer loads). Any read that fails, and any doubt, returns None: a
    repeat review beats a lost one."""
    if not head_sha:
        return None
    try:
        pr = _fetch_current_pr(install_id, owner, repo_name, pr_number)
        if str((pr.get("head") or {}).get("sha") or "") != head_sha:
            return None
        repo_id = int(((pr.get("base") or {}).get("repo") or {})["id"])
        cfg = get_repo_config(install_id, repo_id)
        payload = _review_payload(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, pr=pr, action="rerun",
        )
        return _dispatch_already_reviewed(
            payload, blocking=bool(cfg.get("code_reviewer_blocking", False)),
        )
    except Exception as error:  # noqa: BLE001 - an unproven head is reviewed
        log.warning(
            "rerun_preenqueue_check_failed",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number,
                   "kind": type(error).__name__},
        )
        return None


def _complete_forbidden_pr_read(
    error: httpx.HTTPStatusError, *, install_id: int, owner: str,
    repo_name: str, pr_number: int, head_sha: str,
) -> bool:
    """Complete an Elder job whose PR read was denied by GitHub."""
    if (
        not is_github_permission_denied(error.response)
        or error.request.method != "GET"
        or error.request.url != _current_pr_url(owner, repo_name, pr_number)
    ):
        return False
    log.error(
        "elder_pr_read_forbidden",
        extra={
            "install_id": install_id,
            "repo": f"{owner}/{repo_name}",
            "pr": pr_number,
            "status": 403,
            "head_sha": head_sha[:8],
            "github_request_id": error.response.headers.get("X-GitHub-Request-Id", ""),
        },
    )
    posted = _complete_elder_check_open(
        install_id=install_id,
        owner=owner,
        repo_name=repo_name,
        pr_number=pr_number,
        head_sha=head_sha,
        title="Grug cannot read this pull request: 403 from GitHub",
        summary=(
            "GitHub denied Elder's pull request read with HTTP 403. "
            "Confirm the GitHub App installation can access the repository "
            "and has Pull requests permission before re-running Elder."
        ),
        conclusion="failure",
    )
    if not posted:
        raise RuntimeError("Elder 403 check completion did not land") from error
    return True


def _fetch_pr_if_changed(
    install_id: int, owner: str, repo_name: str, pr_number: int, etag: str,
) -> tuple[dict[str, Any] | None, str]:
    """Read the PR only if it moved since `etag`: the PR and its new ETag, or
    None and the same ETag on a 304. GitHub does not charge a 304 against the
    rate limit, so a poll on an unchanged PR is free (grug#1537)."""
    url = _current_pr_url(owner, repo_name, pr_number)

    def _do(token: str) -> tuple[dict[str, Any] | None, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        if etag:
            headers["If-None-Match"] = etag
        resp = httpx.get(url, headers=headers, timeout=_FETCH_TIMEOUT)
        if resp.status_code == 304:
            return None, etag
        resp.raise_for_status()
        return resp.json(), resp.headers.get("ETag", "")

    fetched = with_install_token_retry(install_id, _do)
    # A bare PR object carries no ETag, so the next read is unconditional:
    # reuse only ever follows a real 304, never a missing validator.
    if isinstance(fetched, dict):
        return fetched, ""
    return fetched


def _elder_blocking_from_pr(install_id: int, pr: dict[str, Any]) -> bool | None:
    """The repo's `code_reviewer_blocking` for an already-fetched PR, or
    None when it cannot be read. Callers hand None to `degraded_conclusion`,
    which fails closed (grug#1212). Never raises."""
    try:
        repo_id = int(((pr.get("base") or {}).get("repo") or {})["id"])
        return bool(
            get_repo_config(install_id, repo_id).get("code_reviewer_blocking", False)
        )
    except Exception as error:  # noqa: BLE001 - unknown mode fails closed
        log.warning(
            "elder_blocking_mode_unreadable",
            extra={"install_id": install_id, "kind": type(error).__name__},
        )
        return None


def elder_blocking_for(
    install_id: int, owner: str, repo_name: str, pr_number: int,
) -> bool | None:
    """The repo's Elder mode for a PR known only by coordinates (the DLQ
    announcement), or None when the PR or the config cannot be read.
    Never raises."""
    try:
        pr = _fetch_current_pr(install_id, owner, repo_name, pr_number)
    except Exception as error:  # noqa: BLE001 - unknown mode fails closed
        log.warning(
            "elder_blocking_mode_unreadable",
            extra={"install_id": install_id, "kind": type(error).__name__},
        )
        return None
    return _elder_blocking_from_pr(install_id, pr)


def _repo_id_only(repo: Any) -> dict[str, Any] | None:
    return {"id": repo.get("id")} if isinstance(repo, dict) else None


def _review_payload(
    *,
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    pr: dict[str, Any],
    action: str = "review",
) -> dict[str, Any]:
    """Current GitHub PR JSON -> the dispatch contract, including intent."""
    base = pr.get("base") or {}
    base_repo = base.get("repo") or {}
    return {
        "action": action,
        "installation": {"id": install_id},
        "repository": {
            "id": int(base_repo["id"]),
            "name": repo_name,
            "owner": {"login": owner},
            # grug#1269: Elder tells the spark-gateway whether it is public.
            "private": base_repo.get("private"),
            # grug#1578: with base.ref, picks the steering source.
            "default_branch": base_repo.get("default_branch"),
        },
        "pull_request": {
            "number": pr_number,
            "title": str(pr.get("title") or ""),
            "body": str(pr.get("body") or ""),
            # Only the label that picks the engine: every label here also
            # enters the skip rules and the carried verdict's context.
            "labels": engine_private_labels(pr),
            "draft": bool(pr.get("draft", False)),
            "user": {
                "login": str((pr.get("user") or {}).get("login") or ""),
            },
            # head.repo: living review's fork check (#1187). A deleted
            # fork's head repo is null and stays null (untrusted).
            "head": {
                "sha": (pr.get("head") or {})["sha"],
                "repo": _repo_id_only((pr.get("head") or {}).get("repo")),
            },
            "base": {"sha": base.get("sha"), "ref": base.get("ref")},
        },
    }


def _enqueue_current_review(
    *,
    install_id: int,
    repo_full: str,
    pr_number: int,
    pr: dict[str, Any],
    settle_seconds: int,
    redrive_count: int = 0,
) -> None:
    """Durably hand the freshly fetched eligible snapshot back to the lane."""
    enqueue_review(
        install_id=install_id,
        repo=repo_full,
        pr_number=pr_number,
        requested_base_sha=str((pr.get("base") or {}).get("sha") or ""),
        requested_head_sha=str((pr.get("head") or {}).get("sha") or ""),
        requested_title=str(pr.get("title") or ""),
        requested_body=str(pr.get("body") or ""),
        settle_seconds=settle_seconds,
        redrive_count=redrive_count,
    )


def _redrive_or_give_up(
    *,
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    pr: dict[str, Any],
    settle_seconds: int,
    claimed_head_sha: str,
    current_head_sha: str,
    job_redrive_count: int,
) -> bool:
    """Re-enqueue the freshly fetched snapshot for another pass, or give up
    permanently once a review has been discarded and re-enqueued against the
    SAME head_sha `_MAX_INTENT_DRIFT_REDRIVES` times running (grug#773 AC3) -
    the backstop for a PR whose title/body keeps changing faster than Elder
    can finish reviewing it, which would otherwise repeat this exact
    cancel-then-redrive cycle forever with the check-run stuck `pending`.

    A genuinely NEW commit (current_head_sha != claimed_head_sha) always
    redrives with a fresh count - AC3 is about looping on an UNCHANGED sha,
    never about penalizing an ordinary incremental push. Giving up completes
    the check as a degraded exit (`neutral` in WARN mode, `failure` in BLOCK
    mode): no review landed on this head (grug#1212).

    A new head is not re-enqueued while Elder's auto-pause holds the PR
    (grug#1188): that push was held on purpose, and `/grug resume` or
    `/grug review` reviews it. That case also returns True - nothing gave up.

    Returns True if re-enqueued (or held by the pause), False if it gave up
    instead."""
    repo_full = f"{owner}/{repo_name}"
    same_sha = current_head_sha == claimed_head_sha
    is_held = _held_by_autopause(install_id, repo_full, pr_number, current_head_sha) if not same_sha else False
    decision = decide_redrive(
        same_sha=same_sha,
        job_redrive_count=job_redrive_count,
        is_held_by_autopause=is_held,
    )
    if decision.action == "give_up":
        log.warning(
            "elder_review_intent_drift_exhausted",
            extra={
                "repo": repo_full,
                "pr": pr_number,
                "head_sha": claimed_head_sha[:8],
                "redrive_count": job_redrive_count,
            },
        )
        blocking = _elder_blocking_from_pr(install_id, pr)
        _complete_elder_check_open(
            install_id=install_id,
            owner=owner,
            repo_name=repo_name,
            pr_number=pr_number,
            head_sha=claimed_head_sha,
            title="Elder gave up - PR kept changing mid-review",
            summary=lead_with_degraded_line(
                f"This PR's title or body changed {job_redrive_count} times "
                "while Elder was reviewing the same commit, faster than a "
                "review could finish. Elder gave up rather than loop "
                "forever. " + gate_sentence(blocking) + " Push a no-op "
                "commit, or wait for edits to settle, then re-request "
                "review.",
                "intent_drift_exhausted",
            ),
            conclusion=degraded_conclusion(blocking),
        )
        return False
    if decision.action == "hold":
        return True
    _enqueue_current_review(
        install_id=install_id,
        repo_full=repo_full,
        pr_number=pr_number,
        pr=pr,
        settle_seconds=settle_seconds,
        redrive_count=decision.next_redrive_count,
    )
    return True


def _held_by_autopause(
    install_id: int, repo_full: str, pr_number: int, head_sha: str,
) -> bool:
    """True when Elder's auto-pause (grug#1188) holds this PR's pushes.

    The webhook enqueued nothing for a held push, so a redrive onto that new
    head would review it behind the pause's back. A store error reads as
    not paused: the redrive goes ahead, as it did before the pause existed.
    """
    try:
        paused = is_elder_paused(install_id=install_id, repo=repo_full, pr_number=pr_number)
    except Exception as e:  # noqa: BLE001 - fail open: redrive as before
        log.warning(
            "elder_redrive_pause_lookup_failed",
            extra={"repo": repo_full, "pr": pr_number, "kind": type(e).__name__},
        )
        return False
    if paused:
        log.info(
            "elder_review_redrive_held_by_pause",
            extra={"repo": repo_full, "pr": pr_number, "head_sha": head_sha[:8]},
        )
    return paused


# --- In-progress board-note registry (#819) ---------------------------------
# Mirrors the claim registry in `elder_review`: the re-review note is set when a review
# starts and cleared when it ends, but a SIGTERM'd consumer never runs its
# finally. Notes still registered at shutdown belong to reviews that will
# not finish in this process, so the sweep restores their saved headers.
_ACTIVE_BOARD_NOTES: dict[str, dict[str, Any]] = {}
_ACTIVE_BOARD_NOTES_LOCK = threading.Lock()


def _register_board_note(
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    saved_header: str,
) -> str:
    token = f"{install_id}/{owner}/{repo_name}#{pr_number}"
    with _ACTIVE_BOARD_NOTES_LOCK:
        _ACTIVE_BOARD_NOTES[token] = {
            "install_id": install_id,
            "owner": owner,
            "repo_name": repo_name,
            "pr_number": pr_number,
            "saved_header": saved_header,
        }
    return token


def _unregister_board_note(token: str) -> None:
    with _ACTIVE_BOARD_NOTES_LOCK:
        _ACTIVE_BOARD_NOTES.pop(token, None)


def clear_active_board_notes() -> int:
    """Restore headers for every still-registered in-progress note (#819).

    Called by the consumer's shutdown path alongside
    the claim sweep in `elder_review`: any note still registered belongs to a
    review killed mid-flight. Best-effort per note. Returns the number
    cleared."""
    with _ACTIVE_BOARD_NOTES_LOCK:
        notes = list(_ACTIVE_BOARD_NOTES.items())
        _ACTIVE_BOARD_NOTES.clear()
    cleared = 0
    for _token, note in notes:
        try:
            if _clear_board_in_progress_note(
                int(note["install_id"]),
                str(note["owner"]),
                str(note["repo_name"]),
                int(note["pr_number"]),
                str(note["saved_header"]),
            ):
                cleared += 1
        except Exception:  # best-effort during shutdown
            log.warning(
                "board_in_progress_note_shutdown_clear_failed",
                extra={
                    "repo": f"{note.get('owner')}/{note.get('repo_name')}",
                    "pr": note.get("pr_number"),
                },
                exc_info=True,
            )
    return cleared


def _set_board_in_progress_note(
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
) -> str | None:
    """Set the re-review in-progress board note (#819).

    Returns the saved prior header, or None when there was no board (never
    creates - the note is not worth an email) or the write failed. Never
    raises: the note is cosmetic, the review is not.
    """
    try:
        return with_install_token_retry(
            install_id,
            lambda token: board_client.mark_board_in_progress(
                token,
                owner,
                repo_name,
                pr_number,
                app_id=get_app_id(),
            ),
        )
    except Exception:  # note is best-effort; never fail a review for it
        log.warning(
            "board_in_progress_note_set_failed",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number},
            exc_info=True,
        )
        return None


def _clear_board_in_progress_note(
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
    saved_header: str,
) -> bool:
    """Restore a header saved by `_set_board_in_progress_note` (#819).

    Only restores while the live header is still the in-progress note - if
    the settled write already posted the final verdict, this is a no-op, so
    calling it unconditionally from a finally can never clobber a real
    verdict. Never raises."""
    try:
        return with_install_token_retry(
            install_id,
            lambda token: board_client.clear_board_in_progress(
                token,
                owner,
                repo_name,
                pr_number,
                app_id=get_app_id(),
                saved_header=saved_header,
            ),
        )
    except Exception:  # note is best-effort; never fail a review for it
        log.warning(
            "board_in_progress_note_clear_failed",
            extra={"repo": f"{owner}/{repo_name}", "pr": pr_number},
            exc_info=True,
        )
        return False


@contextlib.contextmanager
def _board_in_progress_note(
    install_id: int,
    owner: str,
    repo_name: str,
    pr_number: int,
):
    """Set the re-review note for the duration of a review (#819).

    Yields the saved prior header (None when no board existed). The finally
    clears the note on EVERY exit - normal return, terminal-path return, or
    exception (redrive/DLQ) - and unregisters it from the SIGTERM sweep. The
    clear is guard-protected: when the settled write already posted the final
    verdict, it does nothing.
    """
    saved = _set_board_in_progress_note(install_id, owner, repo_name, pr_number)
    token = (
        _register_board_note(install_id, owner, repo_name, pr_number, saved)
        if saved is not None
        else None
    )
    try:
        yield saved
    finally:
        if token is not None:
            _unregister_board_note(token)
        if saved is not None:
            _clear_board_in_progress_note(
                install_id,
                owner,
                repo_name,
                pr_number,
                saved,
            )


def _review_step(
    step: NextStep, status: str, *, repo_full: str, pr_number: int,
) -> str:
    """Log the lifecycle step a review job ended on and return its status."""
    log.info(
        "elder_review_step",
        extra={"repo": repo_full, "pr": pr_number, "step": step.value, "status": status},
    )
    return status


# Seconds past the claim's expiry before its message is due again, so the next
# delivery finds the claim free. It is also the whole wait when the claim went
# away between the failed acquire and the read.
_CLAIM_BUSY_SLACK_S = 5


def _claim_busy(claim_args: dict[str, Any]) -> ReviewClaimBusy:
    """The error that hides a review's message until its busy claim expires."""
    return ReviewClaimBusy(
        review_claim_remaining_seconds(**claim_args) + _CLAIM_BUSY_SLACK_S,
    )


def _redrive_review(decision: Decision, *, repo_full: str, pr_number: int) -> RuntimeError:
    """The error a REDRIVE decision raises, with its step logged first."""
    _review_step(decision.step, decision.status, repo_full=repo_full, pr_number=pr_number)
    return RuntimeError(decision.status)


# Seconds past the budget's reset stamp before a held review is due again,
# so the first read after the hold lands in the new window.
_BUDGET_RESET_SLACK_S = 15


def _hold_until_budget_reset(error: httpx.HTTPStatusError) -> None:
    """Hold a review whose PR read the exhausted hourly budget refused.

    Every call fails until the window resets, so running the review sooner
    only spends a receive. Raising into the queue's redrive instead waited
    out the visibility timeout (up to fifteen minutes past the reset) and
    dead-lettered reviews that met the wall a few times. Returns when the
    refusal is not a primary rate limit."""
    reset = primary_rate_limit_reset_epoch(error.response)
    remaining = reset - _now()
    if reset <= 0 or remaining <= 0:
        return
    log.warning(
        "elder_review_held_for_budget_reset",
        extra={"reset_epoch": reset, "hold_s": int(remaining) + _BUDGET_RESET_SLACK_S},
    )
    raise JobNotDue(remaining + _BUDGET_RESET_SLACK_S) from error


def _requeue_deferred_review(
    job: dict[str, Any], *, not_before: float, message_id: str,
) -> None:
    """Enqueue a deferred copy of a hot review without re-posting the
    in-progress check-run (which is already open on the head)."""
    if not _RERUN_QUEUE_URL:
        raise RuntimeError("GRUG_RERUN_QUEUE_URL not configured")
    encoded = encode_review(
        install_id=int(job["install_id"]),
        repo=str(job["repo"]),
        pr_number=int(job["pr_number"]),
        requested_head_sha=str(job.get("requested_head_sha") or ""),
        requested_snapshot_id=str(job.get("requested_snapshot_id") or ""),
        settle_seconds=int(job.get("settle_seconds", 0) or 0),
        redrive_count=int(job.get("redrive_count", 0) or 0),
        not_before=not_before,
        requeue_of=message_id,
    )
    _sqs.send_message(QueueUrl=_RERUN_QUEUE_URL, **encoded.message_kwargs())


def _hold_or_requeue_review(
    job: dict[str, Any], remaining: float, receive_count: int, message_id: str,
) -> str:
    """Hold a deferred hot review until it is due, or replace the copy.

    The first early arrival (or a call without a message_id) raises JobNotDue
    so the consumer hides the message until `not_before`. A repeat early
    arrival means the visibility hide did not take, so the job is replaced by
    a fresh copy instead of burning SQS receives."""
    if receive_count < 2 or not message_id:
        raise JobNotDue(remaining)
    _requeue_deferred_review(
        job,
        not_before=float(job.get("not_before", 0) or 0),
        message_id=message_id,
    )
    log.info(
        "review_deferred_requeued",
        extra={
            "repo": str(job["repo"]),
            "pr": int(job["pr_number"]),
            "remaining_s": int(remaining),
        },
    )
    return "review_deferred_requeued"


def _deferred_review_status(
    job: dict[str, Any], receive_count: int, message_id: str,
) -> str | None:
    """Return a status (or raise JobNotDue) when a deferred review is not yet
    due, or None when it is ready to run."""
    not_before = float(job.get("not_before", 0) or 0)
    if not_before <= 0:
        return None
    remaining = not_before - _now()
    if remaining <= 0:
        return None
    return _hold_or_requeue_review(job, remaining, receive_count, message_id)


def _defer_review_for_budget_reset(
    job: dict[str, Any], error: httpx.HTTPStatusError, *, message_id: str,
) -> str | None:
    """Requeue a hot review past the exhausted GitHub budget reset so the hold
    does not burn SQS receives, falling back to an in-place hold when the queue
    URL or message_id is absent. Returns None when not a primary rate limit."""
    reset = primary_rate_limit_reset_epoch(error.response)
    remaining = reset - _now()
    if reset <= 0 or remaining <= 0:
        return None
    if not message_id or not _RERUN_QUEUE_URL:
        _hold_until_budget_reset(error)
        return None
    not_before = float(reset + _BUDGET_RESET_SLACK_S)
    _requeue_deferred_review(job, not_before=not_before, message_id=message_id)
    log.warning(
        "elder_review_requeued_for_budget_reset",
        extra={
            "repo": str(job["repo"]),
            "pr": int(job["pr_number"]),
            "reset_epoch": reset,
            "hold_s": int(remaining) + _BUDGET_RESET_SLACK_S,
        },
    )
    return "review_deferred_requeued"


def _defer_rerun_for_budget_reset(
    job: dict[str, Any],
    error: httpx.HTTPStatusError,
    *,
    install_id: int,
    repo_full: str,
    pr_number: int,
    persona: str,
    message_id: str,
) -> str | None:
    """Requeue a persona rerun past the exhausted GitHub budget reset so the
    hold does not burn SQS receives, falling back to an in-place hold when the
    queue URL or message_id is absent. Returns None when not a primary rate
    limit."""
    reset = primary_rate_limit_reset_epoch(error.response)
    remaining = reset - _now()
    if reset <= 0 or remaining <= 0:
        return None
    if not message_id or not _RERUN_QUEUE_URL:
        _hold_until_budget_reset(error)
        return None
    not_before = float(reset + _BUDGET_RESET_SLACK_S)
    enqueue_rerun(
        install_id=install_id,
        repo=repo_full,
        pr_number=pr_number,
        persona=persona,
        not_before=not_before,
        requeue_of=message_id,
        **_command_fields(job),
    )
    log.warning(
        "rerun_requeued_for_budget_reset",
        extra={
            "repo": repo_full,
            "pr": pr_number,
            "persona": persona,
            "reset_epoch": reset,
            "hold_s": int(remaining) + _BUDGET_RESET_SLACK_S,
        },
    )
    return "rerun_deferred_requeued"


def _run_hot_review(
    job: dict[str, Any], install_id: int, repo_full: str, pr_number: int,
    receive_count: int = 0, first_received_at: float = 0.0,
    message_id: str = "",
) -> str:
    """Settle, cancel stale work, then run Elder on one current snapshot.

    The full-snapshot claim happens before the wait so duplicate webhook events
    skip immediately. Base, head, title, or body movement during the quiet
    window cancels this job; the event for the new snapshot owns the next
    durable message.

    grug#892: `job["requested_head_sha"]` is checked against this SAME live
    fetch before anything else runs (no claim acquired, no settle, no
    dispatch) - a mismatch means a newer push already superseded this job,
    and per FIFO ordering (MessageGroupId is per-PR-per-persona) whatever
    pushed the head also enqueued a fresh job for it, so retiring here is
    safe: the real review happens under that job's own identity and retry
    budget instead of this one's. This is decided ONLY against live PR
    state (`before`, fetched either way) - a consumer cannot reliably
    inspect the queue for a newer message, so the queue is never consulted.
    A stale job that instead failed mid-flight (a GitHub 403, in the
    incident that filed this) used to burn its full SQS retry budget
    before dead-lettering, blocking the real job for the current head
    behind it in the same FIFO group for as long as that took.

    Every branch below is chosen by `review_lifecycle.decide` (#1592); this
    function performs the effects of the decision it gets back.
    """
    owner, sep, repo_name = repo_full.partition("/")
    if not sep or not owner or not repo_name:
        raise ValueError(f"invalid repo coordinate: {repo_full!r}")
    where = {"repo_full": repo_full, "pr_number": pr_number}
    cancellation = review_job_cancellation.get()

    check_review_job_cancelled()
    deferred = _deferred_review_status(job, receive_count, message_id)
    if deferred:
        return deferred
    try:
        # One charged entry read, ETag included (#2022): the settle check
        # and the staleness watch below are conditional on it, so an
        # unchanged PR costs no further charged read in this lane.
        fetched, before_etag = _fetch_pr_if_changed(
            install_id, owner, repo_name, pr_number, "",
        )
        if fetched is None:
            raise ValueError("current PR read answered 304 with no ETag sent")
        before = fetched
    except httpx.HTTPStatusError as error:
        check_review_job_cancelled()
        deferred = _defer_review_for_budget_reset(
            job, error, message_id=message_id,
        )
        if deferred:
            return deferred
        if not _complete_forbidden_pr_read(
            error, install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=str(job.get("requested_head_sha") or ""),
        ):
            raise
        forbidden = decide_review(job, None)
        return _review_step(forbidden.step, forbidden.status, **where)
    check_review_job_cancelled()
    head_sha = str((before.get("head") or {}).get("sha") or "")
    if not head_sha:
        raise ValueError("current PR has no head SHA")

    entry = decide_review(job, PrSnapshot.from_pr(before))
    if entry.step is NextStep.SUPERSEDE:
        log.info(
            "elder_review_superseded_at_entry",
            extra={
                "repo": repo_full,
                "pr": pr_number,
                "requested_head_sha": entry.close_head_sha[:8],
                "current_head_sha": head_sha[:8],
            },
        )
        _close_superseded(install_id, owner, repo_name, pr_number, entry.close_head_sha)
        return _review_step(entry.step, entry.status, **where)
    if entry.step is NextStep.HOLD_PENDING:
        if entry.status == "draft_skipped":
            log.info(
                "elder_review_draft_skipped",
                extra={"repo": repo_full, "pr": pr_number, "head_sha": head_sha[:8]},
            )
        else:
            log.info(
                "elder_review_ineligible_skipped",
                extra={
                    "repo": repo_full,
                    "pr": pr_number,
                    "head_sha": head_sha[:8],
                    "state": str(before.get("state") or ""),
                },
            )
        return _review_step(entry.step, entry.status, **where)
    repo_id = int(((before.get("base") or {}).get("repo") or {})["id"])
    snapshot_id = review_snapshot_id_from_pr(before)

    claim_args = {
        "install_id": install_id,
        "repo": repo_full,
        "pr_number": pr_number,
        "persona": "code_reviewer",
        # Legacy store API name; the value is intentionally the canonical
        # review-input identity, while head_sha remains the real commit SHA in
        # dispatch payloads and logs.
        "head_sha": snapshot_id,
    }
    claim_status, lease = ReviewClaimLease.acquire(claim_args)
    if claim_status == "completed" or lease is None:
        claimed = decide_review(
            job, None,
            ClaimState.COMPLETED if claim_status == "completed" else ClaimState.BUSY,
        )
        claim_log = {
            "repo": repo_full,
            "pr": pr_number,
            "head_sha": head_sha[:8],
            "snapshot_id": snapshot_id[:11],
        }
        if claimed.step is NextStep.COMPLETE:
            log.info("elder_review_duplicate_snapshot_skipped", extra=claim_log)
            return _review_step(claimed.step, claimed.status, **where)
        log.info("elder_review_snapshot_claim_busy", extra=claim_log)
        _review_step(claimed.step, claimed.status, **where)
        raise _claim_busy(claim_args)

    # The lease registered itself for graceful-shutdown release; close() in
    # the finally runs on every in-process exit (normal, abort, raise), so the
    # shutdown sweep only ever sees claims whose handler was killed mid-flight.
    try:
        check_review_job_cancelled()
        settle_seconds = min(
            _MAX_ELDER_SETTLE_SECONDS,
            max(0, int(job.get("settle_seconds", 0))),
        )
        if settle_seconds:
            log.info(
                "elder_review_settling",
                extra={
                    "repo": repo_full,
                    "pr": pr_number,
                    "head_sha": head_sha[:8],
                    "snapshot_id": snapshot_id[:11],
                    "settle_seconds": settle_seconds,
                },
            )
            if cancellation is None:
                time.sleep(settle_seconds)
            else:
                cancellation.deadline.wait(settle_seconds)
            check_review_job_cancelled()

        changed, after_etag = _fetch_pr_if_changed(
            install_id, owner, repo_name, pr_number, before_etag,
        )
        after = before if changed is None else changed
        check_review_job_cancelled()
        current_head = str((after.get("head") or {}).get("sha") or "")
        current_snapshot_id = review_snapshot_id_from_pr(after)
        settled = decide_review(
            job, PrSnapshot.from_pr(after, current_snapshot_id), ClaimState.HELD,
            claimed_snapshot_id=snapshot_id, claimed_head_sha=head_sha,
        )
        if settled.step is NextStep.HOLD_PENDING:
            lease.settle(Transition.RELEASE, "during settle")
            log.info(
                "elder_review_ineligible_after_settle",
                extra={
                    "repo": repo_full,
                    "pr": pr_number,
                    "head_sha": current_head[:8],
                    "state": str(after.get("state") or ""),
                    "draft": bool(after.get("draft", False)),
                },
            )
            return _review_step(settled.step, settled.status, **where)
        if settled.step is NextStep.SUPERSEDE:
            redrived = _redrive_or_give_up(
                install_id=install_id,
                owner=owner,
                repo_name=repo_name,
                pr_number=pr_number,
                pr=after,
                settle_seconds=settle_seconds,
                claimed_head_sha=head_sha,
                current_head_sha=current_head,
                job_redrive_count=int(job.get("redrive_count", 0)),
            )
            if settled.close_head_sha:
                _close_superseded(
                    install_id, owner, repo_name, pr_number, settled.close_head_sha,
                )
            lease.settle(Transition.RELEASE, "for stale snapshot")
            log.info(
                "elder_review_stale_snapshot_cancelled",
                extra={
                    "repo": repo_full,
                    "pr": pr_number,
                    "claimed_head_sha": head_sha[:8],
                    "current_head_sha": current_head[:8],
                    "claimed_snapshot_id": snapshot_id[:11],
                    "current_snapshot_id": current_snapshot_id[:11],
                },
            )
            # decide_redrive (grug#773 AC3) chose between redrive and give-up.
            if redrived:
                return _review_step(settled.step, "stale_snapshot", **where)
            return _review_step(NextStep.GIVE_UP, "intent_drift_exhausted", **where)

        # grug#1275: an earlier delivery of this message may have published
        # before its consumer died, leaving the claim released by the
        # shutdown sweep. Settle from what it published; never post twice.
        retry_context: dict[str, bool] = {}
        replayed = _replayed_review_status(
            install_id=install_id, owner=owner, repo_name=repo_name,
            pr_number=pr_number, head_sha=head_sha,
            receive_count=receive_count, first_received_at=first_received_at,
            retry_context=retry_context,
        )
        if replayed:
            lease.settle(Transition.COMPLETE, "after replayed review")
            return _review_step(NextStep.COMPLETE, replayed, **where)

        check_review_job_cancelled()
        cfg = get_repo_config(install_id, repo_id)
        # The Elder mode is read ONCE and frozen for this pass: the review
        # and every degraded terminal check below conclude under the same
        # mode (grug#1212), even if the toggle flips mid-flight.
        elder_blocking = bool(cfg.get("code_reviewer_blocking", False))
        # Mid-flight cancellation (#635 follow-up): current_snapshot_id is the
        # snapshot this job is ABOUT to spend the Elder budget on (checked
        # fresh, immediately above). The watch loop re-fetches the PR every
        # 10s for as long as dispatch_code_review is
        # running and sets `cancel` the moment that snapshot changes.
        # dispatch_code_review then returns almost immediately instead of
        # waiting out the arm calls' full remaining duration - the arm
        # calls themselves keep running in the background and get their
        # results discarded (see _call_backend's docstring for why this is
        # "stop waiting on it", not "truly kill it"), but THIS job no
        # longer holds its queue slot / SQS message hostage to them.
        # The watch cancels on HEAD SHA only - the diff is the only input
        # whose change makes the in-flight answer worthless. The freshness id
        # rides along for logging/diagnosis, not as the cancel trigger; it
        # hashes title and body, so using it aborted a running review whenever
        # the author edited their own PR description (the private tracker).
        # #819: the board still shows the previous verdict while the
        # re-review runs. Swap the header to an in-progress note for the
        # duration (sections untouched, never creates); the context
        # manager's finally clears it on every terminal path the settled
        # board write doesn't cover - check-publish failure, DLQ/redrive
        # raise, fail-open, or an unexpected result.
        with _board_in_progress_note(install_id, owner, repo_name, pr_number):
            watch = start_staleness_watch(
                install_id, owner, repo_name, pr_number,
                str((after.get("head") or {}).get("sha") or ""),
                fetch_pr_if_changed=_fetch_pr_if_changed,
                cancel=cancellation.inference if cancellation is not None else None,
                etag=after_etag,
            )
            try:
                was_deferred = float(job.get("not_before", 0) or 0) > 0
                with count_review_calls(repo_full, pr_number):
                    result = dispatch_code_review(
                        {
                            **_review_payload(
                                install_id=install_id,
                                owner=owner,
                                repo_name=repo_name,
                                pr_number=pr_number,
                                pr=after,
                            ),
                            **retry_context,
                            # grug#2119: every delivery after the first follows
                            # a pass that did not settle; a deferred review
                            # spent receive 1 on its planned hold.
                            "prior_degraded_passes": max(
                                receive_count - (2 if was_deferred else 1), 0,
                            ),
                            "queue_message_id": message_id,
                        },
                        blocking=elder_blocking,
                        cancel_event=watch.cancel,
                        rerun_pending=rerun_pending(receive_count),
                    )
            except Exception:
                emit_count("grug.review.outcome", tags={"outcome": "failed"})
                raise
            finally:
                stop_staleness_watch(watch)
            review = ReviewResult.from_dispatch(
                result, rerun_ahead=rerun_pending(receive_count),
            )
            degraded_reason = result.get("degraded_reason", "")
            latest: dict[str, Any] = {}
            latest_snapshot = None
            if degraded_reason == "stale_snapshot":
                latest = _fetch_current_pr(
                    install_id, owner, repo_name, pr_number,
                )
                latest_snapshot = PrSnapshot.from_pr(latest)
            done = decide_review(
                job, latest_snapshot, ClaimState.HELD, review,
                claimed_head_sha=head_sha,
            )
            if signals := pass_signals(review, done):
                outcome, signal_reason = signals
                emit_count("grug.review.outcome", tags={"outcome": outcome})
                if signal_reason:
                    emit_count("grug.review.degraded", tags={"reason": signal_reason})
            if degraded_reason == "stale_snapshot":
                # Same-SHA staleness (title/body intent change): leave the check
                # in_progress - the requeued review on this same head completes
                # it. A terminal neutral here would prematurely green the merge
                # button before the fresh review runs. Unless grug#773 AC3's
                # redrive cap is exhausted, in which case _redrive_or_give_up
                # itself posts the terminal neutral instead of redriving again.
                redrived = (
                    _redrive_or_give_up(
                        install_id=install_id,
                        owner=owner,
                        repo_name=repo_name,
                        pr_number=pr_number,
                        pr=latest,
                        settle_seconds=settle_seconds,
                        claimed_head_sha=head_sha,
                        current_head_sha=latest_snapshot.head_sha if latest_snapshot else "",
                        job_redrive_count=int(job.get("redrive_count", 0)),
                    )
                    if done.step is NextStep.SUPERSEDE
                    else False
                )
                # Schedule the current head before a retryable cleanup read.
                if done.close_head_sha:
                    _close_superseded(install_id, owner, repo_name, pr_number, done.close_head_sha)
                lease.settle(Transition.RELEASE, "during dispatch")
                if done.step is NextStep.HOLD_PENDING:
                    return _review_step(done.step, done.status, **where)
                if redrived:
                    return _review_step(done.step, "stale_snapshot", **where)
                return _review_step(NextStep.GIVE_UP, "intent_drift_exhausted", **where)
            if done.step is NextStep.HOLD_PENDING:
                # NO terminal completion here: a draft/closed PR cannot merge, so
                # a lingering in_progress check blocks nothing - but a terminal
                # neutral on this head WOULD satisfy the required check the
                # moment the PR is reopened/marked ready, before the freshly
                # scheduled review posts. Leave the check pending; the
                # ready_for_review/reopen enqueue completes it via a real review.
                lease.settle(Transition.RELEASE, "during dispatch")
                return _review_step(done.step, done.status, **where)
            if done.step is NextStep.REDRIVE:
                # publish_failed, a retryable degradation, a scheduled re-run
                # (grug#1494) or an unexpected result. `review_rejected` (#770)
                # is not among them: it completes like pass/fail.
                raise _dispatch_redrive(
                    _review_step(done.step, done.status, **where), result, receive_count,
                )
            if done.step is NextStep.FAIL_OPEN:
                # Infra / GH brownout must COMPLETE the required check, never
                # leave in_progress forever and never redrive forever. No review
                # landed, so the conclusion follows the repo's Elder mode
                # (grug#1212): `failure` in BLOCK, `neutral` in WARN - the same
                # `elder_blocking` the review itself ran under. Real model
                # findings still use pass/fail.
                # grug#818: both branches say what every other no-review
                # surface says, and page an operator before they do.
                title = could_not_review_title(degraded_reason)
                if degraded_reason == "freshness_check_failed":
                    # Reached only on the last scheduled delivery: earlier
                    # ones redrove (`RETRIED_FAIL_OPEN_REASONS`).
                    lead = (
                        could_not_review_sentence(degraded_reason)
                        + " GitHub would not serve the pull request to confirm "
                        "the reviewed snapshot was still current. "
                        + gate_sentence(elder_blocking)
                    )
                    missed = "Elder fail-open completion did not land (freshness outage)"
                    note = "after fail-open"
                else:
                    # Unknown skip: complete the check rather than redrive forever.
                    lead = (
                        could_not_review_sentence(degraded_reason) + " "
                        + gate_sentence(elder_blocking)
                    )
                    missed = (
                        "Elder fail-open completion did not land "
                        f"(skip: {degraded_reason or 'unknown'})"
                    )
                    note = "after fail-open skip"
                alert_operator_could_not_review(
                    degraded_reason, pr=f"{owner}/{repo_name}#{pr_number}",
                    surface="fail_open",
                )
                posted = _complete_elder_check_open(
                    install_id=install_id,
                    owner=owner,
                    repo_name=repo_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    title=title,
                    summary=lead_with_degraded_line(lead, degraded_reason),
                    conclusion=degraded_conclusion(elder_blocking),
                )
                if not posted:
                    # ADR-0023: fail-open only counts if the completion landed.
                    # Finishing the job now would leave the required check
                    # in_progress forever with no retry - the exact bug
                    # fail-open exists to prevent. Raise for redrive.
                    raise _redrive_review(Decision(NextStep.REDRIVE, missed), **where)
                lease.settle(Transition.COMPLETE_OR_RELEASE, note)
                return _review_step(done.step, done.status, **where)
            lease.settle(Transition.COMPLETE, "during review")
    except ElderRetryScheduled:
        # A failed release must keep the normal backoff as the claim may still be held.
        lease.settle(Transition.RELEASE, "before scheduled retry")
        raise
    except Exception:
        lease.abort()
        raise
    finally:
        lease.close()
    log.info(
        "elder_review_durable_done",
        extra={"repo": repo_full, "pr": pr_number, **result},
    )
    return _review_step(done.step, done.status, **where)


def handle_rerun_jobs(event: dict[str, Any]) -> dict[str, int]:
    """Consume `grug-rerun-jobs` SQS records (event-source mapping, batch 1).

    Unlike the cave result handler, a failed job is allowed to RAISE so the ESM
    retries it (visibility timeout) -> DLQ after `maxReceiveCount`. With batch
    size 1 each invocation owns exactly one message, so a raise re-drives only
    that job. Returns a summary for the structured log on the success path."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    statuses: list[str] = []
    for rec in records:
        body = rec.get("body", "") if isinstance(rec, dict) else ""
        attrs = rec.get("attributes", {}) if isinstance(rec, dict) else {}
        try:
            receive_count = int((attrs or {}).get("ApproximateReceiveCount", 0))
        except (TypeError, ValueError):
            receive_count = 0
        message_id = str(rec.get("messageId", "")) if isinstance(rec, dict) else ""
        try:
            first_received_at = int(
                (attrs or {}).get("ApproximateFirstReceiveTimestamp", 0),
            ) / 1000.0
        except (TypeError, ValueError):
            first_received_at = 0.0
        # may raise -> ESM retry -> DLQ
        statuses.append(_run_one(
            body, receive_count=receive_count, message_id=message_id,
            first_received_at=first_received_at,
        ))
    return {
        "records": len(records),
        "dispatched": statuses.count("dispatched"),
        "skipped": sum(
            1 for status in statuses
            if status in {
                "skipped_persona", "duplicate_snapshot", "stale_snapshot",
                "draft_skipped", "pr_ineligible", "pr_read_forbidden", "superseded_at_entry",
                "skipped_repo_not_installed",
                "intent_drift_exhausted", "replay_already_reviewed",
                "replay_review_posted", "rejected_invalid",
                "rerun_skipped_pr_closed", "skipped_not_allowlisted",
                "skipped_action_verb",
            }
        ),
    }
