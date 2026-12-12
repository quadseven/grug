"""Failing-first tests for null root_created in comment nudge (grug#2099)."""

from __future__ import annotations

from datetime import datetime, timezone

from personas.pulse.comment_nudge import find_stale_threads

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _thread(root_id, root_created):
    return {
        "root_id": root_id,
        "root_body": "Fix the null deref",
        "root_created": root_created,
        "root_author": "grug-tribe[bot]",
        "pr_author": "author",
        "replies": [],
    }


def test_a_null_root_created_is_skipped():
    threads = [_thread(1, None)]
    assert find_stale_threads(threads, now=NOW) == []


def test_a_null_root_created_does_not_hide_other_stale_threads():
    threads = [
        _thread(1, None),
        _thread(2, "2026-12-01T12:00:00Z"),
    ]
    out = find_stale_threads(threads, now=NOW)
    assert len(out) == 1
    assert out[0]["root_id"] == 2


def test_readable_and_unreadable_times_keep_their_meaning():
    threads = [
        _thread(1, "2026-12-01T12:00:00Z"),
        _thread(2, "2026-12-09T11:00:00Z"),
        _thread(3, "junk"),
        _thread(4, ""),
    ]
    out = find_stale_threads(threads, now=NOW)
    assert len(out) == 1
    assert out[0]["root_id"] == 1
