"""Postgres fallback job worker with switchover reconnect (#2260).

Polls `grug_fallback_job` via `adapters.pg_fallback_job_store`, runs the
caller-supplied handler for each claimed job, and completes or fails the row
using the store's `lease_epoch` fencing.

On a Postgres primary switchover or transient connection drop
(`psycopg.OperationalError` / `psycopg.InterfaceError`), the worker closes the
stale connection pool (`reset_pool`) so the next poll opens fresh connections
to the new primary. Because completion is fenced by `(request_id, lease_epoch)`,
a severed mid-lease connection never causes a lost or duplicated completion:
either the row stays `leased` until its lease expires and is reclaimed under a
higher epoch, or the commit succeeded on the old primary and the row is already
`done`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import psycopg

from adapters import pg_base, pg_fallback_job_store
from adapters.pg_fallback_job_store import LEASE_SECONDS, ClaimedJob

log = logging.getLogger("grug.webhook.pg_fallback_worker")

_DB_DISCONNECT_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError)
DEFAULT_POLL_SECONDS = 10.0


class FallbackPgWorker:
    """Single-worker polling loop over `grug_fallback_job`."""

    def __init__(
        self,
        *,
        owner: str,
        handler: Callable[[ClaimedJob], dict[str, Any]],
        store: Any = pg_fallback_job_store,
        reset_pool: Callable[[], None] = pg_base.close_pool,
        lease_seconds: int = LEASE_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_SECONDS,
    ) -> None:
        self.owner = owner
        self.handler = handler
        self.store = store
        self.reset_pool = reset_pool
        self.lease_seconds = lease_seconds
        self.poll_interval_seconds = poll_interval_seconds

    def _handle_disconnect(
        self, phase: str, exc: Exception, request_id: str = "",
    ) -> None:
        log.warning(
            "elder_fallback_pg_reconnecting",
            extra={
                "owner": self.owner,
                "phase": phase,
                "request_id": request_id,
                "kind": type(exc).__name__,
            },
        )
        try:
            self.reset_pool()
        except Exception as reset_exc:  # noqa: BLE001 — never crash worker on pool reset
            log.warning(
                "elder_fallback_pg_reset_pool_failed",
                extra={"owner": self.owner, "kind": type(reset_exc).__name__},
            )

    def step(self) -> bool:
        """Claim and process at most one job.

        Returns `True` if a job was claimed and finished (`complete` or `fail`),
        or `False` when the queue is empty or a transient DB disconnect forced
        a pool reset before the step could finish.
        """
        try:
            job = self.store.claim_fallback_job(
                owner=self.owner,
                lease_seconds=self.lease_seconds,
            )
        except _DB_DISCONNECT_ERRORS as exc:
            self._handle_disconnect("claim", exc)
            return False

        if job is None:
            return False

        try:
            result = self.handler(job)
        except Exception as exc:  # noqa: BLE001 — handler faults retry via fail_fallback_job
            err_msg = f"{type(exc).__name__}: {exc}"
            try:
                self.store.fail_fallback_job(
                    job.request_id,
                    lease_epoch=job.lease_epoch,
                    error=err_msg,
                )
            except _DB_DISCONNECT_ERRORS as db_exc:
                self._handle_disconnect("fail", db_exc, job.request_id)
                return False
            return True

        try:
            completed = self.store.complete_fallback_job(
                job.request_id,
                lease_epoch=job.lease_epoch,
                result=result,
            )
        except _DB_DISCONNECT_ERRORS as exc:
            self._handle_disconnect("complete", exc, job.request_id)
            return False

        if not completed:
            log.info(
                "elder_fallback_pg_stale_epoch_refused",
                extra={
                    "owner": self.owner,
                    "request_id": job.request_id,
                    "lease_epoch": job.lease_epoch,
                },
            )
        return True

    def run_forever(self, stop_event: threading.Event) -> None:
        """Poll until `stop_event` is set, sleeping when idle."""
        while not stop_event.is_set():
            did_work = self.step()
            if not did_work:
                stop_event.wait(self.poll_interval_seconds)
