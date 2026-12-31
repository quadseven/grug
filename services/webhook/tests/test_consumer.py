"""#368 — k8s SQS consumer: the long-poll loop that replaces the two
Lambda event-source mappings.

Covers the delivery-semantics seams (the handlers themselves are tested
in test_rerun.py / test_cave_fallback.py):
  - the ESM-shaped batch-of-1 event handed to the handlers
  - delete-on-success for both queues
  - a rerun handler raise leaves the message (visibility redrive → DLQ)
  - a cave-results raise still deletes (defensive; the handler contract
    is never-raise)
  - receive errors back off and never kill the loop
  - the queue table wiring (env var ↔ handler ↔ delete policy)
"""

from __future__ import annotations

import time
import signal
import contextlib
import json
import threading
import types
from dataclasses import replace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import consumer
import github_app_auth
import rerun
import rerun_queue
from adapters import install_store
from llm_client import LlmReviewResponse
from personas.code_reviewer import dispatch


def _spec(
    delete_on_error: bool, handler, *, kind: str = "test-queue",
) -> consumer.QueueSpec:
    return consumer.QueueSpec(
        kind=kind,
        url_env="TEST_QUEUE_URL",
        handler=handler,
        delete_on_error=delete_on_error,
    )


_MSG = {
    "MessageId": "m-1",
    "ReceiptHandle": "r-1",
    "Body": '{"k": "v"}',
    "Attributes": {"ApproximateReceiveCount": "1"},
}

_REVIEW_MSG = {
    **_MSG,
    "Body": rerun_queue.encode_review(
        install_id=11, repo="myorg/myrepo", pr_number=7,
        requested_head_sha="head-1", requested_snapshot_id="snap-1",
        settle_seconds=0,
    ).body,
}


def test_poll_dispatches_esm_shaped_event_and_deletes():
    handler = MagicMock()
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
    ):
        n = consumer._poll_once(
            _spec(False, handler), "https://q", "arn:aws:sqs:us-east-1:1:q.fifo"
        )
    assert n == 1
    event = handler.call_args.args[0]
    assert event["Records"][0]["eventSource"] == "aws:sqs"
    assert event["Records"][0]["eventSourceARN"] == "arn:aws:sqs:us-east-1:1:q.fifo"
    assert event["Records"][0]["body"] == '{"k": "v"}'
    assert event["Records"][0]["messageId"] == "m-1"
    mock_delete.assert_called_once_with(QueueUrl="https://q", ReceiptHandle="r-1")


def test_poll_handler_raise_leaves_message_for_redrive():
    """The rerun contract's consumer half: a raise must NOT delete, so the
    message reappears after the visibility timeout (like the Lambda ESM retry
    path). The DLQ threshold itself (maxReceiveCount=5) is queue config owned
    by infra/pulumi/__main__.py, not observable from a single poll - this
    test only pins the no-delete-on-raise behavior."""
    handler = MagicMock(side_effect=RuntimeError("re-run failed"))
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
    ):
        n = consumer._poll_once(_spec(False, handler), "https://q", "arn")
    assert n == 1  # handled (not crashed), just not deleted
    mock_delete.assert_not_called()


@pytest.mark.parametrize(
    "outcome,final,shorten",
    [
        ("scheduled", False, True),
        ("release_error", False, True),
        ("scheduled", True, False),
        ("claim_lost", False, False),
        ("implicit", False, False),
        ("publish_failed", False, False),
        ("exception", False, False),
    ],
)
def test_degraded_retry_visibility(monkeypatch, outcome, final, shorten):
    """Follow the real durable handler through claim and receipt cleanup."""
    from tests.test_elder_degraded_rerun import _durable, _job

    _, dispatch_review = _durable(monkeypatch, reason="partial_review", receive_count=1)
    if outcome == "implicit":
        dispatch_review.side_effect = None
        dispatch_review.return_value = {"result": "skipped", "degraded_reason": "partial_review"}
    elif outcome == "publish_failed":
        dispatch_review.side_effect = None
        dispatch_review.return_value = {"result": "publish_failed"}
    elif outcome == "exception":
        dispatch_review.side_effect = RuntimeError("re-run scheduled")
    if outcome == "claim_lost":
        install_store.release_review_claim.return_value = False
    message = {**_MSG, "Body": _job()}
    changes = []

    def visibility(**kwargs):
        assert kwargs["ReceiptHandle"] == message["ReceiptHandle"]
        job = consumer._ACTIVE_REVIEW_JOBS[message["ReceiptHandle"]]
        changes.append((kwargs["VisibilityTimeout"], job.lease_stop.is_set()))
        if len(changes) > 1 and outcome == "release_error":
            raise RuntimeError("visibility unavailable")

    with (
        patch.object(consumer._sqs, "receive_message", return_value={"Messages": [message]}),
        patch.object(consumer._sqs_cleanup, "change_message_visibility", side_effect=visibility),
        patch.object(consumer._sqs, "delete_message") as delete,
        patch.object(consumer, "_max_receive_count", return_value=1 if final else 5),
        patch.object(consumer, "_announce_terminal_failure") as announce,
    ):
        spec = _spec(False, rerun.handle_rerun_jobs, kind="rerun-jobs")
        assert consumer._poll_once(spec, "https://q", "arn") == 1
    dispatch_review.assert_called_once()
    install_store.release_review_claim.assert_called_once()
    assert changes == [(600, False)] + ([(30, True)] if shorten else [])
    delete.assert_not_called()
    assert announce.call_count == int(final)
    assert message["ReceiptHandle"] not in consumer._ACTIVE_REVIEW_JOBS


def test_poll_hot_review_renews_visibility_until_handler_finishes(monkeypatch):
    """Long Elder work owns a renewable SQS lease; other job kinds do not."""
    renewed = threading.Event()
    calls = 0

    def change_visibility(**kwargs):
        nonlocal calls
        calls += 1
        if calls >= 2:
            renewed.set()

    def handler(_event):
        assert renewed.wait(1.0)

    monkeypatch.setattr(consumer, "_REVIEW_VISIBILITY_HEARTBEAT_S", 0.01)
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_REVIEW_MSG]},
        ),
        patch.object(
            consumer._sqs_cleanup,
            "change_message_visibility",
            side_effect=change_visibility,
        ) as mock_change,
        patch.object(consumer._sqs, "delete_message") as mock_delete,
    ):
        n = consumer._poll_once(
            _spec(False, handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert n == 1
    assert mock_change.call_count >= 2
    assert mock_change.call_args_list[0].kwargs == {
        "QueueUrl": "https://q",
        "ReceiptHandle": "r-1",
        "VisibilityTimeout": consumer._REVIEW_VISIBILITY_TIMEOUT_S,
    }
    mock_delete.assert_called_once()


def test_poll_review_heartbeat_failure_uses_base_visibility_and_still_runs():
    """A transient IAM/SQS failure must not discard the queued review."""
    handler = MagicMock()
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_REVIEW_MSG]},
        ),
        patch.object(
            consumer._sqs_cleanup,
            "change_message_visibility",
            side_effect=RuntimeError("SQS unavailable"),
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
    ):
        n = consumer._poll_once(
            _spec(False, handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert n == 1
    handler.assert_called_once()
    mock_delete.assert_called_once()


def test_review_job_health_uses_an_absolute_wall_clock_deadline(monkeypatch):
    """A live handler thread must become unhealthy even while leases renew."""
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "120")
    job = consumer._register_active_review_job(
        "https://q", "receipt-1", "message-1", now=1_000.0,
    )
    try:
        assert consumer._expired_review_jobs(now=1_119.9) == []
        assert consumer._expired_review_jobs(now=1_120.0) == [job]
    finally:
        consumer._unregister_active_review_job("receipt-1")


def test_review_job_timeout_clamps_and_falls_back(monkeypatch):
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "10")
    assert consumer._review_job_timeout_s() == consumer._MIN_REVIEW_JOB_TIMEOUT_S

    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "10000")
    assert consumer._review_job_timeout_s() == consumer._MAX_REVIEW_JOB_TIMEOUT_S

    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "not-a-number")
    assert consumer._review_job_timeout_s() == consumer._DEFAULT_REVIEW_JOB_TIMEOUT_S

    for value in ("nan", "inf", "-inf"):
        monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", value)
        assert (
            consumer._review_job_timeout_s()
            == consumer._DEFAULT_REVIEW_JOB_TIMEOUT_S
        )


def test_shutdown_releases_review_claims_before_returning_sqs_leases(monkeypatch):
    """#2232: a message returned first was redelivered while the dying pod
    still held its claim, and a busy claim hides the message until it ends."""
    order: list[str] = []
    monkeypatch.setattr(
        consumer, "_release_active_review_leases",
        lambda: order.append("leases") or 2,
    )
    monkeypatch.setattr(
        consumer, "_release_active_review_claims",
        lambda: order.append("claims") or 2,
    )

    assert consumer._release_inflight_reviews() == (2, 2)
    assert order == ["claims", "leases"]


def test_shutdown_cleanup_claim_failure_is_reported_without_raising(
    monkeypatch, caplog,
):
    monkeypatch.setattr(consumer, "_release_active_review_leases", lambda: 2)
    monkeypatch.setattr(
        consumer,
        "_release_active_review_claims",
        MagicMock(side_effect=RuntimeError("database unavailable")),
    )

    assert consumer._release_inflight_reviews() == (2, 0)
    failures = [
        record for record in caplog.records
        if record.msg == "consumer_review_claim_release_failed"
    ]
    assert len(failures) == 1
    assert failures[0].kind == "RuntimeError"


