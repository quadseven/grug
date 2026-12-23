"""Parse Python source without letting giant files fill the process (#2232).

A syntax tree takes about 70 times the size of its source, and four reviews
share one consumer process. A source over `GIANT_SOURCE_CHARS` is therefore
parsed by one thread at a time, and its tree never outlives the call that
reads it. An ordinary source is parsed at once and takes no lock.

"Too large" and "not parsed" mean UNKNOWN, NEVER CLEAN: a caller that gets
`ParseNotRun`, or that skips a file on `is_giant`, has learned nothing about
the file and must say so instead of reporting it as checked.
"""

from __future__ import annotations

import ast
import logging
import os
import threading
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.source_parse")

T = TypeVar("T")

# Measured: a parse peaks near 29 MiB at this size and near 174 MiB at
# 2.6 MiB, so four at once stay near 115 MiB instead of 700. The largest
# hand-written Python files in ordinary repositories are about 350 KiB.
GIANT_SOURCE_CHARS = 512 * 1024

# How long a thread waits for another giant parse. At most three are ahead of
# it, each a few seconds long, and a review has 800s in all.
GIANT_PARSE_WAIT_S = 30.0

_GIANT_PARSE = threading.Lock()

# Every giant parse runs on this one thread. The C allocator keeps an arena per
# thread, and a parse leaves its arena large: measured with four reviews of a
# 2.6 MiB file, one parse at a time but on four threads still left 312 MiB.
_GIANT_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="giant-parse")


class ParseNotRun(Exception):
    """The source was not parsed. Nothing is known about it: not clean, not
    broken. Deliberately no SyntaxError or ValueError, which callers read as
    "this file does not parse"."""


def is_giant(source: str) -> bool:
    return len(source) > GIANT_SOURCE_CHARS


# Whether the review running on this thread carried a giant Python file. The
# consumer's memory line counts such reviews.
_REVIEW = threading.local()


def mark_giant_review() -> None:
    _REVIEW.giant = True


def take_giant_mark() -> bool:
    """Read and clear this thread's mark."""
    giant = getattr(_REVIEW, "giant", False)
    _REVIEW.giant = False
    return giant


def too_large(path: str, chars: int) -> str:
    """The reason a review gives for a file it did not parse."""
    return (
        f"`{path}` was not parsed: {chars // 1024} KiB, over the "
        f"{GIANT_SOURCE_CHARS // 1024} KiB limit"
    )


def with_parsed(source: str, read: Callable[[ast.Module], T], *, path: str = "") -> T:
    """`read(tree)` for `source`. The result must not hold on to the tree.

    Raises SyntaxError or ValueError as `ast.parse` does, and `ParseNotRun`
    when the source is giant and other giant parses kept it waiting."""
    if not is_giant(source):
        return read(ast.parse(source))
    if not _GIANT_PARSE.acquire(timeout=GIANT_PARSE_WAIT_S):
        log.warning(
            "giant_source_parse_not_run",
            extra={"path": path, "chars": len(source), "wait_s": GIANT_PARSE_WAIT_S},
        )
        raise ParseNotRun(f"{len(source)} characters, waited {GIANT_PARSE_WAIT_S:.0f}s")
    try:
        return _GIANT_THREAD.submit(_read_tree, source, read).result()
    finally:
        _GIANT_PARSE.release()


def _read_tree(source: str, read: Callable[[ast.Module], T]) -> T:
    """In frames of its own, so the tree is gone when this returns or raises."""
    try:
        return read(ast.parse(source))
    except BaseException as error:
        # A traceback keeps the frames of `read`, and with them the tree, for
        # as long as somebody holds the error.
        traceback.clear_frames(error.__traceback__)
        raise
