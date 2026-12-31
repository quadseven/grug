# WEBHOOK-ONLY (NOT mirrored): the k8s SQS consumer. The api service
# produces to these queues but never consumes — per ADR-0001 only modules
# BOTH services run are mirrored.
"""SQS consumers for the k8s runtime (#368).

This entrypoint long-polls `grug-cave-results.fifo` and
`grug-rerun-jobs.fifo` (one cave thread plus a bounded rerun worker pool) and
feeds each message to its
per-queue handler, wrapped in the
SAME `Records` event shape — the handlers and their tests are untouched.

Delivery semantics preserved per queue (mirrors the ESM config):

- **rerun-jobs** (`rerun.handle_rerun_jobs`): the handler RAISES on a
  failed re-run. We then do NOT delete — the message reappears after the
  queue's 900s fallback visibility timeout and redrives to the DLQ after
  maxReceiveCount=5 (raised from 3 for deploy-restart headroom, #607),
  exactly like the ESM retry path.
- **cave-results** (`cave_fallback.handle_fallback_result`): the handler
  never raises (logs + skips bad records), so every received message is
  deleted. A defensive catch still deletes on an unexpected raise — the
  ESM equivalent (retrying a poison result message) would just re-log
  three times and DLQ it with no heal.

Batch size is 1 (matches both ESMs), so one raise re-drives exactly one
message and FIFO group ordering is preserved within each queue.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import boto3
from botocore.config import Config as _BotoConfig

import github_app_auth
import llm_client
import memory_log
from personas.code_reviewer.elder_review import (
    ReviewJobCancellation,
    review_job_cancellation,
)
from review_timing import MAX_REVIEW_JOB_TIMEOUT_S as _MAX_REVIEW_JOB_TIMEOUT_S
from review_timing import REVIEW_CANCEL_GRACE_S as _REVIEW_CANCEL_GRACE_S
from rerun_personas import CODE_REVIEWER
from rerun_queue import (
    KIND_RERUN,
    KIND_REVIEW,
    ElderRetryScheduled,
    InvalidJob,
    JobNotDue,
    QueueJob,
    decode_job,
)

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.consumer")

_sqs = boto3.client("sqs")

# Telemetry gets its OWN client with tight timeouts (poolside peer review,
# PR #516): the default ~60s connect/read timeouts could wedge the
# telemetry thread for minutes on an SQS brownout (6 sequential probes),
# skewing the sweep cadence. Depth probes are disposable - fail fast, log,
# and let the next sweep retry. The consume paths keep the default client:
# a long-poll receive SHOULD wait.
_sqs_telemetry = boto3.client(
    "sqs",
    config=_BotoConfig(
        connect_timeout=5, read_timeout=10, retries={"max_attempts": 2},
    ),
)

# Deadline/shutdown cleanup must not inherit the default botocore timeouts:
# this client exists specifically so returning an active receipt cannot delay
# the watchdog's process replacement for minutes during an SQS brownout.
_sqs_cleanup = boto3.client(
    "sqs",
    config=_BotoConfig(
        connect_timeout=2, read_timeout=2, retries={"max_attempts": 1},
    ),
)

# Receive errors back off so a misconfigured queue URL or an IAM gap
# logs at a readable rate instead of hot-looping the pod CPU.
_RECEIVE_ERROR_BACKOFF_S = 30.0

# A deep Elder pass can outlive the queue's base visibility timeout. Review
# messages therefore receive a renewable, per-message lease. The queue-level
# timeout remains a fallback for a deploy race where IAM has not gained
# ChangeMessageVisibility yet; normal rerun/ask messages keep that base lease.
_REVIEW_VISIBILITY_TIMEOUT_S = 600
_REVIEW_VISIBILITY_HEARTBEAT_S = 120.0
# Give a degraded backend breathing room without hiding the receipt for
# the remainder of the long-running review lease.
_SCHEDULED_REVIEW_RETRY_S = 30
_DEFAULT_REVIEW_JOB_TIMEOUT_S = 720.0
_MIN_REVIEW_JOB_TIMEOUT_S = 60.0
# Share of the deadline after which the watchdog names a running review in the
# log (#1939). At the live 800s that is 720s, past the 700s the model calls may
# use, so a review named here has more than a slow model behind it.
_REVIEW_DEADLINE_NEAR = 0.9
_REVIEW_TIMEOUT_PUBLISH_BUDGET_S = 20.0
_REVIEW_PUBLISH_RESERVE_S = 40.0
_REVIEW_CLEANUP_TIMEOUT_S = 5.0
_SIBLING_DRAIN_TIMEOUT_S = 60.0
# How long a process that was told to stop lets its workers finish what they
# hold. It must end inside terminationGracePeriodSeconds (900s), with time left
# for the hand-back. A dead thread or a crash gets the short wait.
_SHUTDOWN_DRAIN_S = 860.0
_SHUTDOWN_JOIN_S = 15.0
_STUCK_JOB_REDELIVERY_BACKOFF_S = 60
_REVIEW_VISIBILITY_LOCK_TIMEOUT_S = 1.0
_DEFAULT_RERUN_WORKERS = 4
# SQS rejects a visibility timeout above 12h; stay a minute under it.
_MAX_NOT_DUE_HIDE_S = 43200 - 60
_MAX_RERUN_WORKERS = 16

_stop = threading.Event()
_job_counts = memory_log.JobCounts()


@dataclass(frozen=True, slots=True)
class QueueSpec:
    """One consumed queue: where to poll, what handles it, and whether a
    handler raise should still delete (False → redrive via visibility
    timeout, the rerun DLQ contract)."""

    kind: str
    url_env: str
    handler: Callable[[dict[str, Any]], Any]
    delete_on_error: bool
    workers: int = 1


@dataclass(frozen=True, slots=True)
class _VisibilityHeartbeat:
    stop: threading.Event
    thread: threading.Thread


@dataclass(slots=True)
class _ActiveReviewJob:
    queue_url: str
    receipt: str
    message_id: str
    worker: str
    started_at: float
    deadline_at: float
    lease_stop: threading.Event
    visibility_lock: threading.Lock
    cancellation: ReviewJobCancellation = field(default_factory=ReviewJobCancellation)
    cancel_by: float = math.inf
    review: QueueJob | None = None
    deadline_near: bool = False
    stuck: bool = False


_ACTIVE_REVIEW_JOBS: dict[str, _ActiveReviewJob] = {}
_ACTIVE_REVIEW_JOBS_LOCK = threading.Lock()


def _review_job_timeout_s() -> float:
    """Absolute review budget, clamped below the queue's 900s base lease."""
    raw = os.getenv(
        "GRUG_REVIEW_JOB_TIMEOUT_S", str(_DEFAULT_REVIEW_JOB_TIMEOUT_S),
    )
    try:
        value = float(raw)
    except ValueError:
        log.warning("consumer_review_timeout_invalid", extra={"value": raw})
        return _DEFAULT_REVIEW_JOB_TIMEOUT_S
    if not math.isfinite(value):
        log.warning("consumer_review_timeout_invalid", extra={"value": raw})
        return _DEFAULT_REVIEW_JOB_TIMEOUT_S
    return min(_MAX_REVIEW_JOB_TIMEOUT_S, max(_MIN_REVIEW_JOB_TIMEOUT_S, value))