def test_shutdown_cleanup_has_an_absolute_wait_budget(monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(consumer, "_REVIEW_CLEANUP_TIMEOUT_S", 0.01)
    monkeypatch.setattr(consumer, "_release_inflight_reviews", release.wait)

    try:
        assert consumer._release_inflight_reviews_bounded() == (0, 0)
    finally:
        release.set()
    assert any(
        record.msg == "consumer_review_cleanup_timed_out"
        for record in caplog.records
    )


def test_shutdown_cleanup_reports_unexpected_thread_failure(monkeypatch, caplog):
    monkeypatch.setattr(
        consumer,
        "_release_inflight_reviews",
        MagicMock(side_effect=RuntimeError("unexpected cleanup failure")),
    )

    assert consumer._release_inflight_reviews_bounded() == (0, 0)
    failures = [
        record for record in caplog.records
        if record.msg == "consumer_review_cleanup_failed"
    ]
    assert len(failures) == 1
    assert failures[0].kind == "RuntimeError"


def test_active_review_lease_release_stops_renewal_and_resets_visibility():
    job = consumer._register_active_review_job(
        "https://q", "receipt-2", "message-2", now=1_000.0,
    )
    try:
        with patch.object(
            consumer._sqs_cleanup, "change_message_visibility",
        ) as change:
            assert consumer._release_active_review_leases() == 1
        assert job.lease_stop.is_set()
        change.assert_called_once_with(
            QueueUrl="https://q", ReceiptHandle="receipt-2", VisibilityTimeout=0,
        )
    finally:
        consumer._unregister_active_review_job("receipt-2")


def test_stuck_visibility_lock_does_not_starve_later_receipts(
    monkeypatch, caplog,
):
    first = consumer._register_active_review_job(
        "https://q", "receipt-stuck", "message-stuck", now=1_000.0,
    )
    second = consumer._register_active_review_job(
        "https://q", "receipt-ready", "message-ready", now=1_000.0,
    )
    first.visibility_lock.acquire()
    monkeypatch.setattr(consumer, "_REVIEW_VISIBILITY_LOCK_TIMEOUT_S", 0.01)
    try:
        with patch.object(
            consumer._sqs_cleanup, "change_message_visibility",
        ) as change:
            assert consumer._release_active_review_leases() == 1
        change.assert_called_once_with(
            QueueUrl="https://q",
            ReceiptHandle="receipt-ready",
            VisibilityTimeout=0,
        )
        assert first.lease_stop.is_set()
        assert second.lease_stop.is_set()
        assert any(
            record.msg == "consumer_review_visibility_lock_timed_out"
            for record in caplog.records
        )
    finally:
        first.visibility_lock.release()
        consumer._unregister_active_review_job("receipt-stuck")
        consumer._unregister_active_review_job("receipt-ready")


def test_initial_visibility_extension_finishes_before_cleanup_reset(monkeypatch):
    job = consumer._register_active_review_job(
        "https://q", "receipt-starting", "message-starting", now=1_000.0,
    )
    initial_started = threading.Event()
    allow_initial_finish = threading.Event()
    reset_finished = threading.Event()
    order: list[str] = []

    def extend(*_args):
        initial_started.set()
        assert allow_initial_finish.wait(timeout=1.0)
        order.append("extend")
        return True

    def reset(**_kwargs):
        order.append("reset")
        reset_finished.set()

    monkeypatch.setattr(consumer, "_extend_review_visibility", extend)
    monkeypatch.setattr(
        consumer._sqs_cleanup, "change_message_visibility", reset,
    )
    starter = threading.Thread(
        target=consumer._start_review_visibility_heartbeat,
        args=("https://q", "receipt-starting", "message-starting"),
        kwargs={
            "stop": job.lease_stop,
            "visibility_lock": job.visibility_lock,
        },
    )
    releaser = threading.Thread(target=consumer._release_active_review_leases)
    releaser_started = False
    try:
        starter.start()
        assert initial_started.wait(timeout=1.0)
        releaser.start()
        releaser_started = True
        assert not reset_finished.wait(timeout=0.05)
        allow_initial_finish.set()
        starter.join(timeout=1.0)
        releaser.join(timeout=1.0)
        assert not starter.is_alive()
        assert not releaser.is_alive()
        assert order == ["extend", "reset"]
    finally:
        allow_initial_finish.set()
        job.lease_stop.set()
        if starter.is_alive():
            starter.join(timeout=1.0)
        if releaser_started and releaser.is_alive():
            releaser.join(timeout=1.0)
        consumer._unregister_active_review_job("receipt-starting")


def test_stopped_heartbeat_cannot_extend_after_visibility_reset_starts(
    monkeypatch,
):
    stop = threading.Event()
    locked = threading.Lock()
    locked.acquire()
    heartbeat_waiting = threading.Event()

    class SignalingLock:
        def __enter__(self):
            heartbeat_waiting.set()
            locked.acquire()

        def __exit__(self, *_args):
            locked.release()

    visibility_lock = SignalingLock()
    extend = MagicMock()
    monkeypatch.setattr(consumer, "_extend_review_visibility", extend)
    monkeypatch.setattr(consumer, "_REVIEW_VISIBILITY_HEARTBEAT_S", 0.0)
    heartbeat = threading.Thread(
        target=consumer._review_visibility_loop,
        args=("https://q", "receipt", "message", stop, visibility_lock),
    )
    heartbeat.start()

    assert heartbeat_waiting.wait(timeout=1.0)
    stop.set()
    locked.release()
    heartbeat.join(timeout=1.0)

    assert not heartbeat.is_alive()
    extend.assert_not_called()


def test_shutdown_hard_exits_when_a_worker_misses_the_join_budget(monkeypatch):
    """Returning from main cannot leave a wedged non-daemon worker alive."""
    exits: list[int] = []
    monkeypatch.setattr(consumer, "_hard_exit", exits.append)
    worker = MagicMock()
    worker.name = "consume-rerun-jobs-2"
    worker.is_alive.return_value = True

    consumer._exit_if_workers_remain([worker], died=False)

    assert exits == [0]


@pytest.fixture
def stopped():
    consumer._stop.set()
    yield
    consumer._stop.clear()


def test_a_stop_lets_the_running_work_finish(stopped, monkeypatch):
    """The wait ends when the last worker ends, long before its limit."""
    monkeypatch.setattr(consumer, "_cancel_overdue_reviews", set)
    finished = threading.Event()
    release = threading.Event()

    def work():
        release.wait(5)
        finished.set()

    worker = threading.Thread(target=work)
    worker.start()
    threading.Timer(0.2, release.set).start()
    consumer._finish_held_work([worker], 5.0)
    assert finished.is_set() and not worker.is_alive()


@pytest.mark.parametrize(("limit", "stuck"), [(0.1, set()), (60.0, {"w"})])
def test_the_wait_ends_at_its_limit_or_at_a_stuck_review(stopped, monkeypatch, limit, stuck):
    monkeypatch.setattr(consumer, "_cancel_overdue_reviews", lambda: stuck)
    release = threading.Event()
    worker = threading.Thread(target=release.wait, args=(10,))
    worker.start()
    try:
        started = time.monotonic()
        consumer._finish_held_work([worker], limit)
        assert worker.is_alive() and time.monotonic() - started < 5
    finally:
        release.set()
        worker.join(timeout=5)


@pytest.mark.parametrize("by_signal", [True, False])
def test_only_an_ordered_stop_gets_the_long_wait(monkeypatch, by_signal):
    handlers: dict[int, object] = {}
    worker = MagicMock()
    worker.is_alive.return_value = by_signal
    worker.start.side_effect = lambda: by_signal and handlers[signal.SIGTERM](15, None)
    limits: list[float] = []
    for name, value in {
        "_warm_trace_writer": lambda: None, "_startup_check": lambda: None,
        "_specs": list, "_consumer_threads": lambda _specs: [worker],
        "_cancel_overdue_reviews": set,
        "_telemetry_loop": lambda: None, "_label_sweep_loop": lambda: None,
        "_release_inflight_reviews_bounded": lambda: (0, 0),
        "_exit_if_workers_remain": lambda _threads, *, died: None,
        "_finish_held_work": lambda _threads, limit: limits.append(limit),
    }.items():
        monkeypatch.setattr(consumer, name, value)
    monkeypatch.setattr(consumer.signal, "signal", handlers.__setitem__)
    consumer._stop.clear()
    try:
        with contextlib.nullcontext() if by_signal else pytest.raises(SystemExit):
            consumer.main()
    finally:
        consumer._stop.clear()
    assert limits == [consumer._SHUTDOWN_DRAIN_S if by_signal else consumer._SHUTDOWN_JOIN_S]


def test_a_message_that_arrives_after_the_stop_is_handed_back_unstarted(stopped):
    handler = MagicMock()
    with (
        patch.object(consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}),
        patch.object(consumer._sqs, "delete_message") as delete,
        patch.object(consumer._sqs_cleanup, "change_message_visibility") as visible,
    ):
        assert consumer._poll_once(_spec(False, handler), "https://q", "arn") == 0
    handler.assert_not_called()
    delete.assert_not_called()
    visible.assert_called_once_with(
        QueueUrl="https://q", ReceiptHandle=_MSG["ReceiptHandle"], VisibilityTimeout=0,
    )


def test_poll_handler_raise_still_deletes_when_policy_says_so():
    """cave-results defensive path: the handler never raises by contract,
    but if it ever does, retrying a poison result message buys nothing —
    delete it."""
    handler = MagicMock(side_effect=RuntimeError("unexpected"))
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
    ):
        consumer._poll_once(_spec(True, handler), "https://q", "arn")
    mock_delete.assert_called_once()


def test_poll_empty_receive_returns_zero():
    with patch.object(consumer._sqs, "receive_message", return_value={}):
        assert consumer._poll_once(_spec(False, MagicMock()), "https://q", "arn") == 0


def test_poll_receive_error_backs_off_and_survives(monkeypatch):
    """An IAM gap / bad URL must log + back off, never crash the thread."""
    monkeypatch.setattr(consumer, "_RECEIVE_ERROR_BACKOFF_S", 0.01)
    with patch.object(
        consumer._sqs, "receive_message", side_effect=RuntimeError("403")
    ):
        assert consumer._poll_once(_spec(False, MagicMock()), "https://q", "arn") == 0


def test_specs_wire_queues_to_handlers_and_policies():
    """The queue table IS the delivery contract: rerun redrives on error,
    cave-results does not."""
    import cave_fallback
    import rerun

    specs = {s.kind: s for s in consumer._specs()}
    assert specs["rerun-jobs"].url_env == "GRUG_RERUN_QUEUE_URL"
    assert specs["rerun-jobs"].handler is rerun.handle_rerun_jobs
    assert specs["rerun-jobs"].delete_on_error is False
    assert specs["rerun-jobs"].workers == consumer._DEFAULT_RERUN_WORKERS
    assert specs["cave-results"].url_env == "GRUG_CAVE_RESULTS_QUEUE_URL"
    assert specs["cave-results"].handler is cave_fallback.handle_fallback_result
    assert specs["cave-results"].delete_on_error is True
    assert specs["cave-results"].workers == 1


def test_rerun_worker_count_is_configurable_and_bounded(monkeypatch):
    monkeypatch.setenv("GRUG_RERUN_WORKERS", "7")
    assert consumer._rerun_workers() == 7
    monkeypatch.setenv("GRUG_RERUN_WORKERS", "999")
    assert consumer._rerun_workers() == consumer._MAX_RERUN_WORKERS
    monkeypatch.setenv("GRUG_RERUN_WORKERS", "0")
    assert consumer._rerun_workers() == 1
    monkeypatch.setenv("GRUG_RERUN_WORKERS", "invalid")
    assert consumer._rerun_workers() == consumer._DEFAULT_RERUN_WORKERS


def test_consumer_threads_expand_only_configured_queue_workers():
    rerun = _spec(False, lambda event: None, kind="rerun-jobs")
    rerun = consumer.QueueSpec(
        kind=rerun.kind,
        url_env=rerun.url_env,
        handler=rerun.handler,
        delete_on_error=rerun.delete_on_error,
        workers=3,
    )
    cave = _spec(True, lambda event: None, kind="cave-results")

    threads = consumer._consumer_threads([rerun, cave])

    assert [thread.name for thread in threads] == [
        "consume-rerun-jobs-1",
        "consume-rerun-jobs-2",
        "consume-rerun-jobs-3",
        "consume-cave-results",
    ]


def test_failed_delete_is_swallowed():
    """A delete failure re-delivers later; handlers are idempotent — the
    loop must not crash."""
    handler = MagicMock()
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message", side_effect=RuntimeError("gone")),
    ):
        assert consumer._poll_once(_spec(False, handler), "https://q", "arn") == 1


# --- startup dependency self-check (#405) -----------------------------------
# The consumer has no HTTP /readyz, so it must FAIL FAST at startup if its
# critical deps (SSM/KMS + Postgres) are unreachable - a broken AWS key would
# otherwise let the poll loop back off forever and leave the pod idle "Running".


def test_startup_check_exits_nonzero_when_deps_unreachable(monkeypatch):
    import readiness
    monkeypatch.setattr(
        readiness, "check_readiness",
        lambda: readiness.ReadinessReport(ready=False, deps={"ssm_auth": False, "postgres": True}),
    )
    with pytest.raises(SystemExit) as exc:
        consumer._startup_check()
    assert exc.value.code == 1


def test_startup_check_passes_when_deps_reachable(monkeypatch):
    import readiness
    monkeypatch.setattr(
        readiness, "check_readiness",
        lambda: readiness.ReadinessReport(ready=True, deps={"ssm_auth": True, "postgres": True}),
    )
    consumer._startup_check()  # must not raise


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_main_exits_nonzero_when_a_poll_thread_dies(monkeypatch):
    """Acceptance #1: a poll thread that dies mid-run takes the PROCESS down
    (non-zero exit -> kubelet restart), never a silent idle 'Running' pod.
    Exercises main()'s watchdog with a _consume that raises immediately."""
    import time

    consumer._stop.clear()
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_specs", lambda: [_spec(True, lambda e: None)])

    def _boom(_spec_arg):
        raise RuntimeError("poll thread died")

    monkeypatch.setattr(consumer, "_consume", _boom)
    # Don't burn the real 5s between watchdog checks; keep the loop tight.
    monkeypatch.setattr(consumer._stop, "wait", lambda _t=None: time.sleep(0.02) or False)

    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 1
    finally:
        consumer._stop.clear()


