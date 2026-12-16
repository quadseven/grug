"""OpenCode Go pace meter: may paid Go calls run now?

OpenCode Go is a flat subscription whose allowance is shared by Grug and the
fleet's other agents on the same account. A fixed daily call count either
left paid allowance unspent or let one user starve the others, so paid calls
now follow the account's own usage meter (`/inference/go/v1/usage`), on the
same even line the fleet's own meter uses: a window may be spent up to its
elapsed share, with a small floor so a fresh window works, capped at a
reserve kept for the final stretch, where the cap rises to 100%, and the
last stretch has no limit.

Every window the endpoint reports as weekly or monthly must be under its
line. The reading is cached per process, so a review costs at most one meter
read every `TTL_SECONDS`. A meter that cannot be read counts as at the line:
callers then fall back to their daily floor rather than spend blind.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

import httpx

log = logging.getLogger("grug.opencode_go_pace")

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
FETCH_TIMEOUT_SECONDS = 10.0
TTL_SECONDS = 300.0
ERROR_TTL_SECONDS = 60.0

# The fleet's even line: the elapsed share plus LEAD points (none), never
# below FLOOR points so a fresh window works, capped at STOP until
# FINAL_FROM, then a straight rise to 100% at RAMP_TO, then no limit.
# Fractions of the window, so the month has the week's shape.
LEAD = 0.0
FLOOR = 5.0
STOP = 90.0
FINAL_FROM = 1.0 - 24 / 168
RAMP_TO = 1.0 - 6 / 168

_WINDOWS = {"weekly": 7 * 86400.0, "monthly": 30 * 86400.0}


def pace_line(
    elapsed: float, stop: float = STOP, lead: float = LEAD, floor: float = FLOOR,
) -> float | None:
    """The pace budget (percent of the window) at an elapsed fraction, or
    None in the final stretch, where the window has no limit."""
    if elapsed < FINAL_FROM:
        return min(stop, max(floor, 100.0 * elapsed + lead))
    if elapsed < RAMP_TO:
        base = min(stop, max(floor, 100.0 * FINAL_FROM + lead))
        return base + (100.0 - base) * (elapsed - FINAL_FROM) / (RAMP_TO - FINAL_FROM)
    return None


@dataclass(frozen=True)
class WindowReading:
    name: str
    used: float
    line: float | None

    @property
    def under(self) -> bool:
        return self.line is None or self.used < self.line


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def read_windows(payload: object, now: float) -> list[WindowReading]:
    """The weekly and monthly windows of one `/usage` answer, each against
    its pace line. Raises ValueError when either window is missing or bad."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        raise ValueError("usage answer has no usage block")
    readings = []
    for name, seconds in _WINDOWS.items():
        window = usage.get(name)
        if not isinstance(window, dict):
            raise ValueError(f"usage answer has no {name} window")
        used, reset = window.get("percent"), _epoch(window.get("resetsAt"))
        if isinstance(used, bool) or not isinstance(used, (int, float)) or reset is None:
            raise ValueError(f"usage answer has a bad {name} window")
        elapsed = min(1.0, max(0.0, 1.0 - (reset - now) / seconds))
        readings.append(WindowReading(name, float(used), pace_line(elapsed)))
    return readings


class PaceMeter:
    """Cached answer to "is every Go window under its pace line?"."""

    def __init__(
        self,
        fetch: Callable[[], httpx.Response],
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: float = TTL_SECONDS,
        error_ttl_seconds: float = ERROR_TTL_SECONDS,
    ) -> None:
        self._fetch = fetch
        self._clock = clock
        self._ttl = ttl_seconds
        self._error_ttl = error_ttl_seconds
        self._lock = threading.Lock()
        self._under = False
        self._expires = 0.0

    def under_line(self) -> bool:
        with self._lock:
            now = self._clock()
            if now < self._expires:
                return self._under
            try:
                resp = self._fetch()
                resp.raise_for_status()
                readings = read_windows(resp.json(), now)
            except (httpx.HTTPError, ValueError) as e:
                log.warning("opencode_go_pace_unreadable", extra={"kind": type(e).__name__})
                self._under, self._expires = False, now + self._error_ttl
                return False
            self._under = all(r.under for r in readings)
            self._expires = now + self._ttl
            log.info(
                "opencode_go_pace_read",
                extra={
                    "under_line": self._under,
                    **{f"{r.name}_used": r.used for r in readings},
                    **{f"{r.name}_line": r.line for r in readings},
                },
            )
            return self._under


def default_fetch(key: str) -> httpx.Response:
    url = os.getenv("GRUG_OPENCODE_GO_USAGE_URL", USAGE_URL)
    return httpx.get(
        url,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            # Cloudflare refuses a generic client agent on this endpoint.
            "User-Agent": "grug/1.0 (+https://grug.lol)",
        },
        timeout=FETCH_TIMEOUT_SECONDS,
        follow_redirects=False,
    )
