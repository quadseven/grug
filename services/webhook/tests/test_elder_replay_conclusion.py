"""grug#2017: a replayed Elder review concludes its check from the review state.

A consumer killed after Elder posted its review, but before the check
concluded, hands the job back to the queue. The redelivery finds the review
on the head and concludes the check from it instead of reviewing again
(grug#1275). It used to conclude `neutral` for every review that was not
`CHANGES_REQUESTED`, so a head Elder approved showed a neutral check, and a
merge gate that requires Elder `success` read the review as missing.

Under ADR-0028 an `APPROVED` review is posted only by a read-and-clean,
non-degraded run on the current head, so the replay concludes `success`
for it. A `COMMENT` (degraded, superseded, no diff) or a dismissed review
keeps `neutral`, and only the Grug App's review on this exact head counts.
"""
from __future__ import annotations

from typing import Any

import pytest
import rerun

_HEAD = "ed4dbbf4" + "0" * 32
_OLD = "86335328" + "0" * 32
_FIRST_RECEIVED = 1_765_000_000.0  # 2025-12-06T05:46:40Z
_AFTER = "2025-12-06T06:00:00Z"
_TAG = rerun._REVIEW_PERSONA_TAG.format("elder")
_OWNER = "acme"
_REPO = "widgets"
_PR = 12


def _review(state: str, *, commit: str = _HEAD, login: str = "grug-app[bot]") -> dict[str, Any]:
    return {
        "id": 1,
        "state": state,
        "commit_id": commit,
        "user": {"login": login},
        "body": f"{_TAG}\nreview body",
        "submitted_at": _AFTER,
        "html_url": "https://github.example/review/1",
    }


def _replay(
    monkeypatch, reviews: list[dict[str, Any]],
    checks: list[dict[str, Any]] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    completed: list[dict[str, Any]] = []
    monkeypatch.setattr(rerun, "with_install_token_retry", lambda _id, fn: fn("tok"))
    monkeypatch.setattr(rerun, "list_check_runs_for_ref", lambda *a, **k: checks or [])
    monkeypatch.setattr(rerun, "list_reviews", lambda *a, **k: reviews)
    monkeypatch.setattr(rerun, "is_grug", lambda login: login == "grug-app[bot]")

    def _complete(**kwargs: Any) -> bool:
        completed.append(kwargs)
        return True

    monkeypatch.setattr(rerun, "_complete_elder_check_open", _complete)
    status = rerun._replayed_review_status(
        install_id=7, owner=_OWNER, repo_name=_REPO, pr_number=_PR,
        head_sha=_HEAD, receive_count=2, first_received_at=_FIRST_RECEIVED,
    )
    return status, completed


def test_approved_review_concludes_success(monkeypatch):
    """The ed4dbbf4 case: an approved head must not conclude neutral."""
    status, completed = _replay(monkeypatch, [_review("APPROVED")])
    assert status == "replay_review_posted"
    assert len(completed) == 1
    assert completed[0]["conclusion"] == "success"
    assert completed[0]["title"] == "Elder clear - review posted before restart"
    assert "It approved this commit." in completed[0]["summary"]


@pytest.mark.parametrize(
    "state, conclusion, title",
    [
        ("CHANGES_REQUESTED", "failure", "Elder requested changes"),
        ("COMMENTED", "neutral", "Elder review posted"),
        ("DISMISSED", "neutral", "Elder review posted"),
    ],
)
def test_other_review_states_keep_their_conclusion(monkeypatch, state, conclusion, title):
    status, completed = _replay(monkeypatch, [_review(state)])
    assert status == "replay_review_posted"
    assert completed[0]["conclusion"] == conclusion
    assert completed[0]["title"] == title


def test_approval_on_an_older_commit_does_not_count(monkeypatch):
    status, completed = _replay(monkeypatch, [_review("APPROVED", commit=_OLD)])
    assert status is None
    assert completed == []


def test_approval_from_another_reviewer_does_not_count(monkeypatch):
    status, completed = _replay(monkeypatch, [_review("APPROVED", login="someone")])
    assert status is None
    assert completed == []


def test_newest_elder_review_on_the_head_decides(monkeypatch):
    """A block after an approval on the same head is the standing verdict."""
    reviews = [_review("APPROVED"), _review("CHANGES_REQUESTED")]
    _status, completed = _replay(monkeypatch, reviews)
    assert completed[0]["conclusion"] == "failure"


def test_scheduled_rerun_check_runs_the_review_again(monkeypatch):
    """#2120: Tier-1 may post a comment review before the deep arm fails.
    The pending re-run check is the later word, so the redelivery must
    review again instead of concluding neutral from that comment."""
    pending = {
        "id": 9, "name": "Grug - Elder", "status": "in_progress",
        "conclusion": None,
        "external_id": f"grug-cr:{_OWNER}/{_REPO}#{_PR}:{_HEAD}",
        "app": {"slug": "grug-app[bot]"},
        "started_at": _AFTER,
        "output": {"summary": "re-run\n\n<!-- grug:elder-rerun-scheduled -->"},
    }
    status, completed = _replay(monkeypatch, [_review("COMMENTED")], [pending])
    assert status is None
    assert completed == []
