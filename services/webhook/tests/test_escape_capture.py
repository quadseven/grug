"""A capture must not turn unknown review coverage into a clean review."""

from datetime import UTC, datetime

import pytest
from escape_capture import capture
from escape_sweep import _plan


def _row(number, merged, updated, *, title="", body=""):
    return {
        "number": number, "title": title, "body": body,
        "merged_at": merged, "updated_at": updated,
        "user": {"login": "agent-sample[bot]", "type": "Bot"},
    }


def test_capture_includes_old_origin_but_refuses_unknown_review_coverage():
    origin = _row(10, "2026-08-01T00:00:00Z", "2026-08-01T00:00:00Z")
    fix = _row(
        20, "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z",
        title="Fix a regression", body="Fixes regression from #10",
    )
    endpoints = {
        "repos/example/project/pulls?state=closed&sort=updated&direction=desc&per_page=100&page=1": [fix],
        "repos/example/project/pulls/20/files?per_page=100&page=1": [{"filename": "src/task.py"}],
        "repos/example/project/pulls/20/commits?per_page=100&page=1": [
            {"commit": {"message": "fix"}},
        ],
        "repos/example/project/pulls/10": origin,
        "repos/example/project/pulls/10/files?per_page=100&page=1": [{"filename": "src/task.py"}],
        "repos/example/project/pulls/10/commits?per_page=100&page=1": [
            {"commit": {"message": "feature"}},
        ],
    }
    snapshot, report = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC), endpoints.__getitem__,
    )
    assert [row["number"] for row in snapshot["pulls"]] == [10, 20]
    assert report["traced_corrections"] == 1
    assert report["candidates_without_explicit_origin_link"] == []
    assert report["origins_without_review_evidence"] == [10]
    assert snapshot["review_evidence"] == {}
    assert snapshot["merged_prs"] == [
        {"number": 20, "merged_at": fix["merged_at"], "author_kind": "agent"},
    ]
    rows, missing = _plan(snapshot, [])
    assert rows == [] and missing == [20]

    evidence = {"10": {"reviews": [], "findings": []}}
    snapshot, report = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC),
        endpoints.__getitem__, review_evidence=evidence,
    )
    rows, missing = _plan(snapshot, [])
    assert missing == []
    assert (rows[0]["pr"], rows[0]["finding"]) == (10, "not-reviewed")
    assert report["origins_without_review_evidence"] == []

    snapshot, report = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC),
        endpoints.__getitem__, excluded_corrections={"20": "planned rollback"},
    )
    rows, missing = _plan(snapshot, [])
    assert rows == [] and missing == []
    assert report["excluded_corrections"] == 1
    assert report["origins_without_review_evidence"] == []


def test_updated_cutoff_stops_before_older_pages():
    recent = _row(
        20, "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z",
        title="Change an API",
    )
    stale = _row(10, "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z")
    calls = []

    def api(endpoint):
        calls.append(endpoint)
        if endpoint.endswith("page=1"):
            return [recent, stale]
        raise AssertionError(f"unexpected extra page: {endpoint}")

    snapshot, report = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC), api,
    )
    assert snapshot["pulls"] == []
    assert report["merged_90d"] == 1
    assert len(calls) == 1


def _unlinked_endpoints():
    origin = _row(10, "2026-08-01T00:00:00Z", "2026-08-01T00:00:00Z")
    fix = _row(
        20, "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z",
        title="Fix a crash on empty input", body="The parser crashed.",
    )
    linked = _row(
        30, "2026-11-03T00:00:00Z", "2026-11-04T00:00:00Z",
        title="Revert the cache", body="Reverts #10",
    )
    base = "repos/example/project/pulls"
    return {
        f"{base}?state=closed&sort=updated&direction=desc&per_page=100&page=1": [linked, fix],
        f"{base}/20/files?per_page=100&page=1": [{"filename": "src/parse.py"}],
        f"{base}/20/commits?per_page=100&page=1": [{"commit": {"message": "fix"}}],
        f"{base}/30/files?per_page=100&page=1": [{"filename": "src/cache.py"}],
        f"{base}/30/commits?per_page=100&page=1": [{"commit": {"message": "revert"}}],
        f"{base}/10": origin,
        f"{base}/10/files?per_page=100&page=1": [
            {"filename": "src/parse.py"}, {"filename": "src/cache.py"},
        ],
        f"{base}/10/commits?per_page=100&page=1": [{"commit": {"message": "feature"}}],
    }