def test_main_configures_json_logging_so_extra_fields_reach_datadog(monkeypatch):
    """grug#770 acceptance: grug-consumer must emit structured JSON so every
    `extra={...}` field (`kind`, `err`, `message_id`, `redrive`) survives to
    Datadog. The DLQ runbook tells the operator to read those fields; under
    the old plain-text basicConfig they were silently dropped, and the
    incident's 422 was undiagnosable from Logs. Pins #747: main() installs
    the shared JsonFormatter before anything else runs."""
    import logging

    from observability import JsonFormatter

    consumer._stop.clear()
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)

    def _stop_here() -> None:
        raise SystemExit(3)

    monkeypatch.setattr(consumer, "_startup_check", _stop_here)
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 3
        formatters = [h.formatter for h in root.handlers]
        formatter = next(
            (f for f in formatters if isinstance(f, JsonFormatter)), None,
        )
        assert formatter is not None, formatters
        record = logging.LogRecord(
            "grug-consumer.consumer", logging.WARNING, __file__, 1,
            "consumer_handler_raised", None, None,
        )
        record.kind = "RuntimeError"
        record.err = "Elder review publication failed"
        record.message_id = "m-1"
        record.redrive = True
        payload = json.loads(formatter.format(record))
        assert payload["msg"] == "consumer_handler_raised"
        assert payload["level"] == "warning"
        assert payload["kind"] == "RuntimeError"
        assert payload["err"] == "Elder review publication failed"
        assert payload["message_id"] == "m-1"
        assert payload["redrive"] is True
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)
        consumer._stop.clear()


class _ConcurrentReviewWatchdog:
    """Three review deliveries with one late result and two healthy peers."""

    def __init__(self):
        self.clock = [100.0]
        self.entered = {number: threading.Event() for number in (1, 2, 3)}
        self.finish_peers = threading.Event()
        self.requeued = threading.Event()
        self.peers_deleted = threading.Event()
        self.released = []
        self.completed = []
        self.deleted = []
        self.visibility_resets = []
        self.verdicts = []
        self.checks = []
        self.signal_handlers = {}
        self.worker_messages = iter(range(1, 4))

    def receive(self, **_):
        number = next(self.worker_messages, None)
        if number is None:
            consumer._stop.wait(0.01)
            return {}
        if number != 1:
            assert self.entered[1].wait(5)
            self.clock[0] = 110.0
        body = rerun_queue.encode_review(
            install_id=11, repo="example-org/example-repo", pr_number=number,
            requested_head_sha=f"head-{number}", requested_snapshot_id=f"snapshot-{number}",
            settle_seconds=0,
        ).body
        return {"Messages": [{
            **_MSG, "Body": body, "MessageId": str(number),
            "ReceiptHandle": f"receipt-{number}",
        }]}

    def reset_visibility(self, *, ReceiptHandle, VisibilityTimeout, **_):
        if VisibilityTimeout == 0:
            self.visibility_resets.append((ReceiptHandle, list(self.released)))
            self.requeued.set()

    def delete(self, *, ReceiptHandle, **_):
        self.deleted.append(ReceiptHandle)
        if len(self.deleted) == 2:
            self.peers_deleted.set()

    def review_diff(self, evidence, *, cancel_event, **_):
        number = int(evidence.pr_context["pr_number"])
        self.entered[number].set()
        if number == 1:
            # A model may return a normal result after cancellation; it must
            # still be discarded before a stale verdict is published.
            assert cancel_event.wait(5)
        else:
            self.finish_peers.wait(5)
        return LlmReviewResponse(kind="reviewed")

    def advance_watchdog(self):
        if self.clock[0] < 160.0:
            assert all(event.wait(5) for event in self.entered.values())
            self.clock[0] = 160.0
            return
        assert self.requeued.wait(5)
        self.finish_peers.set()
        assert self.peers_deleted.wait(5)
        self.signal_handlers[consumer.signal.SIGTERM](consumer.signal.SIGTERM, None)


def test_watchdog_requeues_only_the_overdue_review(monkeypatch):
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    scenario = _ConcurrentReviewWatchdog()

    def fetch_pr(_install, _owner, _repo, number):
        return {
            "number": number, "state": "open",
            "head": {"sha": f"head-{number}"},
            "base": {"sha": "base", "repo": {"id": 22}},
        }

    def not_found(url, **_):
        request = httpx.Request("GET", url)
        if url.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": []}, request=request)
        return httpx.Response(404, request=request)

    spec = replace(consumer._specs()[0], workers=3)
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "60")
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: scenario.clock[0]))
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(consumer, "_label_sweep_loop", lambda: None)
    monkeypatch.setattr(consumer._sqs, "receive_message", scenario.receive)
    monkeypatch.setattr(consumer._sqs, "delete_message", scenario.delete)
    monkeypatch.setattr(consumer._sqs_cleanup, "change_message_visibility", scenario.reset_visibility)
    monkeypatch.setattr(consumer, "_is_final_attempt", lambda *_: False)
    monkeypatch.setattr(rerun, "_fetch_current_pr", fetch_pr)
    monkeypatch.setattr(rerun, "_fetch_pr_if_changed", lambda *a: (fetch_pr(*a[:4]), ""))
    monkeypatch.setattr(rerun, "get_repo_config", lambda *_: {})
    monkeypatch.setattr(github_app_auth, "_app_id", lambda: "1")
    monkeypatch.setattr(github_app_auth, "get_install_token", lambda *a, **kw: "test")
    monkeypatch.setattr(install_store, "acquire_review_claim", lambda **_: "acquired")
    monkeypatch.setattr(
        install_store, "release_review_claim",
        lambda **kw: scenario.released.append(kw["pr_number"]) or True,
    )
    monkeypatch.setattr(
        install_store, "complete_review_claim",
        lambda **kw: scenario.completed.append(kw["pr_number"]) or True,
    )
    monkeypatch.setattr(dispatch.carry_forward, "list_threads", lambda *a, **kw: [])
    monkeypatch.setattr(dispatch, "_fetch_current_review_snapshot", lambda *args: (
        "", f"head-{args[3]}", "open", False,
    ))
    monkeypatch.setattr(dispatch, "fetch_pr_diff", lambda *a, **kw: (
        "diff --git a/src/code.py b/src/code.py\n--- a/src/code.py\n"
        "+++ b/src/code.py\n@@ -1 +1 @@\n-old\n+new\n"
    ))
    monkeypatch.setattr(dispatch, "review_diff", scenario.review_diff)
    monkeypatch.setattr(dispatch, "post_check_run", lambda *args, **_: scenario.checks.append(args[3]) or {})
    monkeypatch.setattr(dispatch, "post_review", lambda *a, **kw: scenario.verdicts.append((
        kw["pull_number"], kw["result"].event,
    )) or {})
    monkeypatch.setattr(httpx, "get", not_found)
    monkeypatch.setattr(httpx, "post", not_found)
    monkeypatch.setattr(consumer.signal, "signal", scenario.signal_handlers.__setitem__)
    monkeypatch.setattr(consumer, "_hard_exit", lambda code: pytest.fail(f"consumer restarted ({code})"))
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))

    monkeypatch.setattr(consumer, "_flush_traces", scenario.advance_watchdog)
    try:
        consumer.main()
    finally:
        consumer._stop.set()
        scenario.finish_peers.set()
        for worker in workers:
            worker.join(timeout=5)

    assert scenario.visibility_resets == [("receipt-1", [1])]
    assert scenario.released == [1]
    assert sorted(scenario.completed) == [2, 3]
    assert sorted(scenario.deleted) == ["receipt-2", "receipt-3"]
    assert sorted((check.head_sha, check.status) for check in scenario.checks) == [
        ("head-2", "completed"), ("head-3", "completed"),
    ]
    assert sorted(scenario.verdicts) == [(2, "APPROVE"), (3, "APPROVE")]


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_watchdog_hard_exits_for_an_uncancellable_review(monkeypatch, cleanup_fails):
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    entered = threading.Event()
    unblock = threading.Event()
    clock = [100.0]
    calls = []

    def stuck_handler(_event):
        entered.set()
        unblock.wait(5)

    spec = _spec(False, stuck_handler, kind="rerun-jobs")
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "60")
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer._sqs, "receive_message", lambda **_: {"Messages": [_REVIEW_MSG]})
    monkeypatch.setattr(consumer._sqs, "delete_message", MagicMock())
    monkeypatch.setattr(consumer._sqs_cleanup, "change_message_visibility", MagicMock())
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(consumer, "_label_sweep_loop", lambda: None)
    monkeypatch.setattr(consumer.signal, "signal", lambda *_: None)
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))

    def advance_watchdog():
        if clock[0] < 160.0:
            assert entered.wait(5)
            clock[0] = 160.0
        else:
            calls.append("grace")
            # Past the 60s deadline at 160 and the 180s grace (#2232).
            clock[0] = 345.0

    def cleanup():
        calls.append("release")
        if cleanup_fails:
            raise RuntimeError("cleanup failed")
        return 1, 1

    def hard_exit(code: int) -> None:
        calls.append(("exit", code))
        raise SystemExit(code)

    monkeypatch.setattr(consumer, "_flush_traces", advance_watchdog)
    monkeypatch.setattr(
        rerun, "close_timed_out_elder_check", lambda _job: calls.append("close"),
    )
    monkeypatch.setattr(consumer, "_release_inflight_reviews_bounded", cleanup)
    monkeypatch.setattr(consumer, "_hard_exit", hard_exit)
    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 1
        assert calls == ["grace", "close", "release", ("exit", 1)]
    finally:
        consumer._stop.set()
        unblock.set()
        for worker in workers:
            worker.join(timeout=5)


def test_a_review_that_ends_inside_the_grace_does_not_restart_the_pod(monkeypatch):
    """#2232: a review that finishes 60s after its deadline (it was already
    publishing, and publication took up to 144s live) keeps the process. Its
    message is deleted once and the same worker takes the next message."""
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    entered = threading.Event()
    finish = threading.Event()
    polled_again = threading.Event()
    clock = [100.0]
    deleted: list[str] = []
    signal_handlers: dict = {}
    messages = iter([_REVIEW_MSG])

    def receive(**_kwargs):
        message = next(messages, None)
        if message is not None:
            return {"Messages": [message]}
        polled_again.set()
        consumer._stop.wait(0.01)
        return {}

    def handler(_event):
        entered.set()
        assert finish.wait(5)

    spec = _spec(False, handler, kind="rerun-jobs")
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "60")
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer._sqs, "receive_message", receive)
    monkeypatch.setattr(
        consumer._sqs, "delete_message", lambda **kw: deleted.append(kw["ReceiptHandle"]),
    )
    monkeypatch.setattr(consumer._sqs_cleanup, "change_message_visibility", MagicMock())
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(consumer, "_label_sweep_loop", lambda: None)
    monkeypatch.setattr(consumer.signal, "signal", signal_handlers.__setitem__)
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(consumer, "_hard_exit", lambda code: pytest.fail(f"restarted ({code})"))
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))

    def advance_watchdog():
        if clock[0] < 160.0:
            assert entered.wait(5)
            clock[0] = 160.0  # the 60s deadline: the watchdog asks for a cancel
        elif clock[0] < 220.0:
            clock[0] = 220.0  # 60s later the review is still publishing
        else:
            finish.set()
            assert polled_again.wait(5)
            signal_handlers[consumer.signal.SIGTERM](consumer.signal.SIGTERM, None)

    monkeypatch.setattr(consumer, "_flush_traces", advance_watchdog)
    try:
        consumer.main()
    finally:
        consumer._stop.set()
        finish.set()
        for worker in workers:
            worker.join(timeout=5)
    assert deleted == [_REVIEW_MSG["ReceiptHandle"]]


def test_the_stuck_check_limit_outlasts_the_longest_review():
    """#2232: the reconciler closes an Elder check and queues a second review
    once the check is older than its limit, so the limit must cover the
    deadline cap, the grace and everything the watchdog does before the exit.
    The grace (180s) is the longest publication seen live, 144s, with room."""
    import review_timing

    watchdog_ticks = 2 * 5.0  # main() waits 5s between looks; two may pass
    exit_steps = (
        watchdog_ticks + consumer._SIBLING_DRAIN_TIMEOUT_S
        + consumer._REVIEW_TIMEOUT_PUBLISH_BUDGET_S + consumer._REVIEW_CLEANUP_TIMEOUT_S
    )
    assert review_timing.REVIEW_EXIT_BUDGET_S >= exit_steps
    longest = consumer._MAX_REVIEW_JOB_TIMEOUT_S + consumer._REVIEW_CANCEL_GRACE_S + exit_steps
    life_min = review_timing.ELDER_STUCK_MINUTES - review_timing.ELDER_QUEUE_WAIT_MINUTES
    pair = (consumer._REVIEW_CANCEL_GRACE_S, life_min)
    assert pair == (180.0, 19), (
        "the 180s grace (REVIEW_CANCEL_GRACE_S) and the 19 minutes a review may "
        "live inside ELDER_STUCK_MINUTES belong together (#2232): change both or neither"
    )
    assert life_min * 60 >= longest


