"""Postgres rerun job worker with lease heartbeat and switchover reconnect (#2261).

Polls `grug_rerun_job` via `adapters.pg_rerun_job_store`, runs the
caller-supplied handler for each claimed job while renewing its lease in a
background heartbeat thread, and completes or fails the row using the store's
`lease_epoch` fencing.

A failed attempt waits RETRY_SECONDS before its next claim, matching the
visibility timeout of `grug-rerun-jobs` in `infra/pulumi/__main__.py`; the
fifth failure leaves a dead row, as the queue's maxReceiveCount 5 does today.

On a Postgres primary switchover or transient connection drop
(`psycopg.OperationalError` / `psycopg.InterfaceError`), or a connection that
lands on a read-only server (`psycopg.errors.ReadOnlySqlTransaction`, which a
demoted primary returns), the worker renews the connections of the pool
(`reset_pool`) so the next poll uses fresh ones to the writable primary. The
pool itself stays: the reviews in the same process wait on it too. A full pool
(`PoolTimeout`) says nothing about the server and renews nothing. Completion is fenced by `(request_id, lease_epoch)`: a severed
mid-lease connection leaves the row `leased` until its lease expires and is
reclaimed under a higher epoch, or the commit succeeded on the old primary and
had reached the new primary, where the row is already `done`. On a switchover
without synchronous replication an accepted completion can be missing on the
new primary; the job then runs again, so a handler must be idempotent. Any
other database error (e.g. `psycopg.DataError`, schema/query errors) is NOT
caught and propagates out of `step()` / `run_forever()` so a broken worker
fails loudly instead of looping forever.

Nothing starts this worker yet: the rerun queue switch, the review handler and
the consumer wiring are the next slice of #2261, and the hold on #2260's drills
still gates the worker going live. A UniqueViolation that survives the store's
retry tries propagates out of `step()` / `run_forever()`; the consumer loop
that catches and retries it, as `consumer.py` does for `FallbackPgWorker`, is
part of that next slice.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg_pool import PoolTimeout

from adapters import pg_base, pg_rerun_job_store
from adapters.pg_rerun_job_store import LEASE_SECONDS, ClaimedJob

log = logging.getLogger("grug.webhook.pg_rerun_worker")

_DB_DISCONNECT_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.ReadOnlySqlTransaction,
)
DEFAULT_POLL_SECONDS = 10.0
# 900 = visibility_timeout_seconds of grug-rerun-jobs in
# infra/pulumi/__main__.py, the wait a failed SQS delivery takes today.
RETRY_SECONDS = 900
_PURGE_EVERY_SECONDS = 3600.0


class RerunPgWorker:
    """Single-worker polling loop over `grug_rerun_job`."""

    def __init__(
        self,
        *,
        owner: str,
        handler: Callable[[ClaimedJob], dict[str, Any]],
        store: Any = pg_rerun_job_store,
        reset_pool: Callable[[], None] = pg_base.renew_connections,
        lease_seconds: float = LEASE_SECONDS,
        heartbeat_interval_seconds: float | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_SECONDS,
        retry_seconds: int = RETRY_SECONDS,
    ) -> None:
        self.owner = owner
        self.handler = handler
        self.store = store
        self.reset_pool = reset_pool
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = (
            heartbeat_interval_seconds
            if heartbeat_interval_seconds is not None
            else max(1.0, lease_seconds / 3.0)
        )
        self.poll_interval_seconds = poll_interval_seconds
        self.retry_seconds = retry_seconds
        self._next_purge = 0.0

    def _handle_disconnect(
        self, phase: str, exc: Exception, request_id: str = "",
    ) -> None:
        log.warning(
            "elder_rerun_pg_reconnecting",
            extra={
                "owner": self.owner,
                "phase": phase,
                "request_id": request_id,
                "kind": type(exc).__name__,
            },
        )
        if isinstance(exc, PoolTimeout):
            return
        try:
            self.reset_pool()
        except Exception as reset_exc:  # noqa: BLE001 — never crash worker on pool reset
            log.warning(
                "elder_rerun_pg_reset_pool_failed",
                extra={"owner": self.owner, "kind": type(reset_exc).__name__},
            )

    def _run_with_heartbeat(
        self, job: ClaimedJob,
    ) -> tuple[dict[str, Any] | None, Exception | None, bool]:
        """Run `self.handler(job)` while renewing the lease every
        `heartbeat_interval_seconds`. Stops and joins the heartbeat thread on
        every exit path. Returns `(result, handler_exc, lease_lost)`."""
        stop_hb = threading.Event()
        lease_lost = threading.Event()

        def _beat() -> None:
            while not stop_hb.wait(self.heartbeat_interval_seconds):
                try:
                    alive = self.store.heartbeat_rerun_job(
                        job.request_id,
                        lease_epoch=job.lease_epoch,
                        lease_seconds=self.lease_seconds,
                    )
                except _DB_DISCONNECT_ERRORS as exc:
                    self._handle_disconnect("heartbeat", exc, job.request_id)
                    continue
                except Exception as exc:  # noqa: BLE001 — log and keep retrying
                    log.warning(
                        "elder_rerun_pg_heartbeat_error",
                        extra={
                            "owner": self.owner,
                            "request_id": job.request_id,
                            "kind": type(exc).__name__,
                        },
                    )
                    continue
                if not alive:
                    lease_lost.set()
                    log.warning(
                        "elder_rerun_pg_lease_lost",
                        extra={
                            "owner": self.owner,
                            "request_id": job.request_id,
                            "lease_epoch": job.lease_epoch,
                        },
                    )
                    return

        hb_thread = threading.Thread(
            target=_beat,
            name=f"pg-rerun-hb-{job.request_id[:16]}",
            daemon=True,
        )
        hb_thread.start()
        result: dict[str, Any] | None = None
        handler_exc: Exception | None = None
        try:
            result = self.handler(job)
        except Exception as exc:  # noqa: BLE001 — handler faults retry via fail_rerun_job
            handler_exc = exc
        finally:
            stop_hb.set()
            hb_thread.join(timeout=max(1.0, self.heartbeat_interval_seconds * 2))
            if hb_thread.is_alive():
                lease_lost.set()
                log.warning(
                    "elder_rerun_pg_heartbeat_join_timeout",
                    extra={
                        "owner": self.owner,
                        "request_id": job.request_id,
                        "lease_epoch": job.lease_epoch,
                    },
                )
                # Intentionally no shared lock with _beat(): _beat() is hung
                # inside heartbeat_rerun_job(), so locking here would
                # deadlock recovery. The pool has its own lock.
                self._handle_disconnect(
                    "heartbeat_join",
                    TimeoutError("heartbeat thread still alive after join timeout"),
                    job.request_id,
                )
        return result, handler_exc, lease_lost.is_set()

    def step(self) -> bool:
        """Claim and process at most one job.

        Returns `True` iff a job was claimed and its outcome (`complete` or
        `fail`) was accepted by the store under the current `lease_epoch`.
        Returns `False` when the queue is empty, a transient DB disconnect
        forced a pool reset, or the lease was lost/refused. Non-disconnect DB
        errors propagate to the caller.
        """
        try:
            job = self.store.claim_rerun_job(
                owner=self.owner,
                lease_seconds=self.lease_seconds,
            )
        except _DB_DISCONNECT_ERRORS as exc:
            self._handle_disconnect("claim", exc)
            return False

        if job is None:
            return False

        result, handler_exc, lease_lost = self._run_with_heartbeat(job)

        if lease_lost:
            log.warning(
                "elder_rerun_pg_result_discarded_lease_lost",
                extra={
                    "owner": self.owner,
                    "request_id": job.request_id,
                    "lease_epoch": job.lease_epoch,
                },
            )
            return False

        if handler_exc is not None:
            err_msg = f"{type(handler_exc).__name__}: {handler_exc}"
            try:
                accepted = self.store.fail_rerun_job(
                    job.request_id,
                    lease_epoch=job.lease_epoch,
                    error=err_msg,
                    retry_in_seconds=self.retry_seconds,
                )
            except _DB_DISCONNECT_ERRORS as db_exc:
                self._handle_disconnect("fail", db_exc, job.request_id)
                return False
            if not accepted:
                log.info(
                    "elder_rerun_pg_fail_stale_epoch_refused",
                    extra={
                        "owner": self.owner,
                        "request_id": job.request_id,
                        "lease_epoch": job.lease_epoch,
                    },
                )
                return False
            return True

        try:
            completed = self.store.complete_rerun_job(
                job.request_id,
                lease_epoch=job.lease_epoch,
                result=result if result is not None else {},
            )
        except _DB_DISCONNECT_ERRORS as exc:
            self._handle_disconnect("complete", exc, job.request_id)
            return False

        if not completed:
            log.info(
                "elder_rerun_pg_stale_epoch_refused",
                extra={
                    "owner": self.owner,
                    "request_id": job.request_id,
                    "lease_epoch": job.lease_epoch,
                },
            )
            return False
        return True

    def _purge_when_due(self) -> None:
        """Drop rows past their retention, about once an hour."""
        now = time.monotonic()
        if now < self._next_purge:
            return
        self._next_purge = now + _PURGE_EVERY_SECONDS
        try:
            self.store.purge_old_rerun_jobs()
        except _DB_DISCONNECT_ERRORS as exc:
            self._handle_disconnect("purge", exc)

    def run_forever(self, stop_event: threading.Event) -> None:
        """Poll until `stop_event` is set, sleeping when idle.

        Transient DB disconnects reset the pool and retry; any other DB error
        propagates out of this loop.
        """
        while not stop_event.is_set():
            did_work = self.step()
            if not did_work:
                self._purge_when_due()
                stop_event.wait(self.poll_interval_seconds)