def _register_active_review_job(
    queue_url: str,
    receipt: str,
    message_id: str,
    *,
    now: float | None = None,
    review: QueueJob | None = None,
) -> _ActiveReviewJob:
    started_at = time.monotonic() if now is None else now
    job = _ActiveReviewJob(
        queue_url=queue_url,
        receipt=receipt,
        message_id=message_id,
        worker=threading.current_thread().name,
        started_at=started_at,
        deadline_at=started_at + _review_job_timeout_s(),
        lease_stop=threading.Event(),
        visibility_lock=threading.Lock(),
        review=review,
    )
    with _ACTIVE_REVIEW_JOBS_LOCK:
        _ACTIVE_REVIEW_JOBS[receipt] = job
    return job


def _unregister_active_review_job(receipt: str) -> None:
    with _ACTIVE_REVIEW_JOBS_LOCK:
        _ACTIVE_REVIEW_JOBS.pop(receipt, None)


def _expired_review_jobs(*, now: float | None = None) -> list[_ActiveReviewJob]:
    checked_at = time.monotonic() if now is None else now
    with _ACTIVE_REVIEW_JOBS_LOCK:
        return [
            job for job in _ACTIVE_REVIEW_JOBS.values()
            if checked_at >= job.deadline_at
        ]


def _warn_of_near_deadlines(now: float) -> None:
    """Log each review once when it comes near its deadline, before the cancel
    (#1939), with the pull request it reviews."""
    with _ACTIVE_REVIEW_JOBS_LOCK:
        near = [
            job for job in _ACTIVE_REVIEW_JOBS.values()
            if not job.deadline_near and now < job.deadline_at
            and now - job.started_at
            >= _REVIEW_DEADLINE_NEAR * (job.deadline_at - job.started_at)
        ]
        for job in near:
            job.deadline_near = True
    for job in near:
        log.warning(
            "consumer_review_deadline_near",
            extra={
                "message_id": job.message_id,
                "worker": job.worker,
                "repo": job.review.repo if job.review else "",
                "pr": job.review.pr_number if job.review else 0,
                "age_s": round(now - job.started_at, 1),
                "deadline_s": round(job.deadline_at - job.started_at, 1),
            },
        )


def _cancel_overdue_reviews() -> set[str]:
    """Request cancellation once per job. Return stuck worker thread names."""
    now = time.monotonic()
    _warn_of_near_deadlines(now)
    overdue = [
        job for job in _expired_review_jobs(now=now)
        if not job.cancellation.deadline.is_set()
    ]
    for job in overdue:
        job.cancel_by = now + _REVIEW_CANCEL_GRACE_S
        job.cancellation.request()
    if overdue:
        log.error(
            "consumer_review_deadline_exceeded",
            extra={
                "jobs": [
                    {
                        "message_id": job.message_id,
                        "worker": job.worker,
                        "age_s": round(now - job.started_at, 1),
                        "deadline_s": round(job.deadline_at - job.started_at, 1),
                    }
                    for job in overdue
                ],
            },
        )
    stuck_workers: set[str] = set()
    with _ACTIVE_REVIEW_JOBS_LOCK:
        for job in _ACTIVE_REVIEW_JOBS.values():
            if now >= job.cancel_by:
                job.stuck = True
                job.lease_stop.set()
                stuck_workers.add(job.worker)
    if stuck_workers:
        _stop.set()
    return stuck_workers


def _release_review_lease(
    job: _ActiveReviewJob, *, visibility_timeout: int = 0,
) -> bool:
    """Make a receipt available once its visibility renewals have stopped."""
    if not job.visibility_lock.acquire(timeout=_REVIEW_VISIBILITY_LOCK_TIMEOUT_S):
        log.warning(
            "consumer_review_visibility_lock_timed_out",
            extra={"message_id": job.message_id},
        )
        return False
    try:
        _sqs_cleanup.change_message_visibility(
            QueueUrl=job.queue_url,
            ReceiptHandle=job.receipt,
            VisibilityTimeout=visibility_timeout,
        )
        return True
    except Exception as e:  # noqa: BLE001 - SQS can retry after visibility expires
        log.warning(
            "consumer_review_lease_release_failed",
            extra={"message_id": job.message_id, "kind": type(e).__name__},
        )
        return False
    finally:
        job.visibility_lock.release()


def _close_expired_reviews_bounded(jobs: list[_ActiveReviewJob]) -> None:
    """Give expired reviews one shared publication window before redelivery."""
    from rerun import close_timed_out_elder_check

    deadline = time.monotonic() + _REVIEW_TIMEOUT_PUBLISH_BUDGET_S
    threads = [
        threading.Thread(
            target=close_timed_out_elder_check, args=(job.review,),
            name="review-timeout-publish", daemon=True,
        )
        for job in jobs if job.review is not None
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        log.error(
            "consumer_review_timeout_publish_budget_exceeded",
            extra={"timeout_s": _REVIEW_TIMEOUT_PUBLISH_BUDGET_S},
        )


def _release_active_review_leases() -> int:
    """Stop renewals and release every in-flight review lease."""
    with _ACTIVE_REVIEW_JOBS_LOCK:
        jobs = list(_ACTIVE_REVIEW_JOBS.values())
    for job in jobs:
        job.lease_stop.set()
    return sum(
        _release_review_lease(
            job,
            visibility_timeout=(
                _STUCK_JOB_REDELIVERY_BACKOFF_S if job.stuck else 0
            ),
        )
        for job in jobs
    )


def _release_active_review_claims() -> int:
    from personas.code_reviewer.elder_review import (
        release_active_review_claims,
    )

    return release_active_review_claims()


def _clear_active_board_notes() -> int:
    # #819: alongside the claim release, restore the headers of any
    # in-progress board notes orphaned by the shutdown.
    from rerun import clear_active_board_notes  # type: ignore[attr-defined]

    return clear_active_board_notes()


def _release_inflight_reviews() -> tuple[int, int]:
    """Release the claims first, then return the SQS work that needs them.

    A message returned first can be redelivered while its claim is still held,
    and a busy claim hides the message until the claim expires (#2232)."""
    try:
        claims = _release_active_review_claims()
    except Exception as e:  # noqa: BLE001 - termination must survive cleanup failure
        log.warning(
            "consumer_review_claim_release_failed",
            extra={"kind": type(e).__name__},
            exc_info=True,
        )
        claims = 0
    leases = _release_active_review_leases()
    try:
        _clear_active_board_notes()
    except Exception as e:  # termination must survive cleanup failure
        log.warning(
            "consumer_board_note_clear_failed",
            extra={"kind": type(e).__name__},
            exc_info=True,
        )
    return leases, claims


def _release_inflight_reviews_bounded() -> tuple[int, int]:
    """Best-effort cleanup that cannot delay process replacement indefinitely."""
    result = (0, 0)

    def _release() -> None:
        nonlocal result
        try:
            result = _release_inflight_reviews()
        except Exception as e:  # noqa: BLE001 - cleanup is best-effort before exit
            log.error(
                "consumer_review_cleanup_failed",
                extra={"kind": type(e).__name__},
                exc_info=True,
            )

    thread = threading.Thread(
        target=_release,
        name="review-cleanup",
        daemon=True,
    )
    thread.start()
    thread.join(timeout=_REVIEW_CLEANUP_TIMEOUT_S)
    if thread.is_alive():
        log.error(
            "consumer_review_cleanup_timed_out",
            extra={"timeout_s": _REVIEW_CLEANUP_TIMEOUT_S},
        )
        return (0, 0)
    return result


def _drain_healthy_workers(
    threads: list[threading.Thread],
    stuck_workers: set[str],
) -> None:
    """Wait up to _SIBLING_DRAIN_TIMEOUT_S for non-stuck workers to finish."""
    healthy = [t for t in threads if t.name not in stuck_workers and t.is_alive()]
    if not healthy:
        return
    deadline = time.monotonic() + _SIBLING_DRAIN_TIMEOUT_S
    for thread in healthy:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))