def test_release_active_review_leases_backs_off_only_stuck_jobs():
    """Contract: stuck jobs release with a 60s SQS redelivery backoff while
    unfinished healthy jobs stay at VisibilityTimeout=0 for immediate retry."""
    stuck_job = consumer._register_active_review_job(
        "https://q", "receipt-stuck-backoff", "message-stuck-backoff", now=1_000.0,
    )
    healthy_job = consumer._register_active_review_job(
        "https://q", "receipt-healthy-zero", "message-healthy-zero", now=1_000.0,
    )
    stuck_job.stuck = True
    seen: dict[str, int] = {}

    def record_visibility(**kwargs):
        seen[kwargs["ReceiptHandle"]] = kwargs["VisibilityTimeout"]

    try:
        with patch.object(
            consumer._sqs_cleanup,
            "change_message_visibility",
            side_effect=record_visibility,
        ):
            assert consumer._release_active_review_leases() == 2
        assert stuck_job.lease_stop.is_set()
        assert healthy_job.lease_stop.is_set()
        assert seen == {
            "receipt-stuck-backoff": 60,
            "receipt-healthy-zero": 0,
        }
    finally:
        consumer._unregister_active_review_job("receipt-stuck-backoff")
        consumer._unregister_active_review_job("receipt-healthy-zero")


def test_watchdog_drains_healthy_sibling_before_hard_exit(monkeypatch):
    """Contract: when one worker ignores cancellation past cancel_by, the
    watchdog stops polling, drains healthy siblings so they delete their SQS
    receipts, backs off only the stuck receipt by 60s, then hard-exits 1."""
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    stuck_entered = threading.Event()
    allow_sibling_receive = threading.Event()
    sibling_entered = threading.Event()
    allow_sibling_finish = threading.Event()
    unblock_stuck = threading.Event()
    clock = [100.0]
    deleted: list[str] = []
    visibility_changes: list[tuple[str, int]] = []
    receive_lock = threading.Lock()
    receive_idx = [0]

    stuck_msg = {**_REVIEW_MSG, "MessageId": "m-stuck", "ReceiptHandle": "r-stuck"}
    sibling_msg = {**_REVIEW_MSG, "MessageId": "m-sibling", "ReceiptHandle": "r-sibling"}

    def receive(**_kwargs):
        with receive_lock:
            idx = receive_idx[0]
            receive_idx[0] += 1
        if idx == 0:
            return {"Messages": [stuck_msg]}
        if idx == 1:
            assert allow_sibling_receive.wait(5)
            return {"Messages": [sibling_msg]}
        consumer._stop.wait(0.05)
        return {"Messages": []}

    def handler(event):
        if event["Records"][0]["messageId"] == "m-stuck":
            stuck_entered.set()
            unblock_stuck.wait(5)
        else:
            sibling_entered.set()
            allow_sibling_finish.wait(5)

    spec = replace(_spec(False, handler, kind="rerun-jobs"), workers=2)
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "60")
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer._sqs, "receive_message", receive)
    monkeypatch.setattr(
        consumer._sqs,
        "delete_message",
        lambda **kw: deleted.append(kw["ReceiptHandle"]),
    )
    def record_release(**kw):
        if kw["VisibilityTimeout"] != consumer._REVIEW_VISIBILITY_TIMEOUT_S:
            visibility_changes.append(
                (kw["ReceiptHandle"], kw["VisibilityTimeout"]),
            )

    monkeypatch.setattr(
        consumer._sqs_cleanup,
        "change_message_visibility",
        record_release,
    )
    monkeypatch.setattr(consumer, "_release_active_review_claims", lambda: 0)
    monkeypatch.setattr(consumer, "_clear_active_board_notes", lambda: 0)
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(consumer, "_label_sweep_loop", lambda: None)
    monkeypatch.setattr(consumer.signal, "signal", lambda *_: None)
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))

    real_drain = consumer._drain_healthy_workers

    def drain_and_finish_sibling(threads, stuck_workers):
        assert consumer._stop.is_set()
        allow_sibling_finish.set()
        real_drain(threads, stuck_workers)

    def advance_watchdog():
        if clock[0] < 160.0:
            assert stuck_entered.wait(5)
            clock[0] = 160.0
        else:
            # The sibling starts late in the 180s grace (#2232), so it is
            # inside its own 60s deadline when the grace ends at 340.
            clock[0] = 330.0
            allow_sibling_receive.set()
            assert sibling_entered.wait(5)
            clock[0] = 345.0

    def hard_exit(code: int) -> None:
        assert deleted == ["r-sibling"]
        raise SystemExit(code)

    monkeypatch.setattr(consumer, "_drain_healthy_workers", drain_and_finish_sibling)
    monkeypatch.setattr(consumer, "_flush_traces", advance_watchdog)
    monkeypatch.setattr(consumer, "_hard_exit", hard_exit)
    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 1
        assert deleted == ["r-sibling"]
        assert visibility_changes == [("r-stuck", 60)]
    finally:
        consumer._stop.set()
        allow_sibling_receive.set()
        allow_sibling_finish.set()
        unblock_stuck.set()
        for worker in workers:
            worker.join(timeout=5)


def test_watchdog_caps_sibling_drain_and_hard_exits(monkeypatch):
    """Contract: when a healthy sibling outlives _SIBLING_DRAIN_TIMEOUT_S, the
    watchdog still proceeds to release leases (60s for stuck, 0s for unfinished
    healthy) and calls _hard_exit(1) before the 900s lease ceiling."""
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    monkeypatch.setattr(consumer, "_SIBLING_DRAIN_TIMEOUT_S", 0.05)
    stuck_entered = threading.Event()
    allow_sibling_receive = threading.Event()
    sibling_entered = threading.Event()
    unblock_workers = threading.Event()
    clock = [100.0]
    deleted: list[str] = []
    visibility_changes: dict[str, int] = {}
    receive_lock = threading.Lock()
    receive_idx = [0]

    stuck_msg = {**_REVIEW_MSG, "MessageId": "m-stuck", "ReceiptHandle": "r-stuck"}
    sibling_msg = {**_REVIEW_MSG, "MessageId": "m-sibling", "ReceiptHandle": "r-sibling"}

    def receive(**_kwargs):
        with receive_lock:
            idx = receive_idx[0]
            receive_idx[0] += 1
        if idx == 0:
            return {"Messages": [stuck_msg]}
        if idx == 1:
            assert allow_sibling_receive.wait(5)
            return {"Messages": [sibling_msg]}
        consumer._stop.wait(0.05)
        return {"Messages": []}

    def handler(event):
        if event["Records"][0]["messageId"] == "m-stuck":
            stuck_entered.set()
        else:
            sibling_entered.set()
        unblock_workers.wait(5)

    spec = replace(_spec(False, handler, kind="rerun-jobs"), workers=2)
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "60")
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer._sqs, "receive_message", receive)
    monkeypatch.setattr(
        consumer._sqs,
        "delete_message",
        lambda **kw: deleted.append(kw["ReceiptHandle"]),
    )
    monkeypatch.setattr(
        consumer._sqs_cleanup,
        "change_message_visibility",
        lambda **kw: visibility_changes.__setitem__(
            kw["ReceiptHandle"], kw["VisibilityTimeout"],
        ),
    )
    monkeypatch.setattr(consumer, "_release_active_review_claims", lambda: 0)
    monkeypatch.setattr(consumer, "_clear_active_board_notes", lambda: 0)
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(consumer, "_label_sweep_loop", lambda: None)
    monkeypatch.setattr(consumer.signal, "signal", lambda *_: None)
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))

    def advance_watchdog():
        if clock[0] < 160.0:
            assert stuck_entered.wait(5)
            clock[0] = 160.0
        else:
            # The sibling starts late in the 180s grace (#2232), so it is
            # inside its own 60s deadline when the grace ends at 340.
            clock[0] = 330.0
            allow_sibling_receive.set()
            assert sibling_entered.wait(5)
            clock[0] = 345.0

    def hard_exit(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr(consumer, "_flush_traces", advance_watchdog)
    monkeypatch.setattr(consumer, "_hard_exit", hard_exit)
    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 1
        assert deleted == []
        assert visibility_changes == {"r-stuck": 60, "r-sibling": 0}
    finally:
        consumer._stop.set()
        allow_sibling_receive.set()
        unblock_workers.set()
        for worker in workers:
            worker.join(timeout=5)


def test_shutdown_checks_stuck_workers_when_cleanup_raises(monkeypatch):
    consumer._stop.set()
    worker = MagicMock()
    worker.is_alive.return_value = True
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _specs: [worker])
    monkeypatch.setattr(consumer, "_specs", lambda: [])
    monkeypatch.setattr(consumer, "_SHUTDOWN_JOIN_S", 0.01)
    monkeypatch.setattr(consumer.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        consumer,
        "_release_inflight_reviews_bounded",
        MagicMock(side_effect=RuntimeError("cleanup failed")),
    )
    checked: list[tuple[list[object], bool]] = []
    monkeypatch.setattr(
        consumer,
        "_exit_if_workers_remain",
        lambda threads, *, died: checked.append((threads, died)),
    )

    try:
        with pytest.raises(RuntimeError, match="cleanup failed"):
            consumer.main()
    finally:
        consumer._stop.clear()
    assert checked == [([worker], False)]


def test_main_aborts_before_spawning_threads_when_startup_check_fails(monkeypatch):
    """Ordering guarantee (#405): when the startup self-check fails, main()
    exits non-zero and NEVER starts a poll thread. The check must GATE thread
    spawn, not run beside it - a regression that moved it after t.start() would
    reintroduce 'threads polling against a dead dependency'."""
    consumer._stop.clear()

    def _boom_startup():
        raise SystemExit(1)

    monkeypatch.setattr(consumer, "_startup_check", _boom_startup)
    thread_ctor = MagicMock()
    monkeypatch.setattr(consumer.threading, "Thread", thread_ctor)
    try:
        with pytest.raises(SystemExit) as exc:
            consumer.main()
        assert exc.value.code == 1
        thread_ctor.assert_not_called()
    finally:
        consumer._stop.clear()


def test_warm_trace_writer_never_raises():
    """#406: telemetry warmup must be fail-safe - it runs at consumer startup
    and must never crash the process, with or without ddtrace installed."""
    consumer._warm_trace_writer()  # must not raise


def test_main_warms_trace_writer_before_spawning_threads(monkeypatch):
    """#406: the ddtrace writer must be warmed on the MAIN thread BEFORE any
    poll thread is created - otherwise the first span (in a worker thread)
    fails to start the writer and all consumer spans are dropped."""
    consumer._stop.clear()
    order: list[str] = []
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: order.append("warm"))
    # Abort right after warmup so no real threads spin up; the ordering is the
    # point. _startup_check raising proves warmup already ran.
    def _boom_startup():
        order.append("startup")
        raise SystemExit(1)

    monkeypatch.setattr(consumer, "_startup_check", _boom_startup)
    thread_ctor = MagicMock()
    monkeypatch.setattr(consumer.threading, "Thread", thread_ctor)
    try:
        with pytest.raises(SystemExit):
            consumer.main()
        assert order == ["warm", "startup"], order
        thread_ctor.assert_not_called()
    finally:
        consumer._stop.clear()


def test_main_configures_structured_logging_not_bare_basicconfig(monkeypatch):
    """2026-07-24 audit: main() used to call bare logging.basicConfig(),
    which emits unparseable text that DD defaults to status:error for
    EVERY line (verified live: 39097/39097 of grug-consumer's 7-day log
    volume). It must call observability.configure_logging() instead - the
    same JSON formatter webhook/api/poller already use."""
    consumer._stop.clear()
    calls: list[str] = []
    monkeypatch.setattr("observability.configure_logging", lambda: calls.append("configured"))
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)

    def _boom_startup():
        raise SystemExit(1)

    monkeypatch.setattr(consumer, "_startup_check", _boom_startup)
    thread_ctor = MagicMock()
    monkeypatch.setattr(consumer.threading, "Thread", thread_ctor)
    try:
        with pytest.raises(SystemExit):
            consumer.main()
        assert calls == ["configured"]
        thread_ctor.assert_not_called()
    finally:
        consumer._stop.clear()


