from __future__ import annotations

import pytest

from personas.code_reviewer import sast
from personas.code_reviewer.persona import Finding
from guard_sast_counts import measure
from sast_candidate_counts import load_planted

DIGEST = "sha256:" + "a" * 64


def _paths():
    planted = load_planted()
    return [path for path, _ in planted.values()]


def _scanner(scanned=None):
    def scan(hunks, *, file_contents, engine, scan_report):
        assert engine == "opengrep"
        assert len(hunks) == len(file_contents)
        paths = set(file_contents) if scanned is None else set(scanned)
        scan_report(
            {"paths": {"scanned": [f"/scan/{path}" for path in paths]}},
            "/scan/",
            set(file_contents),
        )
        return tuple(
            sast.Candidate("sample", path, 1, "sample")
            for path in file_contents
        )

    return scan


def _judge(candidates, hunks, installation_id, *, judge_status, **_):
    assert len(hunks) == len(_paths())
    assert installation_id == 0
    judge_status(True)
    return tuple(
        Finding(path, 1, "high", "sample", "sample", None)
        for path in (candidate.file for candidate in candidates)
        if path.endswith(("query.py", "x.yml", "AuthService.swift"))
    )


def test_counts_are_per_planted_file_after_the_real_guard_boundaries():
    report = measure(DIGEST, scanner=_scanner(), judge=_judge)
    assert report["counts"] == {
        "python": {"planted": 2, "candidates": 2, "guard_findings": 1},
        "yaml": {"planted": 3, "candidates": 3, "guard_findings": 1},
        "swift": {"planted": 6, "candidates": 6, "guard_findings": 1},
    }
    assert report["image_digest"] == DIGEST
    assert report["swift_paths_scanned"] == sorted(
        path for path in _paths() if path.endswith(".swift")
    )
    assert report["unscanned_files"] == []


def test_an_unscanned_swift_file_refuses_a_report():
    scanned = set(_paths()) - {"Sources/Hasher.swift"}
    with pytest.raises(RuntimeError, match="did not scan every planted file"):
        measure(DIGEST, scanner=_scanner(scanned), judge=_judge)


def test_judge_outage_refuses_a_false_zero_count():
    def outage(*args, judge_status, **kwargs):
        judge_status(False)
        return ()

    with pytest.raises(RuntimeError, match="did not complete"):
        measure(DIGEST, scanner=_scanner(), judge=outage)


def test_a_completed_all_suppressed_verdict_is_a_real_zero():
    def suppressed(*args, judge_status, **kwargs):
        judge_status(True)
        return ()

    report = measure(DIGEST, scanner=_scanner(), judge=suppressed)
    assert all(row["guard_findings"] == 0 for row in report["counts"].values())


def test_judge_status_seam_reports_a_failed_batch(monkeypatch):
    monkeypatch.setattr(sast, "_cave_judge_config", lambda: None)
    monkeypatch.setattr(sast, "_judge_batch", lambda *args, **kwargs: ((), False))
    status = []
    result = sast.judge_candidates(
        (sast.Candidate("sample", "api/query.py", 1, "sample"),),
        (),
        0,
        judge_status=status.append,
    )
    assert result == ()
    assert status == [False]


def test_digest_must_be_immutable():
    with pytest.raises(ValueError, match="full sha256 digest"):
        measure("latest", scanner=_scanner(), judge=_judge)