def _finish_held_work(threads: list[threading.Thread], limit_s: float) -> None:
    """Wait up to `limit_s` for the workers to finish what they hold.

    The workers take nothing new once `_stop` is set. The watchdog loop has
    ended by then, so the review deadline is enforced here; a review that is
    stuck ends the wait."""
    end = time.monotonic() + limit_s
    while any(thread.is_alive() for thread in threads):
        left = end - time.monotonic()
        if left <= 0 or _cancel_overdue_reviews():
            return
        tick = time.monotonic() + min(5.0, left)
        for thread in threads:
            thread.join(timeout=max(0.0, tick - time.monotonic()))


def _hard_exit(code: int) -> None:
    """Terminate wedged non-daemon workers that Python cannot cancel safely."""
    os._exit(code)


def _exit_if_workers_remain(
    threads: list[threading.Thread], *, died: bool,
) -> None:
    remaining = [thread.name for thread in threads if thread.is_alive()]
    if not remaining:
        return
    code = 1 if died else 0
    log.warning(
        "consumer_shutdown_workers_stuck",
        extra={"threads": remaining, "exit_code": code},
    )
    _hard_exit(code)


def _rerun_workers() -> int:
    """Bounded worker count so long reviews do not globally block the FIFO.

    SQS still serializes each MessageGroupId. Review producers use a per-PR
    group while operator asks/reruns retain their own groups, so unrelated work
    can proceed without sacrificing ordering for one PR.
    """
    raw = os.getenv("GRUG_RERUN_WORKERS", str(_DEFAULT_RERUN_WORKERS))
    try:
        value = int(raw)
    except ValueError:
        log.warning("consumer_rerun_workers_invalid", extra={"value": raw})
        return _DEFAULT_RERUN_WORKERS
    return min(_MAX_RERUN_WORKERS, max(1, value))


def _specs() -> list[QueueSpec]:
    """Build the queue table. Imported lazily so the consumer process
    only loads each handler's dependency graph once, and tests can patch
    the handler modules before the table is built."""
    from cave_fallback import handle_fallback_result
    from rerun import handle_rerun_jobs  # type: ignore[attr-defined]

    return [
        QueueSpec(
            kind="rerun-jobs",
            url_env="GRUG_RERUN_QUEUE_URL",
            handler=handle_rerun_jobs,
            delete_on_error=False,
            workers=_rerun_workers(),
        ),
        QueueSpec(
            kind="cave-results",
            url_env="GRUG_CAVE_RESULTS_QUEUE_URL",
            handler=handle_fallback_result,
            delete_on_error=True,
        ),
    ]


def _queue_arn(queue_url: str) -> str:
    """Resolve the queue ARN once at startup — the handlers' routing and
    log context expect the ESM's `eventSourceARN` field to be real."""
    attrs = _sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])
    return attrs["Attributes"]["QueueArn"]


def _esm_event(arn: str, message: dict[str, Any]) -> dict[str, Any]:
    """Wrap one raw `receive_message` message in the event-source-mapping
    batch shape the handlers were written against (batch of 1)."""
    return {
        "Records": [
            {
                "eventSource": "aws:sqs",
                "eventSourceARN": arn,
                "messageId": message.get("MessageId", ""),
                "body": message.get("Body", ""),
                "attributes": message.get("Attributes", {}),
            }
        ]
    }


def _is_elder_review_job(job: QueueJob) -> bool:
    """Return whether this queue job runs a potentially long Elder review."""
    return job.kind in (KIND_REVIEW, KIND_RERUN) and job.persona in CODE_REVIEWER


def _durable_review(spec: QueueSpec, message: dict[str, Any]) -> QueueJob | None:
    """Identify messages that own a potentially long Elder pass."""
    if spec.kind != "rerun-jobs":
        return None
    try:
        job = decode_job(str(message.get("Body", "")))
    except InvalidJob:
        # The handler rejects and acks it at once: no long pass to lease.
        return None
    return job if _is_elder_review_job(job) else None


def _extend_review_visibility(
    queue_url: str, receipt: str, message_id: str,
) -> bool:
    try:
        _sqs_cleanup.change_message_visibility(
            QueueUrl=queue_url,
            ReceiptHandle=receipt,
            VisibilityTimeout=_REVIEW_VISIBILITY_TIMEOUT_S,
        )
        return True
    except Exception as e:  # noqa: BLE001 - queue base visibility remains fallback
        log.warning(
            "consumer_review_visibility_heartbeat_failed",
            extra={"message_id": message_id, "kind": type(e).__name__},
        )
        return False


def _review_visibility_loop(
    queue_url: str,
    receipt: str,
    message_id: str,
    stop: threading.Event,
    visibility_lock: threading.Lock,
) -> None:
    while not stop.wait(_REVIEW_VISIBILITY_HEARTBEAT_S):
        with visibility_lock:
            if stop.is_set():
                return
            _extend_review_visibility(queue_url, receipt, message_id)


def _start_review_visibility_heartbeat(
    queue_url: str,
    receipt: str,
    message_id: str,
    *,
    stop: threading.Event | None = None,
    visibility_lock: threading.Lock | None = None,
) -> _VisibilityHeartbeat | None:
    """Start a renewable visibility lease, or use queue fallback on failure."""
    stop = threading.Event() if stop is None else stop
    visibility_lock = threading.Lock() if visibility_lock is None else visibility_lock
    with visibility_lock:
        if stop.is_set() or not _extend_review_visibility(
            queue_url, receipt, message_id,
        ):
            return None
    thread = threading.Thread(
        target=_review_visibility_loop,
        args=(queue_url, receipt, message_id, stop, visibility_lock),
        name="review-visibility-heartbeat",
        daemon=True,
    )
    thread.start()
    return _VisibilityHeartbeat(stop=stop, thread=thread)