def test_flush_traces_never_raises():
    """#412: span-flush is fail-safe - it runs in the consumer's hot watchdog
    loop and must never crash it, with or without ddtrace installed."""
    consumer._flush_traces()  # must not raise


def test_flush_failure_is_visible_but_rate_limited(monkeypatch):
    """#412 audit: a REAL flush failure must NOT be silent (that's the
    zero-spans-and-blind state this slice kills) - log WARNING - but rate-limit
    so a sustained agent outage logs ~once/min, not on every 5s tick.

    Forces the failure by patching the `_flush_tracer` SEAM and asserts on a
    patched logger. Both deliberately avoid ddtrace internals AND caplog: the
    old approach (swap `ddtrace.tracer`, read `caplog`) was order/version/
    log-propagation dependent and flaked green-local / red-CI on hosted
    runners. This path is deterministic everywhere."""
    from unittest.mock import MagicMock

    # -inf = "never warned" (NOT 0.0: the rate-limit compares against
    # time.monotonic() = since-boot, which on a fresh runner can be < the
    # interval, suppressing the first warning -> the real green-local/red-CI
    # flake this fixes).
    monkeypatch.setattr(consumer, "_last_flush_warn", float("-inf"))
    monkeypatch.setattr(
        consumer,
        "_flush_tracer",
        MagicMock(side_effect=RuntimeError("agent unreachable")),
    )
    mock_log = MagicMock()
    monkeypatch.setattr(consumer, "log", mock_log)

    consumer._flush_traces()  # first failure -> warns
    consumer._flush_traces()  # immediate retry -> rate-limited, no second warn

    warns = [
        c for c in mock_log.warning.call_args_list
        if c.args and c.args[0] == "trace_flush_failed"
    ]
    assert len(warns) == 1, "real flush failure must warn exactly once (rate-limited)"
    assert warns[0].kwargs.get("exc_info") is True


def test_watchdog_flushes_traces_each_tick(monkeypatch):
    """#412: the main-thread watchdog flushes buffered worker-thread APM spans
    via the main thread (the path proven to deliver) on each healthy tick."""
    import threading as _threading
    import time

    consumer._stop.clear()
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_specs", lambda: [_spec(True, lambda e: None)])
    monkeypatch.setattr(consumer, "_consume", lambda _spec: consumer._stop.wait())
    flushes: list[int] = []
    monkeypatch.setattr(consumer, "_flush_traces", lambda: flushes.append(1))
    handlers: dict = {}
    monkeypatch.setattr(
        consumer.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    def _term_soon():
        time.sleep(0.05)
        handlers[consumer.signal.SIGTERM](consumer.signal.SIGTERM, None)

    _threading.Thread(target=_term_soon, daemon=True).start()
    try:
        consumer.main()
        assert len(flushes) >= 1  # flushed on at least the healthy tick(s)
    finally:
        consumer._stop.clear()


def test_main_returns_zero_on_graceful_signal_shutdown(monkeypatch):
    """A real SIGTERM (graceful scale-down) must return 0, NOT a non-zero exit
    - otherwise every normal pod termination would read as a crash. Guards the
    watchdog's signal-vs-death distinction from regressing to 'always died'."""
    import threading as _threading
    import time

    consumer._stop.clear()
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_specs", lambda: [_spec(True, lambda e: None)])

    def _quiet(_spec_arg):
        # The real _consume contract: run until _stop is set, then return.
        consumer._stop.wait()

    monkeypatch.setattr(consumer, "_consume", _quiet)

    # Capture the SIGTERM handler main() registers without touching real signal
    # disposition, then invoke it from a helper thread = a graceful term.
    handlers: dict = {}
    monkeypatch.setattr(
        consumer.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    def _term_soon():
        time.sleep(0.05)
        handlers[consumer.signal.SIGTERM](consumer.signal.SIGTERM, None)

    _threading.Thread(target=_term_soon, daemon=True).start()
    try:
        consumer.main()  # returns normally (exit 0); must NOT raise SystemExit
    finally:
        consumer._stop.clear()


def test_startup_check_runs_identity_proof_before_readiness(monkeypatch):
    """#389 audit stage-7 (mirror of the #388 poller pin): the consumer's
    proof call site is the FIRST thing _startup_check does - deleting it
    (or demoting it below the readiness probe) must be a red test, not a
    silent un-proving with Recreate-strategy blast radius."""
    import aws_identity
    import pytest
    import readiness

    import consumer

    def _boom():
        raise RuntimeError("proof ran")

    monkeypatch.setattr(aws_identity, "prove_roles_anywhere_identity", _boom)
    monkeypatch.setattr(
        readiness, "check_readiness",
        lambda: pytest.fail("readiness probed before the proof"),
    )
    with pytest.raises(RuntimeError, match="proof ran"):
        consumer._startup_check()



# --- #379: owned queue-depth telemetry -------------------------------


_RERUN_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/grug-rerun-jobs.fifo"
_BASE = "https://sqs.us-east-1.amazonaws.com/123456789012"
_BOTH_ATTRS = {"ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"}


@pytest.fixture
def telemetry_env(monkeypatch):
    """Baseline env for a sweep: known queue URL + agent host present."""
    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")  # #1208: sweep is DD-only
    monkeypatch.setenv("GRUG_RERUN_QUEUE_URL", _RERUN_URL)
    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    return _BASE


@pytest.fixture
def captured_gauges(monkeypatch):
    """Capture observability.emit_gauge calls as (metric, value, tags)."""
    emitted = []
    monkeypatch.setattr(
        "observability.emit_gauge",
        lambda metric, value, tags=None: emitted.append((metric, value, tags)),
    )
    return emitted


def test_telemetry_base_url_derived_from_known_queue_env(monkeypatch):
    monkeypatch.setenv("GRUG_RERUN_QUEUE_URL", _RERUN_URL)
    assert consumer._telemetry_base_url() == _BASE


def test_telemetry_base_url_falls_back_to_cave_results(monkeypatch):
    monkeypatch.delenv("GRUG_RERUN_QUEUE_URL", raising=False)
    monkeypatch.setenv(
        "GRUG_CAVE_RESULTS_QUEUE_URL", f"{_BASE}/grug-cave-results.fifo",
    )
    assert consumer._telemetry_base_url() == _BASE


def test_telemetry_base_url_none_without_env_or_on_malformed(monkeypatch):
    monkeypatch.delenv("GRUG_RERUN_QUEUE_URL", raising=False)
    monkeypatch.delenv("GRUG_CAVE_RESULTS_QUEUE_URL", raising=False)
    assert consumer._telemetry_base_url() is None
    # No path segment to strip -> refuse rather than derive garbage.
    monkeypatch.setenv("GRUG_RERUN_QUEUE_URL", "no-slashes-here")
    assert consumer._telemetry_base_url() is None


def test_telemetry_interval_clamped_and_never_raises(monkeypatch):
    monkeypatch.setenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "not-a-number")
    assert consumer._telemetry_interval_s() == 60.0
    monkeypatch.setenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "0")
    assert consumer._telemetry_interval_s() == 10.0   # floor: no hot loop
    monkeypatch.setenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "1800")
    assert consumer._telemetry_interval_s() == 300.0  # cap: < the 15m window
    monkeypatch.setenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "300")
    assert consumer._telemetry_interval_s() == 300.0  # #2259 manifest value
    monkeypatch.setenv("GRUG_QUEUE_TELEMETRY_INTERVAL_S", "45")
    assert consumer._telemetry_interval_s() == 45.0


def _gauge_values(captured_gauges, metric):
    """Values emitted for one gauge metric name, in capture order."""
    return [v for m, v, t in captured_gauges if m == metric]


def _gauge_tags(captured_gauges, metric):
    """Tag dicts emitted for one gauge metric name, in capture order
    (never-tagged calls normalize to {} so callers can .get() safely)."""
    return [t or {} for m, v, t in captured_gauges if m == metric]


def _assert_queue_tags(captured_gauges, metric, queue_names):
    """A missing/wrong `queue` tag on any gauge - not just messages_visible -
    would silently disable that gauge's per-queue monitor filter (FLINT
    #684)."""
    tags = _gauge_tags(captured_gauges, metric)
    assert [t.get("queue") for t in tags] == queue_names


def test_emit_queue_depth_emits_depth_and_stall_gauges_per_queue(
    telemetry_env, captured_gauges,
):
    """Every telemetry queue gets depth, in-flight, and stalled gauges
    gauges tagged with its exact name, requesting exactly the two
    attributes (real SQS returns only what is requested - a dropped
    AttributeName would silently emit fake zeros forever)."""
    with patch.object(
        consumer._sqs_telemetry,
        "get_queue_attributes",
        return_value={"Attributes": {
            "ApproximateNumberOfMessages": "2",
            "ApproximateNumberOfMessagesNotVisible": "1",
        }},
    ) as mock_attrs:
        n = consumer._emit_queue_depth_once()
    assert n == len(consumer._TELEMETRY_QUEUE_NAMES)
    urls = [c.kwargs["QueueUrl"] for c in mock_attrs.call_args_list]
    assert urls == [f"{_BASE}/{name}" for name in consumer._TELEMETRY_QUEUE_NAMES]
    assert all(
        set(c.kwargs["AttributeNames"]) == _BOTH_ATTRS
        for c in mock_attrs.call_args_list
    )
    queue_names = list(consumer._TELEMETRY_QUEUE_NAMES)
    _assert_queue_tags(captured_gauges, "grug.sqs.messages_visible", queue_names)
    _assert_queue_tags(captured_gauges, "grug.sqs.messages_not_visible", queue_names)
    _assert_queue_tags(captured_gauges, "grug.sqs.stalled", queue_names)
    assert _gauge_values(captured_gauges, "grug.sqs.messages_visible") == [2.0] * len(queue_names)
    assert _gauge_values(captured_gauges, "grug.sqs.messages_not_visible") == [1.0] * len(queue_names)
    assert _gauge_values(captured_gauges, "grug.sqs.stalled") == [0.0] * len(queue_names)


def test_emit_queue_depth_marks_waiting_queue_stalled_without_inflight_work(
    telemetry_env, captured_gauges,
):
    with patch.object(
        consumer._sqs_telemetry,
        "get_queue_attributes",
        return_value={"Attributes": {
            "ApproximateNumberOfMessages": "2",
            "ApproximateNumberOfMessagesNotVisible": "0",
        }},
    ):
        consumer._emit_queue_depth_once()

    stalled = [v for m, v, t in captured_gauges if m == "grug.sqs.stalled"]
    assert stalled == [1.0] * len(consumer._TELEMETRY_QUEUE_NAMES)


def test_emit_queue_depth_emits_per_queue_ok_boolean(telemetry_env, captured_gauges):
    """Every queue emits a 1/0 telemetry_queue_ok boolean per sweep - the
    per-queue heartbeat monitor input (audit stage-2 HIGH + codex peer
    review: partial telemetry death, sustained OR intermittent, must page
    by queue name, not silently re-blind the depth monitors)."""
    with patch.object(
        consumer._sqs_telemetry, "get_queue_attributes",
        return_value={"Attributes": {"ApproximateNumberOfMessages": "0",
                                     "ApproximateNumberOfMessagesNotVisible": "0"}},
    ):
        consumer._emit_queue_depth_once()
    ok = [((t or {}).get("queue"), v) for m, v, t in captured_gauges
          if m == "grug.sqs.telemetry_queue_ok"]
    assert ok == [(name, 1.0) for name in consumer._TELEMETRY_QUEUE_NAMES]


