"""The consumer's memory line (#2232): it comes in any case, says what it
could not read, and never ends or delays a worker. The fields are the
ticket's."""

from __future__ import annotations

import logging
import threading

import memory_log
import pytest
import source_parse

_FIELDS = {
    "uptime_s", "reviews_running", "reviews_finished", "giant_reviews_finished",
    "other_jobs_running", "rss_mib", "blocks", "c_used_mib", "c_free_mib", "c_large_mib",
    "threads", "failed",
}


def _line(caplog, counts) -> logging.LogRecord:
    caplog.clear()
    with caplog.at_level("INFO"):
        memory_log.log_memory_once(counts)
    record, = [r for r in caplog.records if r.msg == "consumer_memory"]
    return record


def test_the_line_comes_with_nothing_running(caplog):
    record = _line(caplog, memory_log.JobCounts())
    extra = set(vars(record)) - set(vars(logging.makeLogRecord({}))) - {"message", "asctime"}
    assert extra == _FIELDS
    assert (record.reviews_running, record.other_jobs_running) == (0, 0)
    assert record.rss_mib > 1 and record.blocks > 1 and record.threads >= 1


def test_the_line_comes_with_four_reviews_running(caplog):
    counts = memory_log.JobCounts()
    inside, release = threading.Barrier(5), threading.Event()

    def review(event):
        if event == "giant":
            source_parse.mark_giant_review()
        inside.wait(5)
        release.wait(5)
        return {"dispatched": 1}

    workers = [
        threading.Thread(target=counts.run, args=(review, event), kwargs={"review": True})
        for event in ("giant", "a", "b", "c")
    ]
    for worker in workers:
        worker.start()
    inside.wait(5)
    try:
        record = _line(caplog, counts)
        assert (record.reviews_running, record.reviews_finished) == (4, 0)
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
    record = _line(caplog, counts)
    assert record.reviews_running == 0
    assert (record.reviews_finished, record.giant_reviews_finished) == (4, 1)


@pytest.mark.parametrize(("handler", "review"), [
    (lambda _e: {"dispatched": 0, "skipped": 1}, True),   # a duplicate reviewed nothing
    (lambda _e: {"dispatched": 1}, False),                # not a review
])
def test_only_a_review_that_ran_counts_as_finished(handler, review):
    counts = memory_log.JobCounts()
    counts.run(handler, None, review=review)
    assert counts.fields()["reviews_finished"] == 0


def test_a_review_that_raises_leaves_no_count_behind():
    counts = memory_log.JobCounts()

    def boom(_event):
        source_parse.mark_giant_review()
        raise RuntimeError("redrive")

    with pytest.raises(RuntimeError):
        counts.run(boom, None, review=True)
    counts.run(lambda _e: {"dispatched": 1}, None, review=True)
    fields = counts.fields()
    assert (fields["reviews_running"], fields["reviews_finished"]) == (0, 1)
    assert fields["giant_reviews_finished"] == 0


def test_a_reading_that_fails_is_one_word_and_null(caplog, monkeypatch):
    def boom():
        raise OSError("no such call")

    monkeypatch.setattr(memory_log, "_READINGS", tuple(
        (name, keys, boom if name == "allocator" else read)
        for name, keys, read in memory_log._READINGS
    ))
    record = _line(caplog, memory_log.JobCounts())
    assert record.failed == "allocator"
    assert (record.c_used_mib, record.c_free_mib, record.c_large_mib) == (None, None, None)
    assert record.rss_mib > 1


def test_the_loop_outlives_a_failing_line_and_ends_with_the_consumer(monkeypatch, caplog):
    stop = threading.Event()
    calls: list[int] = []

    def fail(_counts):
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        raise RuntimeError("broken")

    monkeypatch.setattr(memory_log, "log_memory_once", fail)
    monkeypatch.setattr(memory_log, "INTERVAL_S", 0.001)
    loop = threading.Thread(
        target=memory_log.memory_log_loop, args=(memory_log.JobCounts(), stop),
    )
    loop.start()
    loop.join(5)
    assert not loop.is_alive() and len(calls) == 2


def test_the_line_comes_every_five_minutes():
    assert memory_log.INTERVAL_S == 300.0