def _stop_review_visibility_heartbeat(
    heartbeat: _VisibilityHeartbeat | None,
) -> None:
    if heartbeat is None:
        return
    heartbeat.stop.set()
    heartbeat.thread.join(timeout=1.0)


# --- owned queue-depth telemetry (#379) ------------------------------
# The DD AWS integration does not collect aws.sqs.* in this org, which left
# the queue/DLQ monitors permanently blind; the consumer owns the queues'
# depth signal instead. Full rationale + monitor semantics:
# specs/DESIGN.md "Owned queue-depth telemetry".


def _telemetry_interval_s() -> float:
    """Interval knob, clamped to [10, 300]s: a malformed value must not
    crash the consumer at import for a telemetry knob, near-zero must not
    hot-loop GetQueueAttributes, and an interval above the monitors' 15m
    window would starve every query into permanent No Data (the trap this
    telemetry retires)."""
    raw = os.getenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "60")
    try:
        val = float(raw)
    except ValueError:
        log.warning("queue_telemetry_bad_interval", extra={"raw": raw})
        return 60.0
    clamped = min(300.0, max(10.0, val))
    if clamped != val:
        log.warning(
            "queue_telemetry_interval_clamped",
            extra={"raw": raw, "clamped": clamped},
        )
    return clamped


_TELEMETRY_INTERVAL_S = _telemetry_interval_s()

_TELEMETRY_QUEUE_NAMES = (
    "grug-rerun-jobs.fifo",
    "grug-rerun-jobs-dlq.fifo",
    "grug-cave-jobs.fifo",
    "grug-cave-jobs-dlq.fifo",
    "grug-cave-results.fifo",
    "grug-cave-results-dlq.fifo",
)


def _telemetry_base_url() -> str | None:
    """Derive the account-scoped SQS URL prefix from a queue URL the pod
    already carries - queue NAMES are fixed (explicit `name=` in Pulumi),
    so all six URLs are just prefix + fixed name, no extra env plumbing.
    Returns None (and the caller warns) if no env URL is present or the
    value has no path segment to strip."""
    for env_name in ("GRUG_RERUN_QUEUE_URL", "GRUG_CAVE_RESULTS_QUEUE_URL"):
        url = os.getenv(env_name, "")
        if not url:
            continue
        base, sep, tail = url.rpartition("/")
        if sep and tail:
            return base
    return None


def _emit_queue_depth_once() -> int:
    """One depth sweep. Returns queues successfully PROBED (emit_gauge is
    fire-and-forget UDP - delivery is the monitors' No Data problem, not
    ours). Per-queue best-effort: an AccessDenied on one queue must not
    cost the others their gauge. Each queue also emits a 1/0
    telemetry_queue_ok boolean per sweep: a queue whose success rate sinks
    below half over the monitor window pages BY NAME via the
    '[grug-consumer] Queue telemetry degraded' monitor - so neither a
    sustained nor an INTERMITTENT partial failure can silently re-blind
    that queue's depth monitor (audit stage-2 HIGH + codex peer review,
    PR #516)."""
    # late: patchable, and webhook-image only
    from observability import NoopBackend, emit_gauge, get_metrics_backend

    backend = get_metrics_backend()
    if isinstance(backend, NoopBackend):
        # #1208: the sweep exists only to feed gauges. Nobody receives them =
        # no SQS probes and no log line, rather than 12 probes a minute into
        # a no-op.
        return 0
    if not backend.reachable():
        # Sweep-level guard: without an agent host every emit would
        # skip-warn individually (12 lines/min forever); one line per
        # sweep says the same thing. Total metric silence still reaches
        # the health monitor's notify_no_data pager.
        log.warning("queue_telemetry_no_agent_host")
        return 0
    base = _telemetry_base_url()
    if base is None:
        log.warning("queue_telemetry_no_base_url")
        return 0
    probed = 0
    for name in _TELEMETRY_QUEUE_NAMES:
        try:
            attrs = _sqs_telemetry.get_queue_attributes(
                QueueUrl=f"{base}/{name}",
                AttributeNames=[
                    "ApproximateNumberOfMessages",
                    "ApproximateNumberOfMessagesNotVisible",
                ],
            )["Attributes"]
            visible = float(attrs.get("ApproximateNumberOfMessages", 0))
            in_flight = float(
                attrs.get("ApproximateNumberOfMessagesNotVisible", 0)
            )
            emit_gauge("grug.sqs.messages_visible", visible, {"queue": name})
            emit_gauge(
                "grug.sqs.messages_not_visible", in_flight, {"queue": name}
            )
            # SQS only exposes age-of-oldest through CloudWatch, which this
            # deployment intentionally does not ingest. This owned signal
            # distinguishes a healthy saturated worker pool (waiting AND
            # in-flight work) from a queue whose consumer has stopped
            # claiming messages. The monitor requires this state throughout
            # its full window, so a normal between-claims instant cannot page.
            emit_gauge(
                "grug.sqs.stalled",
                1.0 if visible > 0 and in_flight == 0 else 0.0,
                {"queue": name},
            )
            probed += 1
            emit_gauge("grug.sqs.telemetry_queue_ok", 1.0, {"queue": name})
        except Exception as e:  # noqa: BLE001 - per-queue best-effort
            # botocore folds most service errors (AccessDenied, throttle)
            # into ClientError; the wire Code is the diagnosable bit.
            code = getattr(e, "response", None)
            code = (code or {}).get("Error", {}).get("Code") if isinstance(code, dict) else None
            log.warning(
                "queue_depth_probe_failed",
                extra={"queue": name, "kind": type(e).__name__, "code": code},
            )
            emit_gauge("grug.sqs.telemetry_queue_ok", 0.0, {"queue": name})
    return probed


def _telemetry_loop() -> None:
    """Thread body: depth sweep every interval until shutdown. Hard-wrapped
    never-raise; if this loop somehow dies anyway, the telemetry-health
    monitor's notify_no_data pages on the metric going silent - the pod is
    NOT restarted for a telemetry failure (the watchdog excludes this
    thread on purpose; review data flow > metric flow)."""
    log.info(
        "queue_telemetry_started",
        extra={"interval_s": _TELEMETRY_INTERVAL_S,
               "queues": len(_TELEMETRY_QUEUE_NAMES)},
    )
    while not _stop.is_set():
        try:
            _emit_queue_depth_once()
        except Exception as e:  # noqa: BLE001 - belt-and-suspenders
            log.warning(
                "queue_telemetry_cycle_failed", extra={"kind": type(e).__name__},
            )
        _stop.wait(_TELEMETRY_INTERVAL_S)


# --- the `grug:reviewing` label sweep (grug#1270) -------------------------
# The `grug:reviewing` label is the visible sign that Elder is re-reviewing
# a PR. Every write has a removal, but a removal CAN be missed: the run
# crashed, the head moved, the pod was killed between the two calls. A
# label that outlives its review tells every later reader - and the command
# path - that Elder is busy, which is exactly what this ticket exists to
# stop. The sweep is the backstop: it removes the labels whose head has no
# in-progress Elder check. It costs one listing call per repo of the
# installation per sweep, and nothing at all for a repo with no label on it.