def test_emit_queue_depth_per_queue_best_effort(telemetry_env, captured_gauges, caplog):
    """One queue's failure (real botocore ClientError shape, e.g.
    AccessDenied before the infra IAM grant lands) logs the WIRE error
    code and the OTHER queues still emit; the health gauge reports the
    reduced count."""
    import logging as _logging

    from botocore.exceptions import ClientError

    def _attrs(QueueUrl, AttributeNames):
        if "dlq" in QueueUrl:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "denied"}},
                "GetQueueAttributes",
            )
        return {"Attributes": {"ApproximateNumberOfMessages": "0",
                               "ApproximateNumberOfMessagesNotVisible": "0"}}

    with patch.object(consumer._sqs_telemetry, "get_queue_attributes", side_effect=_attrs):
        with caplog.at_level(_logging.WARNING):
            n = consumer._emit_queue_depth_once()
    assert n == 3  # the three non-DLQ queues probed
    queues = [(t or {}).get("queue") for m, v, t in captured_gauges
              if m == "grug.sqs.messages_visible"]
    assert queues and not any("dlq" in q for q in queues)
    fails = [r for r in caplog.records if r.msg == "queue_depth_probe_failed"]
    assert len(fails) == 3
    assert all(r.code == "AccessDenied" for r in fails)
    ok = {(t or {}).get("queue"): v for m, v, t in captured_gauges
          if m == "grug.sqs.telemetry_queue_ok"}
    assert len(ok) == len(consumer._TELEMETRY_QUEUE_NAMES)
    assert all(v == 0.0 for q, v in ok.items() if "dlq" in q)
    assert all(v == 1.0 for q, v in ok.items() if "dlq" not in q)


def test_emit_queue_depth_non_clienterror_logs_kind_without_code(
    telemetry_env, captured_gauges, caplog,
):
    import logging as _logging

    with patch.object(
        consumer._sqs_telemetry, "get_queue_attributes", side_effect=RuntimeError("boom"),
    ):
        with caplog.at_level(_logging.WARNING):
            n = consumer._emit_queue_depth_once()
    assert n == 0
    fails = [r for r in caplog.records if r.msg == "queue_depth_probe_failed"]
    assert fails and all(r.kind == "RuntimeError" and r.code is None for r in fails)


def test_emit_queue_depth_missing_attributes_key_is_probe_failure(
    telemetry_env, captured_gauges, caplog,
):
    """A response without Attributes must count as a FAILED probe (never
    silently emit fake zeros) - pins the ["Attributes"] KeyError path."""
    import logging as _logging

    with patch.object(consumer._sqs_telemetry, "get_queue_attributes", return_value={}):
        with caplog.at_level(_logging.WARNING):
            n = consumer._emit_queue_depth_once()
    assert n == 0
    assert not any(m == "grug.sqs.messages_visible" for m, v, t in captured_gauges)
    assert sum(1 for r in caplog.records if r.msg == "queue_depth_probe_failed") == 6


def test_emit_queue_depth_reaches_an_installed_backend_with_the_switch_off(monkeypatch):
    """#1699: queue depth is a kept signal, so the sweep asks whether anything
    receives it, not whether one vendor is switched on."""
    import observability as o

    monkeypatch.delenv("GRUG_DATADOG_ENABLED", raising=False)
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    monkeypatch.setenv("GRUG_RERUN_QUEUE_URL", _RERUN_URL)
    seen = set()

    class Rec(o.MetricsBackend):
        def gauge(self, metric, value, tags=None):
            seen.add(metric)

    o.set_metrics_backend(Rec())
    try:
        with patch.object(
            consumer._sqs_telemetry, "get_queue_attributes",
            return_value={"Attributes": dict.fromkeys(_BOTH_ATTRS, "1")},
        ):
            n = consumer._emit_queue_depth_once()
    finally:
        o.set_metrics_backend(None)
    assert n == len(consumer._TELEMETRY_QUEUE_NAMES)
    assert {"grug.sqs.messages_visible", "grug.sqs.stalled"} <= seen


def test_emit_queue_depth_skips_sweep_without_agent_host(monkeypatch, caplog):
    """Sweep-level guard: no DD_AGENT_HOST -> one warning per sweep (not
    12 per-emit lines) and zero pointless SQS calls."""
    import logging as _logging

    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")
    monkeypatch.setenv("GRUG_RERUN_QUEUE_URL", _RERUN_URL)
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    with patch.object(consumer._sqs_telemetry, "get_queue_attributes") as mock_attrs:
        with caplog.at_level(_logging.WARNING):
            assert consumer._emit_queue_depth_once() == 0
    assert mock_attrs.call_count == 0
    assert sum(1 for r in caplog.records
               if r.msg == "queue_telemetry_no_agent_host") == 1


def test_emit_queue_depth_warns_without_base_url(monkeypatch, caplog):
    import logging as _logging

    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")
    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.delenv("GRUG_RERUN_QUEUE_URL", raising=False)
    monkeypatch.delenv("GRUG_CAVE_RESULTS_QUEUE_URL", raising=False)
    with caplog.at_level(_logging.WARNING):
        assert consumer._emit_queue_depth_once() == 0
    assert any(r.msg == "queue_telemetry_no_base_url" for r in caplog.records)


def test_telemetry_loop_exits_on_stop_and_survives_cycle_failure(monkeypatch):
    """The loop is belt-and-suspenders never-raise, and honors _stop."""
    calls = {"n": 0}

    def _cycle():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first cycle blows up")
        consumer._stop.set()

    monkeypatch.setattr(consumer, "_emit_queue_depth_once", _cycle)
    monkeypatch.setattr(consumer, "_TELEMETRY_INTERVAL_S", 0.01)
    consumer._stop.clear()
    try:
        consumer._telemetry_loop()   # returns only via _stop
    finally:
        consumer._stop.clear()
    assert calls["n"] == 2


def test_main_starts_daemon_telemetry_thread_outside_watchdog(monkeypatch):
    """The design's safety wiring, pinned (audit stage-7): the telemetry
    thread IS started, IS daemon, and is NOT watchdog-tracked - its death
    must surface as monitor No Data, never as a pod restart. main() must
    exit 0 on graceful shutdown even though the telemetry thread died."""
    built = []
    real_thread = consumer.threading.Thread

    class _RecordingThread(real_thread):
        def __init__(self, *a, **k):
            built.append(k)
            super().__init__(*a, **k)

    monkeypatch.setattr(consumer.threading, "Thread", _RecordingThread)
    monkeypatch.setattr(consumer, "_warm_trace_writer", lambda: None)
    monkeypatch.setattr(consumer, "_startup_check", lambda: None)
    monkeypatch.setattr(consumer, "_flush_traces", lambda: None)
    monkeypatch.setattr(consumer, "_flush_tracer", lambda: None)
    # A clean quick-return (NOT a raise): the safety property - telemetry
    # death is non-fatal to main() - is proven STRUCTURALLY below (the
    # thread is daemon + NOT in the watchdog `threads` list, so main()
    # never gates on it). Raising in the daemon thread made pytest's
    # thread-exception capture fail the test non-deterministically by
    # timing (green locally, red in CI).
    monkeypatch.setattr(consumer, "_telemetry_loop", lambda: None)
    monkeypatch.setattr(
        consumer, "_specs",
        lambda: [consumer.QueueSpec(
            kind="t", url_env="TEST_QUEUE_URL",
            handler=lambda e: None, delete_on_error=True,
        )],
    )
    monkeypatch.setenv("TEST_QUEUE_URL", f"{_BASE}/t.fifo")
    monkeypatch.setattr(consumer, "_queue_arn", lambda url: "arn:aws:sqs:t")
    monkeypatch.setattr(consumer, "_poll_once", lambda *a: consumer._stop.wait(0.01))

    captured_sig = {}

    def _fake_signal(signum, handler):
        captured_sig[signum] = handler

    monkeypatch.setattr(consumer.signal, "signal", _fake_signal)
    consumer._stop.clear()

    import threading as _threading

    def _send_sigterm():
        import time as _time
        _time.sleep(0.1)
        captured_sig[consumer.signal.SIGTERM](consumer.signal.SIGTERM, None)

    killer = _threading.Thread(target=_send_sigterm)
    killer.start()
    try:
        consumer.main()   # must NOT raise SystemExit: telemetry death is non-fatal
    finally:
        killer.join()
        consumer._stop.clear()

    telemetry = [k for k in built if k.get("target") is not None
                 and getattr(k.get("target"), "__name__", "") == "<lambda>"
                 and k.get("name") == "queue-telemetry"]
    assert telemetry and telemetry[0].get("daemon") is True


# --- grug#1270: the `grug:reviewing` label sweep ---------------------------


def test_label_sweep_clears_stale_labels_for_every_installation(monkeypatch):
    """One sweep removes the labels whose head has no in-progress Elder
    check - the backstop for a removal path that was missed."""
    import review_label

    swept: list[int] = []
    monkeypatch.setattr(
        "adapters.install_store.list_allowlisted_installs", lambda: [11, 12],
    )
    monkeypatch.setattr(
        review_label, "sweep_stale_labels",
        lambda *, install_id, max_removals: swept.append(install_id) or 1,
    )
    assert consumer._label_sweep_once() == 2
    assert swept == [11, 12]


def test_the_label_sweep_bounds_the_removals_of_one_installation(monkeypatch):
    """A busy installation must not be able to make one pass grow without
    limit: the removals per installation are capped."""
    import review_label

    caps: list[int] = []
    monkeypatch.setattr(
        "adapters.install_store.list_allowlisted_installs", lambda: [11],
    )

    def _sweep(*, install_id, max_removals):
        caps.append(max_removals)
        return 0

    monkeypatch.setattr(review_label, "sweep_stale_labels", _sweep)
    consumer._label_sweep_once()
    assert caps == [consumer._LABEL_SWEEP_MAX_REMOVALS_PER_INSTALL]


def test_the_label_sweep_reaches_every_installation_over_successive_passes(
    monkeypatch,
):
    """The pass is capped, so the installations are walked from a rotating
    cursor: no installation may be starved by the cap."""
    import review_label

    swept: list[int] = []
    installs = list(range(100, 100 + consumer._LABEL_SWEEP_MAX_INSTALLS + 3))
    monkeypatch.setattr(
        "adapters.install_store.list_allowlisted_installs", lambda: list(installs),
    )
    monkeypatch.setattr(
        review_label, "sweep_stale_labels",
        lambda *, install_id, max_removals: swept.append(install_id) or 0,
    )
    consumer._label_sweep_once()
    consumer._label_sweep_once()
    assert sorted(set(swept)) == sorted(installs)


def test_label_sweep_survives_an_unreadable_install_list(monkeypatch):
    """The store must not be able to break the sweep."""
    def _boom() -> list[int]:
        raise RuntimeError("store down")

    monkeypatch.setattr(
        "adapters.install_store.list_allowlisted_installs", _boom,
    )
    assert consumer._label_sweep_once() == 0


def test_label_sweep_loop_exits_on_stop_and_survives_a_failed_cycle(monkeypatch):
    """The loop is belt-and-suspenders never-raise, and honors _stop."""
    calls = {"n": 0}

    def _cycle():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first cycle blows up")
        consumer._stop.set()

    monkeypatch.setattr(consumer, "_label_sweep_once", _cycle)
    monkeypatch.setattr(consumer, "_LABEL_SWEEP_INTERVAL_S", 0.01)
    consumer._stop.clear()
    try:
        consumer._label_sweep_loop()   # returns only via _stop
    finally:
        consumer._stop.clear()
    assert calls["n"] == 2


# --- grug#891: a dead-lettered review job must not vanish silently ----------


def _dlq_message(receive_count: int, **overrides):
    body = {
        "kind": "review", "persona": "elder", "install_id": 129256114,
        "repo": "quadseven/infra", "pr_number": 2511,
        "requested_head_sha": "d853fe166d6a7f838dd7e676ed930a28a461a2e1",
        "schema_version": 1, "settle_seconds": 5,
    }
    body.update(overrides)
    return {
        "MessageId": "m-1", "ReceiptHandle": "r-1", "Body": json.dumps(body),
        "Attributes": {"ApproximateReceiveCount": str(receive_count)},
    }


def test_receive_count_reads_the_sqs_attribute():
    from consumer import _receive_count
    assert _receive_count(_dlq_message(4)) == 4
    assert _receive_count({"Attributes": {}}) == 0
    assert _receive_count({"Attributes": {"ApproximateReceiveCount": "junk"}}) == 0


