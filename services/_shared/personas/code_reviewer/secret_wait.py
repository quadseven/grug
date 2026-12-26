"""Elder's approval waits for the judge's verdict on a secret finding.

THE RULE. Guard judges secret findings on the in-cluster judge only. While
one of them on a head has no verdict, Elder does not approve that head.

HOW THE TWO MEET. Guard and Elder are separate jobs and any of them can
finish first, a repeated Guard run included. So every Guard check says by
itself, in a hidden mark, what its run knows (`Knows`):

- `waits`: a secret finding has no verdict;
- `judged`: every secret finding has one, or there is none;
- no mark: the run judged nothing (the diff or the scan failed).

The state of a head is what its newest run with a mark says, out of all of
them, superseded ones included. Newest goes by the START of the run, which
the mark carries: a slow run that posts late does not cover a later verdict,
and a run that judged nothing changes nothing.

Elder reads the state right before it approves and once more right after.
Guard reads it after its check is posted: it withdraws the approvals of a
waiting head, and asks for a fresh Elder review when a wait has ended.

A check belongs to a commit and the state to a pull request, so only checks
with this pull request's `external_id` count.

The texts here name no file, no value and no kind of secret.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar

import httpx

from github_app_auth import get_app_id, with_install_token_retry
from github_checks_client import list_named_check_runs
from personas.tribe import CHECK_GUARD

AWAITING_NOTE = (
    "A security finding awaits its judge; this review gives no approval yet. "
    "Re-run Guard's check, or push, to ask the judge again."
)
UNREAD_NOTE = (
    "The checks of this head could not be read; this review gives no approval. "
    "Comment `/grug improve` for a fresh verdict."
)
Knows = Literal["waits", "judged", ""]
# First in the summary: GitHub's size cap cuts a long summary at its end.
_MARK_RE = re.compile(r"<!-- grug:judge (waits|judged) ([0-9T:.+-]+) -->")


def guard_external_id(owner: str, repo: str, pull_number: int, head_sha: str) -> str:
    """The id Guard's check carries: this pull request on this head."""
    return f"grug-guard:{owner}/{repo}#{pull_number}:{head_sha}"


def run_start() -> str:
    """The start of a Guard run, as its mark carries it: UTC, sortable."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def marked_summary(summary: str, knows: Knows, started: str) -> str:
    """Guard's check summary, led by what its run knows about secrets."""
    if not knows:
        return summary
    mark = f"<!-- grug:judge {knows} {started} -->"
    return f"{mark}\n{AWAITING_NOTE}\n\n{summary}" if knows == "waits" else f"{mark}\n{summary}"


@dataclass(frozen=True, order=True)
class _Mark:
    started: str
    waits: bool  # after `started`: of two runs of one instant, the wait counts


@dataclass(frozen=True)
class HeadState:
    """What all Guard runs of one pull request's head say together."""

    marks: tuple[_Mark, ...]

    @classmethod
    def read(cls, runs: Iterable[dict[str, Any]], external_id: str) -> HeadState:
        marks = []
        for run in runs:
            found = _MARK_RE.match(str((run.get("output") or {}).get("summary") or ""))
            if found and str(run.get("external_id") or "") == external_id:
                marks.append(_Mark(found[2], found[1] == "waits"))
        return cls(tuple(sorted(marks)))

    def including(self, knows: Knows, started: str) -> HeadState:
        """This state with one's own run in it, whether or not its check is
        listed yet."""
        own = _Mark(started, knows == "waits")
        return self if not knows or own in self.marks else HeadState(tuple(sorted((*self.marks, own))))

    @property
    def waits(self) -> bool:
        return bool(self.marks) and self.marks[-1].waits

    @property
    def ended_wait(self) -> str:
        """The start of the last wait, when a later verdict has ended it, or
        "". Every Guard run after that verdict sees it too, so a request for
        a fresh review that got lost is made again."""
        waits = [mark.started for mark in self.marks if mark.waits]
        return waits[-1] if waits and not self.waits else ""


_T = TypeVar("_T")
_PAUSES_SECONDS = (1.0, 3.0)


def with_retries(call: Callable[[], _T]) -> _T:
    """`call()`, tried up to three times over a GitHub 5xx or a lost
    connection. Any other answer (a 401, a 403, a 404) is final."""
    for pause in _PAUSES_SECONDS:
        try:
            return call()
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500:
                raise
        except httpx.TransportError:
            pass
        time.sleep(pause)
    return call()


def read_head_state(
    installation_id: int, owner: str, repo: str, pull_number: int, head_sha: str,
) -> HeadState:
    """The state of one pull request's head, read fresh: the one reading that
    Guard and Elder share. Raises when GitHub does not answer."""
    runs = with_retries(lambda: with_install_token_retry(
        installation_id,
        lambda token: list_named_check_runs(
            token, owner, repo, head_sha, name=CHECK_GUARD, app_id=str(get_app_id()),
        ),
    ))
    return HeadState.read(runs or (), guard_external_id(owner, repo, pull_number, head_sha))