_LABEL_SWEEP_INTERVAL_S = 600.0

# The sweep's work is bounded on purpose. A busy installation (many repos,
# many labeled PRs) must not be able to make one pass grow without limit:
# the sweep would then take longer than the interval between two sweeps and
# the backstop would stop being one. The bounds are generous - they are a
# runaway backstop, not a real ceiling - and the installations are walked
# from a rotating cursor, so a capped pass still reaches every one of them.
_LABEL_SWEEP_MAX_INSTALLS = 25
_LABEL_SWEEP_MAX_REMOVALS_PER_INSTALL = 50

# Where the next sweep starts. Module state on purpose: the sweep is the
# only writer, and it runs in one thread.
_label_sweep_cursor = 0


def _sweep_window(installs: list[int]) -> list[int]:
    """The installations this pass visits.

    The list is walked from the rotating cursor, so a pass that is capped
    by `_LABEL_SWEEP_MAX_INSTALLS` still reaches every installation over
    successive passes - no installation is starved by the cap."""
    global _label_sweep_cursor
    if not installs:
        return []
    start = _label_sweep_cursor % len(installs)
    _label_sweep_cursor = (start + _LABEL_SWEEP_MAX_INSTALLS) % len(installs)
    rotated = installs[start:] + installs[:start]
    return rotated[:_LABEL_SWEEP_MAX_INSTALLS]


def _label_sweep_once() -> int:
    """One sweep over the allowlisted installations. Returns the number of
    stale labels removed.

    Bounded on purpose: at most `_LABEL_SWEEP_MAX_INSTALLS` installations
    are visited per pass and at most `_LABEL_SWEEP_MAX_REMOVALS_PER_INSTALL`
    labels are removed per installation. What a cap leaves behind is swept
    by the next pass (grug#1270)."""
    from adapters.install_store import list_allowlisted_installs
    from github_budget import budget_is_low
    from review_label import sweep_stale_labels

    try:
        installs = list_allowlisted_installs()
    except Exception as e:  # noqa: BLE001 - the store must not break the sweep
        log.warning(
            "reviewing_label_sweep_installs_failed",
            extra={"kind": type(e).__name__},
        )
        return 0
    removed = 0
    for install_id in _sweep_window(list(installs)):
        if budget_is_low(install_id):
            continue
        removed += sweep_stale_labels(
            install_id=install_id,
            max_removals=_LABEL_SWEEP_MAX_REMOVALS_PER_INSTALL,
        )
    return removed


def _label_sweep_loop() -> None:
    """Thread body: one sweep per interval until shutdown. Never raises -
    a sweep failure must never take the consumer pod down (the watchdog
    excludes this thread, exactly like the telemetry one)."""
    log.info("reviewing_label_sweep_started", extra={"interval_s": _LABEL_SWEEP_INTERVAL_S})
    while not _stop.is_set():
        try:
            removed = _label_sweep_once()
        except Exception as e:  # noqa: BLE001 - belt-and-suspenders
            log.warning(
                "reviewing_label_sweep_failed", extra={"kind": type(e).__name__},
            )
            removed = 0
        if removed:
            log.info("reviewing_label_sweep_done", extra={"removed": removed})
        _stop.wait(_LABEL_SWEEP_INTERVAL_S)


def _hand_back_unstarted(queue_url: str, receipt: str) -> None:
    """Make a message visible at once that this process will not work on."""
    try:
        _sqs_cleanup.change_message_visibility(
            QueueUrl=queue_url, ReceiptHandle=receipt, VisibilityTimeout=0,
        )
    except Exception as e:  # noqa: BLE001 - the queue's base visibility returns it later
        log.warning(
            "consumer_unstarted_hand_back_failed", extra={"kind": type(e).__name__},
        )


def _poll_once(spec: QueueSpec, queue_url: str, arn: str) -> int:
    """One receive → dispatch → delete cycle. Returns the number of
    messages handled (0 or 1). Never raises: receive errors back off,
    handler raises follow the spec's delete policy."""
    try:
        resp = _sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            AttributeNames=["All"],
        )
    except Exception as e:  # noqa: BLE001 — keep the loop alive; backoff logs the cause
        log.error(
            "consumer_receive_error",
            extra={"queue": spec.kind, "kind": type(e).__name__},
        )
        _stop.wait(_RECEIVE_ERROR_BACKOFF_S)
        return 0

    messages = resp.get("Messages", [])
    if not messages:
        return 0
    message = messages[0]
    receipt = message.get("ReceiptHandle", "")
    if _stop.is_set() and receipt:
        # The long poll outlived the order to stop. Another consumer takes it.
        _hand_back_unstarted(queue_url, receipt)
        return 0
    heartbeat = None
    active_review = None
    review = _durable_review(spec, message) if receipt else None
    if review is not None:
        active_review = _register_active_review_job(
            queue_url, receipt, str(message.get("MessageId", "")), review=review,
        )
        heartbeat = _start_review_visibility_heartbeat(
            queue_url, receipt, str(message.get("MessageId", "")),
            stop=active_review.lease_stop,
            visibility_lock=active_review.visibility_lock,
        )
    delete = True
    requeue = False
    scheduled_retry = False
    cancellation_token = review_job_cancellation.set(
        active_review.cancellation if active_review is not None else None,
    )
    # grug#2232: a GitHub retry backoff (up to 4 x 30s) must end when the
    # watchdog cancels this review, so it does not use up the grace the
    # publication needs before the watchdog restarts the whole pod.
    retry_abort_token = github_app_auth.retry_abort.set(
        active_review.cancellation.deadline if active_review is not None else None,
    )
    deadline_ctx = (
        llm_client._review_deadline(
            active_review.deadline_at - _REVIEW_PUBLISH_RESERVE_S,
        )
        if active_review is not None
        else contextlib.nullcontext()
    )
    try:
        with deadline_ctx:
            _job_counts.run(
                spec.handler, _esm_event(arn, message), review=active_review is not None,
            )
    except JobNotDue as e:
        # A deferred job arrived early. Hiding it for the remaining delay
        # spends this one receive; it is not a failure unless this is the
        # final SQS attempt before dead-lettering.
        delete = False
        _handle_job_not_due(spec, queue_url, receipt, message, e)
    except Exception as e:  # noqa: BLE001 — the rerun contract REQUIRES surviving a raise
        requeue = active_review is not None and active_review.cancellation.deadline.is_set()
        delete = spec.delete_on_error and not requeue
        receive_count = _receive_count(message)
        final_attempt = _is_final_attempt(queue_url, receive_count)
        scheduled_retry = isinstance(e, ElderRetryScheduled) and not final_attempt and not delete
        log.warning(
            "consumer_handler_raised",
            extra={
                "queue": spec.kind,
                "kind": type(e).__name__,
                # grug#891: the class alone left a GitHub 403 undiagnosable
                # for two days. The message is the diagnosis.
                "err": str(e)[:300],
                "message_id": message.get("MessageId", ""),
                "redrive": not delete,
                "receive_count": receive_count,
                "final_attempt": final_attempt,
            },
        )
        if final_attempt and not delete:
            # LAST delivery before SQS dead-letters this job. After this the
            # message leaves the queue silently and the PR is left with no
            # Elder verdict at all - indistinguishable from a clean review.
            # This is the only moment the job is still addressable.
            _announce_terminal_failure(spec, message, e)
    finally:
        review_job_cancellation.reset(cancellation_token)
        github_app_auth.retry_abort.reset(retry_abort_token)
        _stop_review_visibility_heartbeat(heartbeat)
        if active_review is not None:
            if requeue:
                # The review has already unwound and released its claim.
                _release_review_lease(active_review)
            elif scheduled_retry:
                _release_review_lease(active_review, visibility_timeout=_SCHEDULED_REVIEW_RETRY_S)
            _unregister_active_review_job(active_review.receipt)
    if delete and receipt:
        try:
            _sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
        except Exception as e:  # noqa: BLE001 — a failed delete just re-delivers; idempotent handlers
            log.warning(
                "consumer_delete_failed",
                extra={"queue": spec.kind, "kind": type(e).__name__},
            )
    return 1


