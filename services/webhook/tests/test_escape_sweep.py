import json

import pytest
from escape_sweep import main


def _snapshot():
    return {
        "repo": "example/project",
        "as_of": "2026-11-15T00:00:00Z",
        "pulls": [
            {
                "number": 10,
                "merged_at": "2026-10-01T00:00:00Z",
                "files": ["src/task.py"],
            },
            {
                "number": 20,
                "merged_at": "2026-11-01T00:00:00+00:00",
                "files": ["src/task.py"],
                "body": "Fixes regression from #10",
            },
        ],
        "review_evidence": {"10": {"reviews": [], "findings": []}},
    }


def test_preview_emits_only_new_rows_for_this_repository(tmp_path, capsys):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(_snapshot()), encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({
            "repo": "example/other",
            "reviewer": "escape-loop",
            "class": "escape",
            "evidence": "correcting_pr=20",
        }) + "\n",
        encoding="utf-8",
    )
    argv = [str(snapshot), "--ledger", str(ledger)]

    assert main(argv) == 0
    output = capsys.readouterr().out
    row = json.loads(output)
    assert (row["pr"], row["finding"], row["ts"]) == (
        10, "not-reviewed", "2026-11-01T00:00:00+00:00",
    )
    assert row["evidence"].startswith("correcting_pr=20 ")

    ledger.write_text(ledger.read_text(encoding="utf-8") + output, encoding="utf-8")
    assert main(argv) == 0
    assert capsys.readouterr().out == ""


def test_missing_coverage_and_future_corrections_do_not_emit_rows(tmp_path, capsys):
    data = _snapshot()
    future = {**data["pulls"][1], "number": 21, "merged_at": "2026-11-16T00:00:00Z"}
    data["pulls"].append(future)
    data["review_evidence"] = {}
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Corrections without review evidence: 20" in captured.err

    data["review_evidence"] = _snapshot()["review_evidence"]
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    assert json.loads(capsys.readouterr().out)["evidence"].startswith("correcting_pr=20 ")


def test_seen_paths_use_captured_review_scope(tmp_path, capsys):
    data = _snapshot()
    data["review_evidence"]["10"]["reviews"] = [
        {"source": "elder", "seen_paths": ["src/task.py"]},
    ]
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    assert json.loads(capsys.readouterr().out)["finding"] == "seen-not-flagged"


def test_defect_path_keeps_unrelated_review_from_counting_as_seen(tmp_path, capsys):
    data = _snapshot()
    for pull in data["pulls"]:
        pull["files"].append("src/unrelated.py")
    data["review_evidence"]["10"]["reviews"] = [
        {"source": "elder", "seen_paths": ["src/unrelated.py"]},
    ]
    data["defect_paths"] = {"20": ["src/task.py"]}
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")

    assert main([str(snapshot)]) == 0
    assert json.loads(capsys.readouterr().out)["finding"] == "not-seen"

    data["defect_paths"] = {"20": ["src/never-changed.py"]}
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([str(snapshot)])
    assert exc.value.code == 2


def test_invalid_path_list_fails_before_emitting_rows(tmp_path, capsys):
    data = _snapshot()
    data["pulls"][0]["files"] = "src/task.py"
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([str(snapshot)])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "files must be an array of strings" in captured.err


def _unlinked_snapshot():
    data = _snapshot()
    data["pulls"][1]["body"] = "The parser crashed on empty input."
    return data


def test_adjudicated_origin_emits_an_adjudicated_row(tmp_path, capsys):
    """An unlinked correction emits a row only once an adjudicator names its origin (#1568)."""
    data = _unlinked_snapshot()
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    assert capsys.readouterr().out == ""

    data["adjudicated_origins"] = {"20": {"origin": 10, "reason": "10 added the crash"}}
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["pr"], row["finding"]) == (10, "not-reviewed")
    assert row["evidence"] == "correcting_pr=20 link=adjudicated"


@pytest.mark.parametrize("adjudicated", [
    {"20": {"origin": 10}},
    {"20": {"origin": 10, "reason": ""}},
    {"20": {"origin": True, "reason": "a boolean is not a PR number"}},
    {"20": {"origin": 20, "reason": "a PR cannot be its own origin"}},
    {"x": {"origin": 10, "reason": "key must be a PR number"}},
    [20, 10],
])
def test_invalid_adjudication_fails_before_emitting_rows(tmp_path, capsys, adjudicated):
    data = _unlinked_snapshot()
    data["adjudicated_origins"] = adjudicated
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([str(snapshot)])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


def test_adjudication_cannot_override_an_explicit_link(tmp_path, capsys):
    data = _snapshot()
    data["pulls"].insert(0, {"number": 5, "merged_at": "2026-09-01T00:00:00Z", "files": ["src/task.py"]})
    data["adjudicated_origins"] = {"20": {"origin": 5, "reason": "disagrees with the body link"}}
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([str(snapshot)])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


def test_an_excluded_origin_still_gets_the_row_of_its_correction(tmp_path, capsys):
    """An excluded candidate has no row of its own, but its corrections do."""
    data = _snapshot()
    data["excluded_corrections"] = {"10": "a new feature, not a correction"}
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["pr"], row["evidence"].split()[0]) == (10, "correcting_pr=20")

    data["excluded_corrections"] = {"20": "a planned rollback"}
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    assert main([str(snapshot)]) == 0
    assert capsys.readouterr().out == ""