def test_final_attempt_uses_the_queues_own_redrive_policy(monkeypatch):
    """grug#891: the threshold must come from the DEPLOYED RedrivePolicy, not
    a constant here. A local copy drifts and this fires never or always."""
    import consumer
    consumer._max_receive_count.cache_clear()
    calls = []

    class FakeSqs:
        def get_queue_attributes(self, QueueUrl, AttributeNames):
            calls.append(QueueUrl)
            return {"Attributes": {"RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": "arn:x", "maxReceiveCount": 5})}}

    monkeypatch.setattr(consumer, "_sqs", FakeSqs())
    assert consumer._is_final_attempt("q", 4) is False
    assert consumer._is_final_attempt("q", 5) is True
    assert consumer._is_final_attempt("q", 6) is True
    assert len(calls) == 1, "the policy must be cached, not fetched per message"
    assert consumer._max_receive_count.cache_info().maxsize == 8, (
        "the cache must stay BOUNDED (Elder, grug#893) - an unbounded module "
        "dict is a leak the moment someone keys it by something dynamic"
    )


def test_no_redrive_policy_is_never_a_final_attempt(monkeypatch):
    """A queue with no DLQ never dead-letters, so nothing is ever terminal -
    announcing a failure there would be a lie."""
    import consumer
    consumer._max_receive_count.cache_clear()

    class FakeSqs:
        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {}}

    monkeypatch.setattr(consumer, "_sqs", FakeSqs())
    assert consumer._is_final_attempt("q", 99) is False


def test_transient_redrive_policy_error_does_not_poison_cache(monkeypatch):
    """A transient GetQueueAttributes failure must not permanently disable
    terminal DLQ announcements for the pod's lifetime."""
    import consumer
    consumer._max_receive_count.cache_clear()
    attempts = 0

    class FlakySqs:
        def get_queue_attributes(self, QueueUrl, AttributeNames):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient sqs timeout")
            return {"Attributes": {"RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": "arn:x", "maxReceiveCount": 5})}}

    monkeypatch.setattr(consumer, "_sqs", FlakySqs())
    assert consumer._is_final_attempt("q", 5) is False
    assert consumer._is_final_attempt("q", 5) is True
    assert consumer._is_final_attempt("q", 4) is False
    assert attempts == 2


def test_terminal_failure_completes_the_elder_check(monkeypatch):
    """grug#891 core: on the LAST attempt the PR must be marked. #2511 merged
    with no Elder verdict on the commit that landed because nothing was."""
    seen = {}

    def fake_complete(**kwargs):
        seen.update(kwargs)
        return True

    monkeypatch.setattr(rerun, "_complete_elder_check_open", fake_complete)
    monkeypatch.setattr(rerun, "elder_blocking_for", lambda *a: False)
    spec = types.SimpleNamespace(kind="rerun")
    consumer._announce_terminal_failure(
        spec, _dlq_message(5), httpx.HTTPStatusError(
            "403", request=httpx.Request("GET", "http://x"),
            response=httpx.Response(403)),
    )
    assert seen, "the terminal failure must reach the PR"
    assert seen["pr_number"] == 2511
    assert seen["head_sha"] == "d853fe166d6a7f838dd7e676ed930a28a461a2e1"
    assert "could not review" in seen["title"].lower()
    assert "not a pass" in seen["summary"].lower(), (
        "the summary must say plainly that this is NOT a clean review"
    )
    assert "HTTPStatusError" in seen["summary"], "the cause must be named"


def test_terminal_failure_ignores_non_elder_jobs(monkeypatch):
    """Only elder review jobs own an Elder check; announcing for an ask/learn
    job would post a verdict for work that has none."""
    called = []
    monkeypatch.setattr(rerun, "_complete_elder_check_open",
                        lambda **k: called.append(k) or True)
    spec = types.SimpleNamespace(kind="rerun")
    consumer._announce_terminal_failure(spec, _dlq_message(5, kind="ask"), RuntimeError("x"))
    consumer._announce_terminal_failure(spec, _dlq_message(5, persona="guard"), RuntimeError("x"))
    assert called == []


def test_terminal_announce_never_masks_the_original_error(monkeypatch):
    """A failure to announce must not raise - the handler already failed and
    the message still needs to dead-letter normally."""
    def boom(**kwargs):
        raise RuntimeError("check post exploded")

    monkeypatch.setattr(rerun, "_complete_elder_check_open", boom)
    monkeypatch.setattr(rerun, "elder_blocking_for", lambda *a: False)
    spec = types.SimpleNamespace(kind="rerun")
    consumer._announce_terminal_failure(spec, _dlq_message(5), RuntimeError("orig"))


def test_handler_raised_log_carries_the_message_not_just_the_class(monkeypatch, caplog):
    """grug#891: `kind=HTTPStatusError` alone cost two days. The message is
    the diagnosis."""
    import consumer
    consumer._max_receive_count.cache_clear()

    class FakeSqs:
        def receive_message(self, **kw):
            return {"Messages": [_dlq_message(1)]}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {}}

        def delete_message(self, **kw):
            return {}

    monkeypatch.setattr(consumer, "_sqs", FakeSqs())
    monkeypatch.setattr(consumer, "_durable_review", lambda *a, **k: None)

    def boom(event):
        raise RuntimeError("403 Forbidden on /compare")

    spec = types.SimpleNamespace(
        kind="rerun", handler=boom, delete_on_error=False, url_env="X",
    )
    with caplog.at_level("WARNING"):
        consumer._poll_once(spec, "q", "arn")
    joined = " ".join(r.message + json.dumps(getattr(r, "__dict__", {}), default=str)
                      for r in caplog.records)
    assert "403 Forbidden on /compare" in joined, (
        f"the exception MESSAGE must reach the log, got: {joined[:300]}"
    )


def test_poll_not_yet_due_job_is_hidden_until_due_without_redrive_noise(caplog):
    """A deferred learn job (free-tier outage) arrives before its due time.
    The consumer hides it for the remaining delay instead of treating it as
    a failure: no delete, no handler_raised warning, no DLQ announcement."""
    from rerun_queue import JobNotDue

    handler = MagicMock(side_effect=JobNotDue(1234.2))
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
        patch.object(consumer._sqs, "change_message_visibility") as mock_vis,
        patch.object(consumer, "_announce_terminal_failure") as announce,
        caplog.at_level("INFO"),
    ):
        n = consumer._poll_once(_spec(False, handler), "https://q", "arn")
    assert n == 1
    mock_delete.assert_not_called()
    announce.assert_not_called()
    mock_vis.assert_called_once_with(
        QueueUrl="https://q", ReceiptHandle="r-1", VisibilityTimeout=1235,
    )
    msgs = [r.msg for r in caplog.records]
    assert "consumer_job_not_due" in msgs
    assert "consumer_handler_raised" not in msgs


def test_poll_not_yet_due_visibility_is_capped_below_the_sqs_maximum():
    from rerun_queue import JobNotDue

    handler = MagicMock(side_effect=JobNotDue(10 * 86400))
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}
        ),
        patch.object(consumer._sqs, "delete_message"),
        patch.object(consumer._sqs, "change_message_visibility") as mock_vis,
    ):
        consumer._poll_once(_spec(False, handler), "https://q", "arn")
    assert mock_vis.call_args.kwargs["VisibilityTimeout"] <= 43200


def test_poll_job_not_due_on_final_attempt_announces_terminal_failure(caplog):
    """Final-attempt JobNotDue guard: when _is_final_attempt is True, _poll_once
    logs consumer_job_not_due_final_attempt at warning level, calls
    _announce_terminal_failure instead of hiding the message, and leaves the
    message undeleted (delete=False)."""
    from rerun_queue import JobNotDue

    err = JobNotDue(600.0)
    handler = MagicMock(side_effect=err)
    spec = _spec(False, handler)
    msg = {**_MSG, "Attributes": {"ApproximateReceiveCount": "4"}}
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [msg]},
        ),
        patch.object(consumer, "_is_final_attempt", return_value=True),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
        patch.object(consumer, "_hide_until_due") as mock_hide,
        patch.object(consumer, "_announce_terminal_failure") as announce,
        caplog.at_level("WARNING"),
    ):
        n = consumer._poll_once(spec, "https://q", "arn")

    assert n == 1
    mock_delete.assert_not_called()
    mock_hide.assert_not_called()
    announce.assert_called_once_with(spec, msg, err)
    warning_msgs = [
        r.msg for r in caplog.records if r.levelname == "WARNING"
    ]
    assert "consumer_job_not_due_final_attempt" in warning_msgs


@pytest.mark.parametrize("command", [False, True], ids=["review", "grug-improve"])
def test_poll_hides_the_message_of_a_busy_claim_until_the_claim_ends(
    monkeypatch, caplog, command,
):
    """#2232: a claim with 500s left hides its message for 505s. It is not a
    failure: no redrive warning, no announcement, and no fresh copy, which
    would start the delivery count again."""
    pr = {
        "number": 7, "state": "open", "draft": False, "title": "t", "body": "b",
        "user": {"login": "alice"}, "head": {"sha": "head-7"},
        "base": {"sha": "base", "repo": {"id": 22}},
    }
    if command:
        body = rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="elder",
        ).body
    else:
        body = rerun_queue.encode_review(
            install_id=11, repo="a/b", pr_number=7, requested_head_sha="head-7",
            requested_snapshot_id="snapshot-7", settle_seconds=0,
        ).body
    monkeypatch.setattr(rerun, "_fetch_current_pr", lambda *_: pr)
    monkeypatch.setattr(rerun, "_fetch_pr_if_changed", lambda *_: (pr, ""))
    monkeypatch.setattr(rerun, "with_install_token_retry", lambda _iid, _fn: pr)
    monkeypatch.setattr(rerun, "get_repo_config", lambda *_: {})
    monkeypatch.setattr(rerun, "_replayed_review_status", lambda **_: "")
    monkeypatch.setattr(rerun, "dispatch_code_review", lambda *a, **k: pytest.fail("reviewed"))
    monkeypatch.setattr(rerun, "review_claim_remaining_seconds", lambda **_: 500)
    monkeypatch.setattr(install_store, "acquire_review_claim", lambda **_: "busy")
    sent, hidden = MagicMock(), MagicMock()
    monkeypatch.setattr(rerun, "_sqs", sent)
    monkeypatch.setattr(consumer._sqs, "change_message_visibility", hidden)
    monkeypatch.setattr(consumer._sqs, "delete_message", lambda **_: pytest.fail("deleted"))
    monkeypatch.setattr(consumer, "_announce_terminal_failure", lambda *_: pytest.fail("announced"))
    monkeypatch.setattr(consumer, "_is_final_attempt", lambda *_: False)
    monkeypatch.setattr(consumer, "_start_review_visibility_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(consumer, "_stop_review_visibility_heartbeat", lambda _hb: None)
    monkeypatch.setattr(
        consumer._sqs, "receive_message", lambda **_: {"Messages": [{**_MSG, "Body": body}]},
    )

    spec = _spec(False, rerun.handle_rerun_jobs, kind="rerun-jobs")
    assert consumer._poll_once(spec, "https://q", "arn") == 1

    hidden.assert_called_once_with(
        QueueUrl="https://q", ReceiptHandle="r-1", VisibilityTimeout=505,
    )
    sent.send_message.assert_not_called()
    assert "consumer_handler_raised" not in [r.msg for r in caplog.records]


def test_a_busy_claim_on_the_last_delivery_is_announced_by_name(monkeypatch):
    """#2232: hiding the last delivery would dead-letter it in silence, so the
    check on the pull request says that the claim was busy."""
    posted = {}
    monkeypatch.setattr(consumer, "_is_final_attempt", lambda *_: True)
    monkeypatch.setattr(consumer, "_hide_until_due", lambda *_: pytest.fail("hidden"))
    monkeypatch.setattr(consumer._sqs, "delete_message", lambda **_: pytest.fail("deleted"))
    monkeypatch.setattr(consumer, "_start_review_visibility_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(consumer, "_stop_review_visibility_heartbeat", lambda _hb: None)
    monkeypatch.setattr(rerun, "elder_blocking_for", lambda *_: True)
    monkeypatch.setattr(rerun, "_fetch_current_pr", lambda *_: {"head": {"sha": "head-7"}})
    monkeypatch.setattr(
        rerun, "_complete_elder_check_open", lambda **kw: posted.update(kw) or True,
    )
    monkeypatch.setattr(
        consumer._sqs, "receive_message", lambda **_: {"Messages": [_REVIEW_MSG]},
    )
    handler = MagicMock(side_effect=rerun_queue.ReviewClaimBusy(505))
    consumer._poll_once(_spec(False, handler, kind="rerun-jobs"), "https://q", "arn")
    assert posted["conclusion"] == "failure"
    assert "claim is busy" in posted["summary"]


# --- grug#584: one decode call and one redrive decision for a malformed job ---


def test_durable_review_detection_uses_the_protocol_decoder():
    spec = _spec(False, MagicMock(), kind="rerun-jobs")
    assert consumer._durable_review(spec, _REVIEW_MSG) is not None
    unversioned = {**_MSG, "Body": json.dumps({"kind": "review", "install_id": 11})}
    assert consumer._durable_review(spec, unversioned) is None
    ask = {**_MSG, "Body": rerun_queue.encode_ask(
        install_id=11, repo="a/b", pr_number=7, comment_id=1, question="q",
    ).body}
    assert consumer._durable_review(spec, ask) is None


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        json.dumps({"install_id": 11, "repo": "a/b", "pr_number": 7}),
        json.dumps({"schema_version": 2, "kind": "review", "install_id": 11,
                    "repo": "a/b", "pr_number": 7, "requested_head_sha": "h"}),
        json.dumps({"schema_version": 1, "install_id": 11, "repo": "a/b",
                    "pr_number": "+0,0"}),
    ],
)
def test_poll_acks_a_malformed_rerun_job_instead_of_redriving_it(body, caplog):
    """The redrive decision: a body the protocol rejects is logged once as
    `rerun_job_rejected` and deleted. Redriving it would replay the same
    failure until SQS dead-letters it (#579)."""
    import rerun

    message = {**_MSG, "Body": body}
    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [message]}
        ),
        patch.object(consumer._sqs, "delete_message") as mock_delete,
        patch.object(consumer, "_announce_terminal_failure") as announce,
        caplog.at_level("INFO"),
    ):
        n = consumer._poll_once(
            _spec(False, rerun.handle_rerun_jobs, kind="rerun-jobs"),
            "https://q", "arn",
        )
    assert n == 1
    mock_delete.assert_called_once_with(QueueUrl="https://q", ReceiptHandle="r-1")
    announce.assert_not_called()
    rejected = [r for r in caplog.records if r.msg == "rerun_job_rejected"]
    assert len(rejected) == 1
    assert rejected[0].levelname == "ERROR"
    assert rejected[0].redrive is False
    assert "consumer_handler_raised" not in [r.msg for r in caplog.records]