def _handle_job_not_due(
    spec: QueueSpec, queue_url: str, receipt: str, message: dict,
    error: JobNotDue,
) -> None:
    """Hide a not-yet-due message until due, or announce terminal failure when
    this receive is already the final SQS attempt before dead-lettering."""
    receive_count = _receive_count(message)
    if _is_final_attempt(queue_url, receive_count):
        log.warning(
            "consumer_job_not_due_final_attempt",
            extra={
                "queue": spec.kind,
                "message_id": message.get("MessageId", ""),
                "receive_count": receive_count,
                "delay_s": int(error.delay_seconds),
            },
        )
        _announce_terminal_failure(spec, message, error)
        return
    _hide_until_due(spec, queue_url, receipt, message, error.delay_seconds)


def _hide_until_due(
    spec: QueueSpec, queue_url: str, receipt: str, message: dict,
    delay_seconds: float,
) -> None:
    """Make a not-yet-due message invisible until it is due. On failure the
    queue's base visibility timeout redelivers it early, which just repeats
    this check."""
    hide_s = max(1, min(_MAX_NOT_DUE_HIDE_S, math.ceil(delay_seconds)))
    try:
        _sqs.change_message_visibility(
            QueueUrl=queue_url, ReceiptHandle=receipt, VisibilityTimeout=hide_s,
        )
    except Exception as e:  # noqa: BLE001 - base visibility is the fallback
        log.warning(
            "consumer_not_due_hide_failed",
            extra={"queue": spec.kind, "kind": type(e).__name__, "err": str(e)[:200]},
        )
        return
    log.info(
        "consumer_job_not_due",
        extra={
            "queue": spec.kind,
            "message_id": message.get("MessageId", ""),
            "hide_s": hide_s,
            "receive_count": _receive_count(message),
        },
    )


def _receive_count(message: dict) -> int:
    """SQS delivery attempt number for this message, or 0 if absent."""
    try:
        return int(message.get("Attributes", {}).get("ApproximateReceiveCount", 0))
    except (TypeError, ValueError):
        return 0


@functools.lru_cache(maxsize=8)
def _max_receive_count(queue_url: str) -> int | None:
    """`maxReceiveCount` from the queue's OWN RedrivePolicy, cached per queue.

    grug#891: read from the deployed queue rather than duplicated as a
    constant here. A local copy silently drifts from the value SQS actually
    enforces, and the whole point of this path is to fire on the LAST attempt
    - one off by one and it either never fires or fires every time.

    None means "no redrive policy" (nothing will dead-letter), which callers
    must treat as "never the final attempt". A read that fails raises, so the
    cache keeps no answer and the next failure asks again.

    Bounded cache per Elder on grug#893. The key space is already bounded by
    configuration - one URL per QueueSpec, from a fixed env var, two today -
    so this cannot actually grow without limit. `lru_cache` is adopted because
    it is simpler than the hand-rolled dict-plus-lock it replaces, not because
    the leak was reachable."""
    attrs = _sqs.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["RedrivePolicy"],
    ).get("Attributes") or {}
    if "RedrivePolicy" not in attrs:
        return None
    return int(json.loads(attrs["RedrivePolicy"])["maxReceiveCount"])


def _is_final_attempt(queue_url: str, receive_count: int) -> bool:
    """True when SQS will dead-letter this message after the current failure."""
    try:
        limit = _max_receive_count(queue_url)
    except Exception as e:  # noqa: BLE001 - a failed read must not replace the job's own error
        log.warning(
            "consumer_redrive_policy_unavailable",
            extra={"kind": type(e).__name__, "err": str(e)[:200]},
        )
        return False
    return bool(limit) and receive_count >= int(limit or 0)


def _announce_terminal_failure(spec: QueueSpec, message: dict, error: Exception) -> None:
    """Mark the PR when a review job is about to dead-letter.

    grug#891: without this the job leaves the queue silently and the PR keeps
    whatever check state it had - usually none. An absent Elder check and an
    Elder that reviewed and found nothing are the same pixel, so #2511 merged
    with no verdict on the commit that landed and nothing surfaced it.

    No review landed, so this is a degraded exit like any other (grug#1212,
    ADR-0023): `failure` when the repo's Elder is blocking - a `neutral`
    required check would pass the merge with no verdict behind it - and
    `neutral` in WARN mode. A mode that cannot be read (the same outage
    that dead-lettered the job) fails closed."""
    try:
        try:
            job = decode_job(str(message.get("Body", "")))
        except InvalidJob:
            return
        if not _is_elder_review_job(job):
            return
        owner, _, repo_name = job.repo.partition("/")
        # local: avoids import cycle
        from rerun import (
            _complete_elder_check_open,
            _fetch_current_pr,
            elder_blocking_for,
        )
        from personas.code_reviewer.degraded_gate import (
            degraded_conclusion,
            lead_with_degraded_line,
        )

        install_id = job.install_id
        pr_number = job.pr_number
        head_sha = str(job.payload.get("requested_head_sha", "") or "")
        if not head_sha:
            pr = _fetch_current_pr(install_id, owner, repo_name, pr_number)
            head_sha = str((pr.get("head") or {}).get("sha") or "")
        blocking = elder_blocking_for(install_id, owner, repo_name, pr_number)
        _complete_elder_check_open(
            install_id=install_id,
            owner=owner,
            repo_name=repo_name,
            pr_number=pr_number,
            head_sha=head_sha,
            title="Elder could not review this diff",
            summary=lead_with_degraded_line(
                "Grug tried and failed. The review job exhausted its retries "
                f"and was dead-lettered, so **no Elder verdict exists for this "
                f"commit** - this check is not a pass.\n\n"
                f"Last error: `{type(error).__name__}: {str(error)[:200]}`\n\n"
                "Re-run Elder once the underlying cause is cleared.",
                "retries_exhausted",
            ),
            conclusion=degraded_conclusion(blocking),
        )
    except Exception as e:  # noqa: BLE001 - a failed announcement must not mask the original
        log.warning(
            "consumer_terminal_announce_failed",
            extra={"queue": spec.kind, "kind": type(e).__name__, "err": str(e)[:200]},
        )


