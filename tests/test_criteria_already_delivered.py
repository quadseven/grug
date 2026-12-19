"""grug#2016: criteria delivered by another merged PR are already met.

A linked criterion ticked with `Done: #<other merged PR>` (or a SHA) is
already satisfied by that merged PR, so it must not be counted as an
unmet runtime criterion that triggers an intent-mismatch finding.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "services" / "_shared"))  # noqa: E402

from personas.code_reviewer.criteria_coverage import (  # noqa: E402
    LinkedCriterion,
    _already_delivered_by_other_pr,
    _state_criteria,
)


class TestAlreadyDeliveredByOtherPr:
    def test_done_with_issue_number(self):
        assert _already_delivered_by_other_pr("Done: #8850") is True

    def test_done_with_sha(self):
        assert _already_delivered_by_other_pr("Done: 566bd62b1") is True

    def test_done_case_insensitive(self):
        assert _already_delivered_by_other_pr("done: #8850") is True
        assert _already_delivered_by_other_pr("DONE: #8850") is True

    def test_done_with_extra_text(self):
        assert _already_delivered_by_other_pr("Done: #8850 and nothing else") is True

    def test_no_done_prefix(self):
        assert _already_delivered_by_other_pr("#8850") is False
        assert _already_delivered_by_other_pr("Fixed #8850") is False

    def test_empty_string(self):
        assert _already_delivered_by_other_pr("") is False

    def test_none(self):
        assert _already_delivered_by_other_pr(None) is False


class TestStateCriteriaExcludesAlreadyDelivered:
    def _criterion(self, text: str, issue: int = 1, number: int = 1) -> LinkedCriterion:
        return LinkedCriterion(issue=issue, number=number, text=text)

    def test_criterion_done_with_issue_is_excluded(self):
        criteria = (
            self._criterion("Done: #8850", issue=2016, number=1),
            self._criterion("the helper writes a row", issue=2016, number=2),
        )
        state = _state_criteria(criteria, ())
        texts = [c.text for c in state]
        assert "Done: #8850" not in texts
        assert "the helper writes a row" in texts

    def test_criterion_done_with_sha_is_excluded(self):
        criteria = (
            self._criterion("Done: 566bd62b1", issue=2016, number=1),
            self._criterion("the helper writes a row", issue=2016, number=2),
        )
        state = _state_criteria(criteria, ())
        texts = [c.text for c in state]
        assert "Done: 566bd62b1" not in texts
        assert "the helper writes a row" in texts

    def test_criterion_without_done_is_kept(self):
        criteria = (
            self._criterion("the helper writes a row", issue=2016, number=1),
            self._criterion("the guard rejects bad input", issue=2016, number=2),
        )
        state = _state_criteria(criteria, ())
        assert len(state) == 2

    def test_all_done_criteria_excluded(self):
        criteria = (
            self._criterion("Done: #8850", issue=2016, number=1),
            self._criterion("Done: 566bd62b1", issue=2016, number=2),
            self._criterion("Done: #9371", issue=2016, number=3),
        )
        state = _state_criteria(criteria, ())
        assert state == []
