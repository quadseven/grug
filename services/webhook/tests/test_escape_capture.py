"""A capture must not turn unknown review coverage into a clean review."""

from datetime import UTC, datetime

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
