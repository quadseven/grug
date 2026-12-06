#!/usr/bin/env python3
"""One Discord owner across grugthink replicas: a lease row in Postgres.

Every replica serves the dashboard, but only the lease holder runs the Discord
gateways; two holders would answer every message twice. The lease is one row
in `grugthink_state_leader`:

    holder      the replica that owns the Discord sessions
    address     where that replica's API answers (standbys forward to it)
    generation  bumped whenever the holder changes; fenced writes carry it
    expires_at  database time; a standby may take the lease only after it

The holder renews every `renew_seconds`. Before each attempt it notes its
monotonic clock; a successful renewal moves its local deadline to that instant
plus `ttl_seconds` minus `margin_seconds`. The database expiry of the same
renewal is at least `ttl_seconds` after the attempt began, so the local
deadline always falls `margin_seconds` before any standby may take over. A
holder that reaches its deadline without a renewal stops every bot first and
only then counts itself a standby. A clean shutdown releases the lease so a
standby takes over on its next attempt.
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from .grug_structured_logger import get_logger

log = get_logger(__name__)

LEADER_TABLE = "grugthink_state_leader"
DISCORD_LEASE = "discord"

LEADER_SCHEMA = """
    CREATE TABLE IF NOT EXISTS grugthink_state_leader (
        name       text PRIMARY KEY,
        holder     text NOT NULL,
        address    text,
        generation bigint NOT NULL,
        expires_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
"""


class FencedWrite(RuntimeError):
    """A write carried a lease generation that no longer holds the lease."""


@dataclass(frozen=True)
class Lease:
    holder: str
    address: Optional[str]
    generation: int
    live: bool


def replica_identity() -> str:
    """A name unique to this process: the pod name plus a random suffix."""
    return f"{os.getenv('HOSTNAME') or socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def replica_address(port: int) -> Optional[str]:
    """Where standbys reach this replica's API, from GRUGTHINK_POD_IP."""
    pod_ip = os.getenv("GRUGTHINK_POD_IP")
    return f"http://{pod_ip}:{port}" if pod_ip else None


class LeaseStore:
    """Lease SQL against grugthink's state database."""

    def __init__(self, state_db, name: str = DISCORD_LEASE):
        self._db = state_db
        self.name = name

    def acquire(self, holder: str, address: Optional[str], ttl_seconds: float) -> Optional[int]:
        """Take or renew the lease. Returns the generation held, or None if another replica holds it."""
        with self._db.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO grugthink_state_leader (name, holder, address, generation, expires_at)
                VALUES (%(name)s, %(holder)s, %(address)s, 1, now() + make_interval(secs => %(ttl)s))
                ON CONFLICT (name) DO UPDATE SET
                    holder = EXCLUDED.holder,
                    address = EXCLUDED.address,
                    generation = CASE WHEN grugthink_state_leader.holder = EXCLUDED.holder
                                      THEN grugthink_state_leader.generation
                                      ELSE grugthink_state_leader.generation + 1 END,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = now()
                WHERE grugthink_state_leader.holder = EXCLUDED.holder OR grugthink_state_leader.expires_at <= now()
                RETURNING generation
                """,
                {"name": self.name, "holder": holder, "address": address, "ttl": float(ttl_seconds)},
            ).fetchone()
        return None if row is None else int(row[0])

    def release(self, holder: str) -> bool:
        """Expire the lease now if `holder` holds it, so a standby may take it at once.

        Returns True when a lease held by `holder` was expired.
        """
        with self._db.connection() as conn:
            cursor = conn.execute(
                "UPDATE grugthink_state_leader SET expires_at = now(), updated_at = now()"
                " WHERE name = %s AND holder = %s AND expires_at > now()",
                (self.name, holder),
            )
            return cursor.rowcount > 0

    def current(self) -> Optional[Lease]:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT holder, address, generation, expires_at > now() FROM grugthink_state_leader WHERE name = %s",
                (self.name,),
            ).fetchone()
        if row is None:
            return None
        return Lease(holder=row[0], address=row[1], generation=int(row[2]), live=bool(row[3]))


Callback = Callable[[], Awaitable[None]]


class LeaderElector:
    """Holds or waits for the Discord lease and starts or stops the bots to match.

    `on_elected` runs after this replica takes the lease; `on_demoted` runs
    before it counts itself a standby, whether it lost the lease or shut down.
    """

    def __init__(
        self,
        store: LeaseStore,
        holder: str,
        address: Optional[str],
        on_elected: Callback,
        on_demoted: Callback,
        ttl_seconds: float = 15.0,
        renew_seconds: float = 2.0,
        margin_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if margin_seconds + renew_seconds >= ttl_seconds:
            raise ValueError("ttl_seconds must exceed renew_seconds + margin_seconds")
        self.store = store
        self.holder = holder
        self.address = address
        self.on_elected = on_elected
        self.on_demoted = on_demoted
        self.ttl_seconds = ttl_seconds
        self.renew_seconds = renew_seconds
        self.margin_seconds = margin_seconds
        self._clock = clock
        self._deadline: Optional[float] = None
        self.generation: Optional[int] = None
        self._elected_task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()
        # One hand-off at a time: a lost lease and a shutdown may both demote.
        self._demote_lock = asyncio.Lock()

    @property
    def is_leader(self) -> bool:
        """True while this replica holds a lease that its local deadline still covers."""
        return self._deadline is not None and self._clock() < self._deadline

    def fence(self) -> Optional[tuple[str, int]]:
        """(holder, generation) for a fenced write, or None when not the leader."""
        if not self.is_leader or self.generation is None:
            return None
        return self.holder, self.generation

    async def step(self) -> None:
        """One acquire-or-renew attempt and the transition it implies."""
        if self._stopping.is_set():
            return
        started = self._clock()
        try:
            # A slow database counts as a failed attempt, so a hung call cannot
            # carry a holder past its deadline with the bots still running.
            generation = await asyncio.wait_for(
                asyncio.to_thread(self.store.acquire, self.holder, self.address, self.ttl_seconds),
                timeout=self.renew_seconds,
            )
        except Exception as e:
            log.warning("Lease renewal failed", extra={"error": str(e), "holder": self.holder})
            generation = None
            if self._deadline is not None and self._clock() < self._deadline:
                return  # still covered; try again next round

        if self._stopping.is_set():
            return  # stop() owns the hand-off from here; never re-elect mid-shutdown

        was_leader = self._deadline is not None
        if was_leader and generation is not None and generation != self.generation:
            # Another holder came between: this replica's sessions are stale.
            await self._demote("lease generation moved")
            was_leader = False
            if self._stopping.is_set():
                return
        if generation is not None:
            self._deadline = started + self.ttl_seconds - self.margin_seconds
            if not was_leader:
                self.generation = generation
                log.info("Took the Discord lease", extra={"holder": self.holder, "generation": generation})
                # Starting bots takes seconds; run it beside the renew loop so
                # renewals keep their cadence.
                self._elected_task = asyncio.create_task(self.on_elected())
                self._elected_task.add_done_callback(self._report_elected)
            return

        if was_leader:
            await self._demote("lease lost")

    def _report_elected(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error("Bot start failed", extra={"error": str(error), "holder": self.holder})

    async def _demote(self, reason: str) -> None:
        async with self._demote_lock:
            if self._deadline is None:
                return  # another caller already handed off
            log.warning("Giving up the Discord lease", extra={"holder": self.holder, "reason": reason})
            task, self._elected_task = self._elected_task, None
            if task is not None and not task.done():
                task.cancel()
                # wait() never raises, so a cancel aimed at this caller still propagates.
                await asyncio.wait({task})
            try:
                await self.on_demoted()
            finally:
                self._deadline = None
                self.generation = None

    async def run(self) -> None:
        """Attempt every renew_seconds until stop() is called."""
        while not self._stopping.is_set():
            await self.step()
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.renew_seconds)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        """Stop the bots if leading, then release the lease for a standby."""
        self._stopping.set()
        await self._demote("shutdown")
        try:
            # Conditional on the holder and a live lease, so it is safe when this replica does not lead.
            if await asyncio.to_thread(self.store.release, self.holder):
                log.info("Released the Discord lease", extra={"holder": self.holder})
        except Exception as e:
            log.warning("Lease release failed; a standby takes over at expiry", extra={"error": str(e)})
