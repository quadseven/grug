from __future__ import annotations

import shutil

import pytest
import guard_sast_counts
from guard_sast_counts import _COVERAGE_LOG_LINES, measure, measure_scan_gate
from personas.code_reviewer import sast
from personas.code_reviewer.persona import Finding
from sast_candidate_counts import load_planted

DIGEST = "sha256:" + "a" * 64

# The engine pin the measurement is comparable against: services/Dockerfile's
# OPENGREP_VERSION, also installed by check.python.yml. Bump them together,
# and re-record docs/RUNBOOK.md's Guard SAST measurement entry when they move.
PINNED_OPENGREP = "1.27.1"


def _paths():
    planted = load_planted()
    return [path for path, _ in planted.values()]


def _scanner(scanned=None, *, version=None):
    def scan(hunks, *, file_contents, engine, scan_report):
        assert engine == "opengrep"
        assert len(hunks) == len(file_contents)
        paths = set(file_contents) if scanned is None else set(scanned)
        report = {"paths": {"scanned": [f"/scan/{path}" for path in paths]}}
        if version is not None:
            report["version"] = version
        scan_report(report, "/scan/", set(file_contents))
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
    report = measure(DIGEST, engine_version="1.27.1", scanner=_scanner(), judge=_judge)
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
        measure(DIGEST, engine_version="1.27.1", scanner=_scanner(scanned), judge=_judge)


def test_judge_outage_refuses_a_false_zero_count():
    def outage(*args, judge_status, **kwargs):
        judge_status(False)
        return ()

    with pytest.raises(RuntimeError, match="did not complete"):
        measure(DIGEST, engine_version="1.27.1", scanner=_scanner(), judge=outage)


def test_a_completed_all_suppressed_verdict_is_a_real_zero():
    def suppressed(*args, judge_status, **kwargs):
        judge_status(True)
        return ()

    report = measure(DIGEST, engine_version="1.27.1", scanner=_scanner(), judge=suppressed)
    assert all(row["guard_findings"] == 0 for row in report["counts"].values())


def test_judge_status_seam_reports_a_failed_batch(monkeypatch):
    monkeypatch.setattr(sast, "_cave_judge_config", lambda: None)
    monkeypatch.setattr(sast, "_judge_batch", lambda *args, **kwargs: ((), False, 1))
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
        measure("latest", engine_version="1.27.1", scanner=_scanner(), judge=_judge)


# --- scan gate only: the half a source checkout or CI can measure ----------


def test_scan_gate_reports_candidates_per_planted_file():
    report = measure_scan_gate(scanner=_scanner(), engine_version="1.27.1")
    assert report["mode"] == "scan-gate"
    assert report["counts"] == {
        "python": {"planted": 2, "candidates": 2},
        "yaml": {"planted": 3, "candidates": 3},
        "swift": {"planted": 6, "candidates": 6},
    }
    assert report["swift_paths_scanned"] == sorted(
        path for path in _paths() if path.endswith(".swift")
    )
    assert report["unscanned_files"] == []
    assert set(report["coverage_log_lines"].values()) == {0}


def test_scan_gate_refuses_an_unscanned_swift_file():
    scanned = set(_paths()) - {"Sources/Files.swift"}
    with pytest.raises(RuntimeError, match="did not scan every planted file"):
        measure_scan_gate(scanner=_scanner(scanned), engine_version="1.27.1")


def test_scan_gate_counts_the_silent_coverage_lines_during_a_scan():
    """The box-2 evidence is the LINE COUNT in the report, not just the
    coverage refusal: the counter must actually see the sast.py warnings
    when they fire, and leave the sibling line at zero."""

    def noisy_scan(hunks, *, file_contents, engine, scan_report):
        scan_report(
            {"paths": {"scanned": [f"/scan/{path}" for path in file_contents]}},
            "/scan/",
            set(file_contents),
        )
        sast.log.warning(
            "sast_opengrep_files_not_scanned",
            extra={"count": 1, "staged": 1, "files": ["Sources/Hasher.swift"]},
        )
        return tuple(
            sast.Candidate("sample", path, 1, "sample") for path in file_contents
        )

    report = measure_scan_gate(scanner=noisy_scan, engine_version="1.27.1")
    assert report["coverage_log_lines"] == {
        "sast_opengrep_files_unscanned": 0,
        "sast_opengrep_files_not_scanned": 1,
    }


def test_scan_gate_refuses_a_record_without_an_engine_version(monkeypatch):
    monkeypatch.setattr(guard_sast_counts, "_engine_version", lambda: None)
    with pytest.raises(RuntimeError, match="engine version"):
        measure_scan_gate(scanner=_scanner())


def test_scan_gate_refuses_a_real_scan_without_a_reported_engine_version(monkeypatch):
    monkeypatch.setattr(guard_sast_counts.shutil, "which", lambda _name: "/fake/opengrep")
    monkeypatch.setattr(guard_sast_counts, "scan_candidates", _scanner())
    with pytest.raises(RuntimeError, match="engine version"):
        measure_scan_gate()


def test_scan_gate_real_scan_reads_the_engine_version_from_its_report(monkeypatch):
    monkeypatch.setattr(guard_sast_counts.shutil, "which", lambda _name: "/fake/opengrep")
    monkeypatch.setattr(guard_sast_counts, "scan_candidates", _scanner(version="9.9.9"))
    report = measure_scan_gate()
    assert report["opengrep_version"] == "9.9.9"
    assert report["counts"] == {
        "python": {"planted": 2, "candidates": 2},
        "yaml": {"planted": 3, "candidates": 3},
        "swift": {"planted": 6, "candidates": 6},
    }


@pytest.mark.skipif(shutil.which("opengrep") is None, reason="no opengrep on PATH")
def test_scan_gate_through_the_real_engine_matches_the_recorded_numbers():
    """The repo-side proof for the Swift-coverage acceptance box: the REAL
    scan gate (`scan_candidates` -> opengrep -> the vendored rules) over the
    planted corpus, with no judge involved. The numbers are recorded in
    docs/RUNBOOK.md's Guard SAST measurement entry - when a rule, runner or
    engine change moves them, that record is re-recorded in the same change.
    """
    report = measure_scan_gate()
    assert report["opengrep_version"] == PINNED_OPENGREP, (
        "the engine pin moved - re-record docs/RUNBOOK.md's Guard SAST "
        "measurement entry together with the pin bump"
    )
    assert report["counts"] == {
        "python": {"planted": 2, "candidates": 2},
        "yaml": {"planted": 3, "candidates": 3},
        "swift": {"planted": 6, "candidates": 6},
    }, (
        f"planted scan-gate catch changed ({report['counts']}) - re-record "
        f"docs/RUNBOOK.md's Guard SAST measurement entry"
    )
    assert report["swift_paths_scanned"] == sorted(
        path for path in _paths() if path.endswith(".swift")
    )
    assert report["unscanned_files"] == []
    assert report["coverage_log_lines"] == {name: 0 for name in _COVERAGE_LOG_LINES}


def test_measure_refuses_a_report_without_an_engine_version(monkeypatch):
    monkeypatch.setattr(guard_sast_counts, "_engine_version", lambda: None)
    with pytest.raises(RuntimeError, match="engine version"):
        measure(DIGEST, scanner=_scanner(), judge=_judge)