def _consume(spec: QueueSpec) -> None:
    """Thread body: poll one queue until shutdown."""
    queue_url = os.environ[spec.url_env]
    arn = _queue_arn(queue_url)
    log.info("consumer_started", extra={"queue": spec.kind, "arn": arn})
    while not _stop.is_set():
        _poll_once(spec, queue_url, arn)
    log.info("consumer_stopped", extra={"queue": spec.kind})


def _consumer_threads(specs: list[QueueSpec]) -> list[threading.Thread]:
    """Build one poll thread per configured queue worker."""
    threads: list[threading.Thread] = []
    for spec in specs:
        for worker in range(spec.workers):
            suffix = f"-{worker + 1}" if spec.workers > 1 else ""
            threads.append(
                threading.Thread(
                    target=_consume,
                    args=(spec,),
                    name=f"consume-{spec.kind}{suffix}",
                )
            )
    return threads


def _fallback_rows_thread() -> threading.Thread | None:
    """The worker for fallback jobs stored as Postgres rows (#2260), or None
    while no switch is configured for that lane.

    It runs whatever the switch says, so a rollback to SQS leaves no row
    behind. Daemon and outside the watchdog list: this lane is a backstop, and
    its failure must not restart the pod that runs the reviews."""
    if not os.getenv("GRUG_FALLBACK_POSTGRES_ENABLED_SSM", ""):
        return None
    return threading.Thread(target=_fallback_rows_loop, name="fallback-rows", daemon=True)


def _fallback_rows_loop() -> None:
    from fallback_review import review_fallback_job
    from pg_fallback_worker import FallbackPgWorker

    worker = FallbackPgWorker(
        owner=f"{socket.gethostname()}:{os.getpid()}", handler=review_fallback_job,
    )
    log.info("consumer_fallback_rows_started")
    while not _stop.is_set():
        try:
            worker.run_forever(_stop)
        except Exception as e:  # noqa: BLE001 - say so, wait, and try again
            log.error(
                "consumer_fallback_rows_failed",
                extra={"kind": type(e).__name__},
                exc_info=True,
            )
            _stop.wait(_RECEIVE_ERROR_BACKOFF_S)


def _warm_trace_writer() -> None:
    """Open a ddtrace span on the MAIN thread at startup (#406).

    Observed: grug-consumer emits ZERO APM spans while grug-webhook (same image,
    same node-local agent) traces fine, and the pre-#405 consumer logged
    'ddtrace ... failed to start writer service' from a botocore SQS call on a
    poll thread. The spans that matter (per-message work) are created on those
    worker poll threads, where ddtrace's lazy writer-service start can fail and
    silently drop every span. Forcing one span on the MAIN thread before the
    poll threads spawn initializes the writer in the main-thread context as a
    mitigation. (This is belt-and-suspenders with #405's startup boto3 call,
    which is also main-thread; efficacy is confirmed by checking that
    grug-consumer spans actually appear in Datadog AFTER deploy - if they still
    don't, the cause is elsewhere and tracked separately, not assumed fixed.)

    Fail-safe: telemetry must NEVER break consumer startup, so warmup errors
    are swallowed - but at the RIGHT level. ddtrace genuinely absent is a
    no-op with one warning; ddtrace present but warmup raised (typically the
    writer-service start failure) -> warning (visible at the default level), so
    a regression to zero-spans is not itself silent."""
    from observability import get_tracing_backend

    try:
        get_tracing_backend().warmup("grug.consumer.startup")
    except Exception:  # noqa: BLE001 - telemetry is never worth crashing on
        log.warning("trace_writer_warmup_failed", exc_info=True)


# -inf, NOT 0.0: the rate-limit compares against time.monotonic() (seconds
# since boot, NOT epoch). On a freshly-booted pod monotonic() can be < the
# interval, so a 0.0 sentinel makes `now - 0.0 > INTERVAL` False and SILENTLY
# DROPS the first flush warning in the first 60s after start - exactly when
# startup trouble matters. -inf means the first real failure always warns.
_last_flush_warn = float("-inf")
_FLUSH_WARN_INTERVAL_S = 60.0


def _flush_traces() -> None:
    """Flush buffered APM spans from the MAIN thread (#412).

    The consumer's per-poll botocore SQS spans are created on the worker poll
    threads. In prod those weren't reaching Datadog while the main-thread
    startup span did - and a local repro under the same ddtrace (3.19.7) could
    NOT reproduce a generic worker-thread bug (worker spans flush fine there),
    so the prod cause is environmental, not a code bug in span creation.
    `tracer.flush()` on the MAIN thread (the path PROVEN to deliver - the
    startup span arrives) drains the shared span buffer each watchdog tick, so
    buffered worker-thread spans get delivered regardless of whatever stalls
    the long-running periodic writer in the threaded consumer.

    `tracer.flush()` is SYNCHRONOUS: when the trace agent is unreachable it
    blocks for the ddtrace agent timeout (measured ~1.5s; pinned via
    DD_TRACE_AGENT_TIMEOUT_SECONDS in the deploy), so it adds at most that to
    the watchdog's ~5s dead-thread detection cadence - bounded and tolerable.

    Fail-safe: telemetry must never break the consumer hot loop. ddtrace absent
    is a no-op with one warning; a real recurring flush failure means we are
    back in the zero-spans state #412 exists to kill, so surface it at WARNING -
    but rate-limited (this runs every ~5s) so a sustained agent outage logs
    ~once/min, not 12x/min and not never."""
    global _last_flush_warn
    try:
        _flush_tracer()
    except Exception:  # noqa: BLE001 - telemetry is never worth crashing on
        now = time.monotonic()
        if now - _last_flush_warn > _FLUSH_WARN_INTERVAL_S:
            log.warning("trace_flush_failed", exc_info=True)
            _last_flush_warn = now


def _flush_tracer() -> None:
    """Flush the global APM tracer once (the testable seam for #412).

    ddtrace absent is a no-op. Isolated from
    `_flush_traces` so a test can force a flush FAILURE deterministically by
    patching THIS function. Patching `ddtrace.tracer` (or its `.flush`)
    directly is order/version dependent and silently no-ops on some hosted
    runners - it passed locally and flaked red on CI, which is what this seam
    retires. grug-local: this is a webhook-service test seam, NOT a reusable /
    CI-workflow concern."""
    from observability import get_tracing_backend

    # #1208: with the switch off this is the no-op; a real flush with no agent
    # blocks ~2s per watchdog tick.
    get_tracing_backend().flush()