def test_adjudicated_origin_traces_an_unlinked_candidate_into_a_ledger_row():
    """#1568 box 1: unlinked candidates are adjudicated to an origin, then classified.

    The expected link kind `adjudicated` is the marker the 2026-12-04 import
    on #1568 recorded for adjudicated rows; `not-reviewed` follows from the
    runbook rule that two empty evidence arrays confirm no review took place.
    """
    endpoints = _unlinked_endpoints()
    as_of = datetime(2026, 11, 15, tzinfo=UTC)
    _, report = capture("example/project", as_of, endpoints.__getitem__)
    assert report["candidates_without_explicit_origin_link"] == [20]
    assert report["unadjudicated_candidates"] == [20]

    adjudicated = {"20": {"origin": 10, "reason": "10 added the parser path 20 fixed"}}
    snapshot, report = capture(
        "example/project", as_of, endpoints.__getitem__,
        adjudicated_origins=adjudicated,
        review_evidence={"10": {"reviews": [], "findings": []}},
    )
    assert report["unadjudicated_candidates"] == []
    assert report["adjudicated_corrections"] == 1
    assert snapshot["adjudicated_origins"] == adjudicated
    rows, missing = _plan(snapshot, [])
    assert missing == []
    by_correction = {row["evidence"].split()[0]: row for row in rows}
    row = by_correction["correcting_pr=20"]
    assert (row["pr"], row["finding"]) == (10, "not-reviewed")
    assert row["evidence"] == "correcting_pr=20 link=adjudicated"


def test_excluded_candidate_is_not_left_unadjudicated():
    endpoints = _unlinked_endpoints()
    _, report = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC),
        endpoints.__getitem__, excluded_corrections={"20": "a typo fix, no defect"},
    )
    assert report["candidates_without_explicit_origin_link"] == [20]
    assert report["unadjudicated_candidates"] == []


@pytest.mark.parametrize("adjudicated", [
    {"30": {"origin": 10, "reason": "explicit link already names the origin"}},
    {"20": {"origin": 10, "reason": "  "}},
    {"20": {"origin": 20, "reason": "a PR cannot be its own origin"}},
    {"20": {"origin": "10", "reason": "origin must be a number"}},
    {"99": {"origin": 10, "reason": "not a captured candidate"}},
])
def test_capture_refuses_an_invalid_adjudication(adjudicated):
    endpoints = _unlinked_endpoints()
    with pytest.raises(ValueError):
        capture(
            "example/project", datetime(2026, 11, 15, tzinfo=UTC),
            endpoints.__getitem__, adjudicated_origins=adjudicated,
        )


def test_adjudication_reason_is_kept_verbatim():
    """`.strip()` only tests a reason for emptiness; the adjudicator's text,
    spacing, pipes and backticks included, reaches the snapshot unchanged and
    never enters the ledger row's evidence (runbook: keep the snapshot with
    the source evidence)."""
    reason = "  #10 | added `parse()` without the empty-input guard  "
    endpoints = _unlinked_endpoints()
    snapshot, _ = capture(
        "example/project", datetime(2026, 11, 15, tzinfo=UTC),
        endpoints.__getitem__,
        adjudicated_origins={"20": {"origin": 10, "reason": reason}},
        review_evidence={"10": {"reviews": [], "findings": []}},
    )
    assert snapshot["adjudicated_origins"]["20"]["reason"] == reason
    rows, _ = _plan(snapshot, [])
    assert "correcting_pr=20 link=adjudicated" in [row["evidence"] for row in rows]
