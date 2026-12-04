import json

from escape_weekly import main, report


def test_weekly_rate_counts_origin_once_and_splits_authors():
    snapshot = {
        "repo": "example/project",
        "merged_prs": [
            {"number": 10, "merged_at": "2026-11-02T10:00:00Z", "author_kind": "agent"},
            {"number": 11, "merged_at": "2026-11-03T10:00:00Z", "author_kind": "agent"},
            {"number": 12, "merged_at": "2026-11-03T11:00:00Z", "author_kind": "human"},
            {"number": 13, "merged_at": "2026-11-03T12:00:00Z", "author_kind": "unknown"},
            {"number": 14, "merged_at": "2026-11-09T23:30:00-02:00", "author_kind": "human"},
        ],
    }
    ledger = [
        {"repo": "example/project", "reviewer": "escape-loop", "class": "escape",
         "verdict": "accepted", "pr": 10, "evidence": "correcting_pr=20"},
        {"repo": "example/project", "reviewer": "escape-loop", "class": "escape",
         "verdict": "accepted", "pr": 10, "evidence": "correcting_pr=21"},
        {"repo": "example/project", "reviewer": "escape-loop", "class": "escape",
         "verdict": "accepted", "pr": 12, "evidence": "correcting_pr=22"},
        {"repo": "example/other", "reviewer": "escape-loop", "class": "escape",
         "verdict": "accepted", "pr": 11, "evidence": "correcting_pr=23"},
    ]
    row, next_week = report(snapshot, ledger)
    assert row["week_start_utc"] == "2026-11-02"
    assert row["agent"]["merged"] == 2
    assert row["agent"]["escapes"] == 1
    assert row["agent"]["per_100"] == 50.0
    assert row["human"]["per_100"] == 100.0
    assert row["unknown_author_prs"] == 1
    assert next_week["week_start_utc"] == "2026-11-09"
    assert next_week["human"]["merged"] == 1


def test_weekly_cli_combines_stored_and_new_rows(tmp_path, capsys):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({
        "repo": "example/project",
        "merged_prs": [
            {"number": 10, "merged_at": "2026-11-03T00:00:00Z", "author_kind": "agent"},
            {"number": 11, "merged_at": "2026-11-03T00:00:00Z", "author_kind": "agent"},
        ],
    }))
    stored = tmp_path / "stored.jsonl"
    new = tmp_path / "new.jsonl"
    for path, number in ((stored, 10), (new, 11)):
        path.write_text(json.dumps({
            "repo": "example/project", "reviewer": "escape-loop", "class": "escape",
            "verdict": "accepted", "pr": number,
        }) + "\n")

    assert main([str(snapshot), str(stored), str(new)]) == 0
    (week,) = json.loads(capsys.readouterr().out)
    assert week["agent"]["escapes"] == 2
    assert week["agent"]["per_100"] == 100.0