def test_terminal_failure_ignores_a_body_the_protocol_rejects(monkeypatch):
    import rerun

    called = []
    monkeypatch.setattr(rerun, "_complete_elder_check_open",
                        lambda **k: called.append(k) or True)
    spec = types.SimpleNamespace(kind="rerun")
    consumer._announce_terminal_failure(
        spec, _dlq_message(5, schema_version=9), RuntimeError("x"),
    )
    assert called == []


def test_startup_check_probes_the_analyzer_sandbox_without_failing(monkeypatch):
    import readiness
    from personas.code_reviewer import analyzer_sandbox as sb
    monkeypatch.setattr(
        readiness, "check_readiness",
        lambda: readiness.ReadinessReport(ready=True, deps={"ssm_auth": True, "postgres": True}),
    )
    calls = []
    monkeypatch.setattr(sb, "sandbox_state", lambda: calls.append(1) or sb.SandboxState(True, False, "x"))
    consumer._startup_check()  # an unavailable sandbox must not stop the consumer
    assert calls


def test_poll_once_sets_shared_review_deadline_below_watchdog(monkeypatch):
    """Durable review jobs set _REVIEW_DEADLINE 40s below deadline_at and always reset it."""
    import llm_client

    started_at = 1_000.0
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", "800")
    monkeypatch.setattr(consumer.time, "monotonic", lambda: started_at)
    monkeypatch.setattr(
        consumer, "_start_review_visibility_heartbeat", lambda *a, **kw: None,
    )
    seen_deadlines: list[float | None] = []

    def handler(_event):
        seen_deadlines.append(llm_client._REVIEW_DEADLINE.get())

    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_REVIEW_MSG]},
        ),
        patch.object(consumer._sqs, "delete_message"),
    ):
        n = consumer._poll_once(
            _spec(False, handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert n == 1
    assert len(seen_deadlines) == 1
    assert seen_deadlines[0] == pytest.approx(
        started_at + 800.0 - consumer._REVIEW_PUBLISH_RESERVE_S,
    )
    assert llm_client._REVIEW_DEADLINE.get() is None

    def failing_handler(_event):
        seen_deadlines.append(llm_client._REVIEW_DEADLINE.get())
        raise RuntimeError("boom")

    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [_REVIEW_MSG]},
        ),
        patch.object(consumer._sqs, "delete_message"),
    ):
        consumer._poll_once(
            _spec(False, failing_handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert len(seen_deadlines) == 2
    assert llm_client._REVIEW_DEADLINE.get() is None


def test_durable_review_includes_elder_rerun_and_excludes_other_personas():
    """Elder reruns (elder and code_reviewer aliases) qualify for durable review
    lifecycle guards; guard, smasher, teller, ask, and learn remain excluded."""
    spec = _spec(False, MagicMock(), kind="rerun-jobs")
    elder_rerun = {
        **_MSG,
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="elder",
        ).body,
    }
    alias_rerun = {
        **_MSG,
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="code_reviewer",
        ).body,
    }
    guard_rerun = {
        **_MSG,
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="guard",
        ).body,
    }
    smasher_rerun = {
        **_MSG,
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="smasher",
        ).body,
    }
    teller_rerun = {
        **_MSG,
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="teller",
        ).body,
    }
    ask_job = {
        **_MSG,
        "Body": rerun_queue.encode_ask(
            install_id=11, repo="a/b", pr_number=7, comment_id=1, question="q",
        ).body,
    }
    learn_job = {
        **_MSG,
        "Body": rerun_queue.encode_learn(
            install_id=11, repo="a/b", pr_number=7,
            comment_id=2, parent_comment_id=1, reply_text="noted",
        ).body,
    }
    assert consumer._durable_review(spec, _REVIEW_MSG) is not None
    assert consumer._durable_review(spec, elder_rerun) is not None
    assert consumer._durable_review(spec, alias_rerun) is not None
    assert consumer._durable_review(spec, guard_rerun) is None
    assert consumer._durable_review(spec, smasher_rerun) is None
    assert consumer._durable_review(spec, teller_rerun) is None
    assert consumer._durable_review(spec, ask_job) is None
    assert consumer._durable_review(spec, learn_job) is None


def test_poll_once_tracks_watchdog_heartbeat_and_cancellation_for_elder_rerun(
    monkeypatch,
):
    """_poll_once must register active watchdog tracking, start visibility
    heartbeat renewal, and bind review_job_cancellation for Elder KIND_RERUN."""
    elder_rerun = {
        **_MSG,
        "ReceiptHandle": "r-elder-rerun",
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="elder",
        ).body,
    }
    hb_started = []
    hb_stopped = []
    fake_hb = object()
    monkeypatch.setattr(
        consumer,
        "_start_review_visibility_heartbeat",
        lambda *a, **kw: hb_started.append((a, kw)) or fake_hb,
    )
    monkeypatch.setattr(
        consumer,
        "_stop_review_visibility_heartbeat",
        lambda hb: hb_stopped.append(hb),
    )

    observed = {}

    def handler(_event):
        with consumer._ACTIVE_REVIEW_JOBS_LOCK:
            observed["tracked"] = "r-elder-rerun" in consumer._ACTIVE_REVIEW_JOBS
        observed["cancellation"] = consumer.review_job_cancellation.get()

    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [elder_rerun]},
        ),
        patch.object(consumer._sqs, "delete_message"),
    ):
        handled = consumer._poll_once(
            _spec(False, handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert handled == 1
    assert observed["tracked"] is True
    assert observed["cancellation"] is not None
    assert len(hb_started) == 1
    assert hb_stopped == [fake_hb]
    assert consumer.review_job_cancellation.get() is None
    with consumer._ACTIVE_REVIEW_JOBS_LOCK:
        assert "r-elder-rerun" not in consumer._ACTIVE_REVIEW_JOBS


def test_poll_once_binds_the_github_retry_abort_to_the_review_deadline(
    monkeypatch,
):
    """grug#2232: the GitHub retry backoff inside a durable review waits on
    the delivery's deadline event, so the watchdog's cancel cuts it short.
    The binding is cleared once the poll ends."""
    import github_app_auth

    elder_rerun = {
        **_MSG,
        "ReceiptHandle": "r-elder-abort",
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="a/b", pr_number=7, persona="elder",
        ).body,
    }
    monkeypatch.setattr(
        consumer, "_start_review_visibility_heartbeat", lambda *a, **kw: None,
    )
    monkeypatch.setattr(consumer, "_stop_review_visibility_heartbeat", lambda hb: None)
    observed = {}

    def handler(_event):
        observed["abort"] = github_app_auth.retry_abort.get()
        observed["cancellation"] = consumer.review_job_cancellation.get()

    with (
        patch.object(
            consumer._sqs, "receive_message", return_value={"Messages": [elder_rerun]},
        ),
        patch.object(consumer._sqs, "delete_message"),
    ):
        consumer._poll_once(
            _spec(False, handler, kind="rerun-jobs"), "https://q", "arn",
        )

    assert observed["abort"] is not None
    assert observed["abort"] is observed["cancellation"].deadline
    assert github_app_auth.retry_abort.get() is None


def test_poll_once_binds_no_github_retry_abort_outside_a_durable_review():
    """A non-review queue (a plain handler) keeps the plain retry sleep."""
    import github_app_auth

    observed = {}

    def handler(_event):
        observed["abort"] = github_app_auth.retry_abort.get()

    with (
        patch.object(consumer._sqs, "receive_message", return_value={"Messages": [_MSG]}),
        patch.object(consumer._sqs, "delete_message"),
    ):
        consumer._poll_once(_spec(False, handler), "https://q", "arn")

    assert "abort" in observed and observed["abort"] is None


def test_announce_terminal_failure_closes_check_for_elder_rerun_without_head_sha(
    monkeypatch,
):
    """Final-attempt failure on an Elder KIND_RERUN without requested_head_sha
    resolves the current PR head SHA and closes the check as degraded (ADR-0023)."""
    seen = {}
    monkeypatch.setattr(
        rerun, "_complete_elder_check_open", lambda **kw: seen.update(kw) or True,
    )
    monkeypatch.setattr(rerun, "elder_blocking_for", lambda *a: True)
    monkeypatch.setattr(
        rerun,
        "_fetch_current_pr",
        lambda *a: {"head": {"sha": "abc123def456"}},
    )
    msg = {
        "MessageId": "m-rerun",
        "ReceiptHandle": "r-rerun",
        "Attributes": {"ApproximateReceiveCount": "5"},
        "Body": rerun_queue.encode_rerun(
            install_id=11, repo="o/r", pr_number=42, persona="elder",
        ).body,
    }
    consumer._announce_terminal_failure(
        types.SimpleNamespace(kind="rerun-jobs"), msg, RuntimeError("boom"),
    )
    assert seen["pr_number"] == 42
    assert seen["head_sha"] == "abc123def456"
    assert seen["conclusion"] == "failure"




def test_the_fallback_rows_worker_starts_only_when_its_switch_is_configured(monkeypatch):
    monkeypatch.delenv("GRUG_FALLBACK_POSTGRES_ENABLED_SSM", raising=False)
    assert consumer._fallback_rows_thread() is None
    monkeypatch.setenv("GRUG_FALLBACK_POSTGRES_ENABLED_SSM", "/grug/a-name")
    thread = consumer._fallback_rows_thread()
    assert thread is not None and thread.daemon


def test_the_fallback_rows_worker_reviews_and_outlives_a_database_error(monkeypatch):
    import fallback_review
    import pg_fallback_worker

    runs: list[object] = []

    def run_forever(worker, stop):
        runs.append(worker.handler)
        if len(runs) == 1:
            raise RuntimeError("bad query")
        stop.set()

    monkeypatch.setattr(pg_fallback_worker.FallbackPgWorker, "run_forever", run_forever)
    monkeypatch.setattr(consumer, "_RECEIVE_ERROR_BACKOFF_S", 0.0)
    consumer._stop.clear()
    try:
        consumer._fallback_rows_loop()
    finally:
        consumer._stop.clear()
    assert runs == [fallback_review.review_fallback_job] * 2
