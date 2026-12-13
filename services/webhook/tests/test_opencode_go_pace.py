"""The OpenCode Go pace meter: the line, the reading and its cache."""
from __future__ import annotations

import datetime as dt

import httpx
import opencode_go_pace as pace
import pytest

_NOW = dt.datetime(2026, 12, 7, 17, 0, tzinfo=dt.timezone.utc).timestamp()


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _answer(weekly: float, monthly: float, *, week_left: float, month_left: float) -> dict:
    return {"usage": {
        "rolling": {"status": "ok", "percent": 1, "resetsAt": _iso(_NOW + 3600)},
        "weekly": {"status": "ok", "percent": weekly, "resetsAt": _iso(_NOW + week_left)},
        "monthly": {"status": "ok", "percent": monthly, "resetsAt": _iso(_NOW + month_left)},
    }}


@pytest.mark.parametrize(("elapsed", "line"), [
    (0.0, 5.0), (0.02, 5.0), (0.3, 30.0), (0.7, 70.0), (pace.FINAL_FROM, 100.0 * pace.FINAL_FROM),
])
def test_the_line_is_the_even_elapsed_share_with_a_small_floor(elapsed, line) -> None:
    assert pace.pace_line(elapsed) == pytest.approx(line)


def test_the_line_rises_to_full_in_the_final_stretch_and_then_lifts() -> None:
    middle = (pace.FINAL_FROM + pace.RAMP_TO) / 2
    base = 100.0 * pace.FINAL_FROM
    assert pace.pace_line(middle) == pytest.approx(base + (100.0 - base) / 2)
    assert pace.pace_line(pace.RAMP_TO) is None


def test_the_reading_of_2026_12_13_is_over_the_even_line() -> None:
    """The live account at 16:00Z: 73% of the month used, 51% gone. The old
    25-point lead put the line at 76 and let Grug keep spending."""
    month = 30 * 86400
    readings = pace.read_windows(
        _answer(95, 73, week_left=0.3 * 86400, month_left=0.49 * month), _NOW,
    )
    monthly = next(r for r in readings if r.name == "monthly")
    assert monthly.line == pytest.approx(51.0, abs=0.5)
    assert not monthly.under


def test_the_reading_of_2026_12_07_is_under_the_line() -> None:
    """The live account at 16:50Z: 27% of the month used, 30% gone."""
    readings = pace.read_windows(
        _answer(4, 27, week_left=6.3 * 86400, month_left=20.4 * 86400), _NOW,
    )
    monthly = next(r for r in readings if r.name == "monthly")
    assert monthly.line == pytest.approx(32.0, abs=0.5)
    assert all(r.under for r in readings)


def test_one_window_at_its_line_paces_the_account() -> None:
    readings = pace.read_windows(
        _answer(60, 27, week_left=6 * 86400, month_left=20 * 86400), _NOW,
    )
    assert [r.under for r in readings] == [False, True]


@pytest.mark.parametrize("payload", [
    {}, {"usage": {}}, {"usage": {"weekly": {"percent": 1}, "monthly": {"percent": 2}}},
    {"usage": {"weekly": {"percent": True, "resetsAt": _iso(_NOW)},
               "monthly": {"percent": 2, "resetsAt": _iso(_NOW)}}},
])
def test_a_malformed_answer_is_refused(payload) -> None:
    with pytest.raises(ValueError):
        pace.read_windows(payload, _NOW)


class _Fetch:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls = 0

    def __call__(self) -> httpx.Response:
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        request = httpx.Request("GET", pace.USAGE_URL)
        if isinstance(answer, int):
            return httpx.Response(answer, request=request)
        return httpx.Response(200, json=answer, request=request)


def test_the_meter_reads_once_per_ttl() -> None:
    clock = [_NOW]
    under = _answer(4, 27, week_left=6 * 86400, month_left=20 * 86400)
    over = _answer(4, 80, week_left=6 * 86400, month_left=20 * 86400)
    fetch = _Fetch(under, over)
    meter = pace.PaceMeter(fetch, clock=lambda: clock[0])
    assert meter.under_line() and meter.under_line()
    assert fetch.calls == 1
    clock[0] += pace.TTL_SECONDS
    assert not meter.under_line()
    assert fetch.calls == 2


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("down"), 403, {"usage": "nope"},
], ids=["transport", "status", "shape"])
def test_an_unreadable_meter_counts_as_at_the_line_and_retries_sooner(failure) -> None:
    clock = [_NOW]
    under = _answer(4, 27, week_left=6 * 86400, month_left=20 * 86400)
    fetch = _Fetch(failure, under)
    meter = pace.PaceMeter(fetch, clock=lambda: clock[0])
    assert not meter.under_line()
    clock[0] += pace.ERROR_TTL_SECONDS
    assert meter.under_line()
    assert fetch.calls == 2
