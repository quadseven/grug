"""One line of memory figures every five minutes (#2232).

The consumer's memory climbs over hours and nothing in its log says why. The
line sets the process's memory beside the work it did, so a climb can be read:

- `blocks` (live Python objects) or `c_used_mib` rising at quiet points: the
  process keeps something;
- only `c_free_mib` high: the C allocator keeps freed memory. It is an upper
  bound, since glibc still counts pages it has given back;
- `giant_reviews_finished` beside `rss_mib`: whether giant Python files do it.

It measures and changes nothing: no collection, no trim, no setting. It holds
no repository name and no content. A figure that cannot be read is null, never
0, and its name stands in `failed`.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import source_parse

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.memory_log")

INTERVAL_S = 300.0
_MIB = 1024 * 1024


class JobCounts:
    """The jobs running now, and the reviews this process has finished."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.reviews_running = 0
        self.other_jobs_running = 0
        self.reviews_finished = 0
        self.giant_reviews_finished = 0

    def run(self, handler: Callable[[Any], Any], event: Any, *, review: bool) -> Any:
        """`handler(event)`, counted. A review counts as finished when it was
        dispatched: a duplicate or superseded delivery reviewed nothing."""
        self._add(review, 1)
        source_parse.take_giant_mark()
        finished = False
        try:
            result = handler(event)
            finished = review and isinstance(result, dict) and bool(result.get("dispatched"))
            return result
        finally:
            giant = source_parse.take_giant_mark()
            self._add(review, -1, finished=finished, giant=giant)

    def _add(
        self, review: bool, change: int, *, finished: bool = False, giant: bool = False,
    ) -> None:
        with self._lock:
            if review:
                self.reviews_running += change
            else:
                self.other_jobs_running += change
            self.reviews_finished += finished
            self.giant_reviews_finished += finished and giant

    def fields(self) -> dict[str, int]:
        with self._lock:
            return {
                "uptime_s": int(time.monotonic() - self.started_at),
                "reviews_running": self.reviews_running,
                "reviews_finished": self.reviews_finished,
                "giant_reviews_finished": self.giant_reviews_finished,
                "other_jobs_running": self.other_jobs_running,
            }


class _Mallinfo2(ctypes.Structure):
    """`struct mallinfo2` of glibc 2.33 and later."""

    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd",
        "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
    )]


def _rss_mib() -> dict[str, float]:
    """This process only. The pod's own figure counts the analyzer child too."""
    with open("/proc/self/statm", encoding="ascii") as statm:
        pages = int(statm.read().split()[1])
    return {"rss_mib": round(pages * os.sysconf("SC_PAGE_SIZE") / _MIB, 1)}


def _allocator_mib() -> dict[str, float]:
    call = ctypes.CDLL(None).mallinfo2
    call.restype = _Mallinfo2
    info = call()
    return {
        "c_used_mib": round(info.uordblks / _MIB, 1),
        "c_free_mib": round(info.fordblks / _MIB, 1),
        "c_large_mib": round(info.hblkhd / _MIB, 1),
    }


# Name of the reading, its fields, and how to read them.
_READINGS: tuple[tuple[str, tuple[str, ...], Callable[[], dict[str, Any]]], ...] = (
    ("rss", ("rss_mib",), _rss_mib),
    ("blocks", ("blocks",), lambda: {"blocks": sys.getallocatedblocks()}),
    ("allocator", ("c_used_mib", "c_free_mib", "c_large_mib"), _allocator_mib),
    ("threads", ("threads",), lambda: {"threads": threading.active_count()}),
)


def log_memory_once(counts: JobCounts) -> None:
    fields: dict[str, Any] = dict(counts.fields())
    failed: list[str] = []
    for name, keys, read in _READINGS:
        try:
            fields.update(read())
        except Exception:  # noqa: BLE001 - said in the line: a failed figure must not cost the others
            fields.update(dict.fromkeys(keys))
            failed.append(name)
    log.info("consumer_memory", extra={**fields, "failed": ",".join(failed)})


def memory_log_loop(counts: JobCounts, stop: threading.Event) -> None:
    """Thread body: a line at the start, then one every `INTERVAL_S`."""
    while not stop.is_set():
        try:
            log_memory_once(counts)
        except Exception as error:  # noqa: BLE001 - a figure is never worth a worker
            log.warning("consumer_memory_failed", extra={"kind": type(error).__name__})
        stop.wait(INTERVAL_S)
