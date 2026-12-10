"""Tests for `rerun._parse_github_time` zone handling (#2090).

A GitHub timestamp that carries no zone must read as UTC, matching
`delivery_replay._parse_dt`: `datetime.fromisoformat` returns a naive
datetime, and `.timestamp()` on a naive datetime would use the process
local zone.
"""
from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

import rerun

UTC_NOON_2026_12_09 = 1796817600.0


@contextmanager
def _eastern_zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run the block under TZ=America/New_York, then restore the process zone.

    `monkeypatch.undo()` in the `finally` restores the environment; the
    `time.tzset()` after it reapplies the original local zone.
    """
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        yield
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_time_with_no_zone_reads_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    with _eastern_zone(monkeypatch):
        assert rerun._parse_github_time("2026-12-09T12:00:00") == UTC_NOON_2026_12_09


def test_a_zulu_time_reads_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    with _eastern_zone(monkeypatch):
        assert rerun._parse_github_time("2026-12-09T12:00:00Z") == UTC_NOON_2026_12_09


def test_an_unusable_value_is_none() -> None:
    assert rerun._parse_github_time(None) is None
    assert rerun._parse_github_time("") is None
    assert rerun._parse_github_time("not a time") is None