def _startup_check() -> None:
    """Fail FAST (non-zero exit) if a critical dependency is unreachable at
    startup. The consumer has no HTTP /readyz for the kubelet to gate on, so
    without this a pod with broken AWS credentials (the 2026-06-14 deleted-key
    incident) would start its poll threads, hit the receive-error backoff
    forever, and sit idle "Running" while its queues silently back up. A
    non-zero exit surfaces as a visible CrashLoopBackOff instead.

    Reuses the SAME dependency-health module the /readyz handlers use
    (`readiness.check_readiness`) so there is one definition of "is AWS
    reachable", not a second drifting copy. Imported lazily so the check picks
    up test monkeypatches and the module's boto3 client is built only when the
    consumer actually runs."""
    # Roles Anywhere boot proof (#389): credentials are the DEEPEST dep -
    # prove the cert path (or crash loud) before probing anything else.
    from aws_identity import prove_roles_anywhere_identity

    prove_roles_anywhere_identity()

    from readiness import check_readiness

    rep = check_readiness()
    # Independent fail-CLOSED guard, not just `rep.ready`: an empty/degenerate
    # report reads as healthy under all([])==True, which is exactly the
    # "false-healthy" the gate exists to refuse. Start ONLY on an explicit,
    # non-empty, every-dep-up report.
    if not rep.deps or not all(rep.deps.values()):
        log.error("consumer_startup_check_failed", extra={"deps": rep.deps})
        raise SystemExit(1)
    log.info("consumer_startup_check_passed", extra={"deps": rep.deps})

    # The analyzer sandbox is not a gate (the review still runs without
    # analyzers), but a kernel that cannot start it skips every analyzer, so
    # say so loudly once at startup (#1576). Logs ERROR when unavailable.
    from personas.code_reviewer.analyzer_sandbox import sandbox_state

    sandbox_state()


def main() -> None:
    # 2026-07-24 audit: this used to be a bare logging.basicConfig(), which
    # emits Python's default "LEVEL:logger:message" text - DD's log pipeline
    # can't parse a severity out of that format, so it defaulted EVERY line
    # (INFO included) to status:error. Verified live: 39097/39097 of
    # grug-consumer's 7-day log volume read as status:error before this fix.
    # observability.configure_logging() is the same JSON formatter
    # webhook/api/poller already use - it sets `level` from the real
    # record.levelname, which DD's pipeline does parse correctly.
    from observability import configure_logging

    configure_logging()

    # Initialize the ddtrace writer on the MAIN thread BEFORE any poll thread
    # creates a (worker-thread) span (#406) - otherwise all consumer APM spans
    # are silently dropped.
    _warm_trace_writer()

    # Gate startup on critical deps BEFORE spawning poll threads (#405).
    _startup_check()

    # Records that _stop was set by a SIGNAL (graceful shutdown), to tell a
    # deliberate stop apart from a thread death. _consume only ever returns
    # once _stop is set, so any non-alive thread while _stop is clear is a
    # death — but a SIGTERM landing in the same instant as a death would
    # otherwise let the loop exit with died=False. The post-loop ground-truth
    # check below uses this flag to refuse to mask a death.
    terminated_by_signal = threading.Event()

    def _terminate(signum: int, _frame: Any) -> None:
        log.info("consumer_terminating", extra={"signal": signum})
        terminated_by_signal.set()
        _stop.set()

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)

    threads = _consumer_threads(_specs())
    for t in threads:
        t.start()
    fallback_rows = _fallback_rows_thread()
    if fallback_rows is not None:
        fallback_rows.start()

    # Owned queue-depth telemetry (#379). Daemon + OUTSIDE the watchdog
    # list: a telemetry failure surfaces as the telemetry-health monitor's
    # No Data page, never as a pod restart that would interrupt review
    # message flow.
    threading.Thread(
        target=_telemetry_loop, name="queue-telemetry", daemon=True,
    ).start()
    # The `grug:reviewing` label sweep (grug#1270). Daemon + OUTSIDE the
    # watchdog list for the same reason as the telemetry thread: a stale
    # label is a cosmetic problem, a consumer that stops draining its
    # queue is not.
    threading.Thread(
        target=_label_sweep_loop, name="reviewing-label-sweep", daemon=True,
    ).start()
    # Memory figures for the log (#2232). Daemon and outside the watchdog list
    # for the same reason: a missing figure never restarts the pod.
    threading.Thread(
        target=memory_log.memory_log_loop, args=(_job_counts, _stop),
        name="memory-log", daemon=True,
    ).start()
    # Watchdog: there is no HTTP probe on this pod, so a consumer thread
    # that dies (missing env, ARN resolve failure, anything escaping
    # _consume) must take the PROCESS down — a half-dead consumer would
    # otherwise silently strand its queue. Exit nonzero → kubelet
    # restarts the pod (CrashLoopBackOff paces a persistent failure).
    died = False
    while not _stop.is_set():
        stuck_workers = _cancel_overdue_reviews()
        if stuck_workers:
            _drain_healthy_workers(threads, stuck_workers)
            try:
                try:
                    _close_expired_reviews_bounded(_expired_review_jobs())
                finally:
                    leases, claims = _release_inflight_reviews_bounded()
                    log.error(
                        "consumer_stuck_worker_restarting",
                        extra={
                            "stuck_workers": sorted(stuck_workers),
                            "leases_released": leases,
                            "claims_released": claims,
                        },
                    )
            finally:
                _hard_exit(1)
            return
        if not all(t.is_alive() for t in threads):
            died = True
            log.error(
                "consumer_thread_died",
                extra={"threads": [t.name for t in threads if not t.is_alive()]},
            )
            _stop.set()
            break
        # Deliver buffered worker-thread APM spans via the main thread (#412).
        _flush_traces()
        _stop.wait(5.0)
    # Ground-truth re-check: if _stop was set by anything OTHER than a signal
    # (i.e. not a graceful shutdown) and a thread is down, that's a death —
    # even if a concurrent SIGTERM raced the loop condition and skipped the
    # branch above. Never let a dead thread exit 0.
    if not terminated_by_signal.is_set() and not all(t.is_alive() for t in threads):
        died = True
    # One SHARED limit, not one per thread: SIGKILL at the end of the pod's
    # grace period would skip the claim sweep below (review findings on PR
    # #607). A rollout or a node drain lets the running reviews finish; handing
    # them back after 15s threw away up to 13 minutes of each on every deploy.
    _finish_held_work(
        threads if fallback_rows is None else [*threads, fallback_rows],
        _SHUTDOWN_DRAIN_S if terminated_by_signal.is_set() and not died
        else _SHUTDOWN_JOIN_S,
    )
    # Release every snapshot claim BEFORE returning its SQS receipt, so the
    # replacement worker that receives the message finds the claim free.
    try:
        leases, claims = _release_inflight_reviews_bounded()
        if leases or claims:
            log.info(
                "consumer_shutdown_released_work",
                extra={"leases": leases, "claims": claims},
            )
    finally:
        _exit_if_workers_remain(threads, died=died)
    if died:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
