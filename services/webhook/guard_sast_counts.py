"""Measure planted SAST fixtures at Guard's scan and exploitability gates.

Run inside the deployed consumer image with its immutable digest:

    python guard_sast_counts.py --image-digest sha256:<64 hex> --output /tmp/guard-sast.json

The output is a measurement only when opengrep scanned every planted file and
the model judge returned a complete verdict. An outage exits without a report.

`--scan-only` runs the scan gate alone, without the exploitability judge, so
the same corpus can be measured from a source checkout or CI (no judge
backend needed). Its report records the engine version with the counts; it
is a candidate-count record, not a Guard-finding record.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from personas.code_reviewer import sast as _sast
from personas.code_reviewer.sast import judge_candidates, scan_candidates
from sast_candidate_counts import LANGUAGES, build_corpus


def _scan_corpus(contents: dict[str, str], hunks: tuple, scan):
    """Return candidates, full engine coverage and reported engine version."""
    coverage: list[set[str]] = []
    reported_versions: list[str] = []

    def scan_report(data: dict, prefix: str, staged: set[str]) -> None:
        if data.get("errors"):
            raise RuntimeError("opengrep reported file or rule errors")
        reported_version = data.get("version")
        if isinstance(reported_version, str) and reported_version.strip():
            reported_versions.append(reported_version.strip())
        scanned = {
            str(path).removeprefix(prefix)
            for path in (data.get("paths") or {}).get("scanned") or ()
        }
        if staged != set(contents) or not set(contents) <= scanned:
            missing = sorted(set(contents) - scanned)
            raise RuntimeError(f"opengrep did not scan every planted file: {missing}")
        coverage.append(scanned)

    candidates = scan(hunks, file_contents=contents, engine="opengrep", scan_report=scan_report)
    if len(coverage) != 1:
        raise RuntimeError("opengrep produced no scan coverage report")
    if not candidates:
        raise RuntimeError("opengrep produced no planted candidates")
    if any(candidate.file not in contents for candidate in candidates):
        raise RuntimeError("scanner returned a candidate outside the planted corpus")
    return candidates, coverage[0], (reported_versions[0] if reported_versions else None)


def _judge_corpus(
    candidates: tuple, hunks: tuple, contents: dict[str, str], installation_id: int, judge
):
    """Return retained findings, refusing a failed judge batch."""
    judge_status: list[bool] = []
    findings = judge(
        candidates,
        hunks,
        installation_id,
        pr_context=None,
        file_contents=contents,
        judge_status=judge_status.append,
    )
    if not judge_status or not all(judge_status):
        raise RuntimeError("exploitability judge did not complete every batch")
    if any(finding.file not in contents for finding in findings):
        raise RuntimeError("judge returned a finding outside the planted corpus")
    return findings


def _count_by_language(
    languages: dict[str, str], candidates: tuple, findings: tuple
) -> dict:
    """Count distinct planted paths at each Guard boundary."""
    candidate_paths = {candidate.file for candidate in candidates}
    finding_paths = {finding.file for finding in findings}
    return {
        language: {
            "planted": sum(value == language for value in languages.values()),
            "candidates": sum(
                languages[path] == language for path in candidate_paths
            ),
            "guard_findings": sum(
                languages[path] == language for path in finding_paths
            ),
        }
        for language in LANGUAGES
    }


def _count_by_language_candidates(languages: dict[str, str], candidates: tuple) -> dict:
    """Count distinct planted paths at the scan gate only (pre-judge)."""
    candidate_paths = {candidate.file for candidate in candidates}
    return {
        language: {
            "planted": sum(value == language for value in languages.values()),
            "candidates": sum(
                languages[path] == language for path in candidate_paths
            ),
        }
        for language in LANGUAGES
    }


def measure(
    image_digest: str,
    fixtures: Mapping[str, tuple[str, str]] | None = None,
    *,
    installation_id: int = 0,
    scanner=None,
    judge=None,
    engine_version: str | None = None,
) -> dict:
    """Return per-language fixture counts, refusing incomplete scan/judge work."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
        raise ValueError("image digest must be a full sha256 digest")
    contents, languages, hunks = build_corpus(fixtures)
    if not contents:
        raise ValueError("the planted corpus is empty")
    # Same rule as measure_scan_gate: counts are comparable only within one
    # engine version, so a report without one is not a measurement.
    version = engine_version if engine_version is not None else _engine_version()
    if version is None:
        raise RuntimeError(
            "no usable opengrep on PATH: a report without an engine version "
            "is not a measurement"
        )
    candidates, scanned, _ = _scan_corpus(
        contents, hunks, scan_candidates if scanner is None else scanner
    )
    findings = _judge_corpus(
        candidates, hunks, contents, installation_id,
        judge_candidates if judge is None else judge,
    )
    return {
        "image_digest": image_digest,
        "opengrep_version": version,
        "counts": _count_by_language(languages, candidates, findings),
        "swift_paths_scanned": sorted(
            path for path in contents if languages[path] == "swift" and path in scanned
        ),
        "unscanned_files": [],
    }


# The two log lines sast.py emits when the engine covered less than it was
# given (#866): files it tried and failed (`errors`), and files it never
# scanned at all (`paths.scanned` short). A planted-corpus scan refuses on
# both conditions anyway (_scan_corpus raises before any candidate is
# returned); counting the lines as they fire turns that implication into
# evidence recorded in the report itself.
_COVERAGE_LOG_LINES = (
    "sast_opengrep_files_unscanned",
    "sast_opengrep_files_not_scanned",
)


class _CoverageLogCounter(logging.Handler):
    """Count the named silent-coverage log lines emitted while a scan runs.

    Attached to the sast module's own logger (not the root), so a DD/uvicorn
    logging setup elsewhere in the process cannot change what reaches the
    counter. Unknown messages are ignored; the counts are totals for the
    whole scan."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.counts: dict[str, int] = {name: 0 for name in _COVERAGE_LOG_LINES}

    def emit(self, record: logging.LogRecord) -> None:
        if isinstance(record.msg, str) and record.msg in self.counts:
            self.counts[record.msg] += 1


def _engine_version() -> str | None:
    """The opengrep version on PATH, or None when there is no usable engine.

    A recorded count is only comparable against the engine version that
    produced it - the rules match what the engine parses - so both report
    shapes carry it. The version call gets a private writable HOME: the
    bundled-interpreter binary dies on a read-only or missing one (the
    Dockerfile's build-time exec supplies the same), and the process env
    here must not decide whether the record carries a version."""
    if shutil.which("opengrep") is None:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="grug-sast-version-") as home:
            proc = subprocess.run(
                ["opengrep", "--version"],
                capture_output=True, text=True, check=False, timeout=120,
                env={
                    **os.environ,
                    "HOME": home,
                    "XDG_CACHE_HOME": os.path.join(home, ".cache"),
                    "PYTHONUTF8": "1", "LANG": "C.UTF-8",
                },
            )
    except (OSError, subprocess.SubprocessError):
        return None
    first = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not first:
        return None
    return first[0].strip()


def measure_scan_gate(
    fixtures: Mapping[str, tuple[str, str]] | None = None,
    *,
    scanner=None,
    engine_version: str | None = None,
) -> dict:
    """Return the scan-gate-only record: per-language candidate counts and
    full engine coverage over the planted corpus, with no judge involved.

    This is the half of the Guard measurement a source checkout or CI can
    produce without a judge backend (#2047): the same `scan_candidates` call
    the deployed Job makes, the same refusal on a partial scan, and the
    count of silent-coverage log lines as recorded evidence. It reports
    CANDIDATES (pre-judge), not retained Guard findings."""
    contents, languages, hunks = build_corpus(fixtures)
    if not contents:
        raise ValueError("the planted corpus is empty")
    # Refuse BEFORE scanning: without the engine the scan degrades to a
    # silent zero-candidate () and the coverage refusal would name that
    # instead of the missing engine. A real scan reports its own version in
    # the JSON, so one engine launch both checks and measures it.
    if engine_version is not None:
        version = engine_version
    elif scanner is not None or shutil.which("opengrep") is None:
        version = _engine_version()
        if version is None:
            raise RuntimeError(
                "no usable opengrep on PATH: a scan-gate record without an engine "
                "version is not a measurement"
            )
    else:
        version = None
    counter = _CoverageLogCounter()
    sast_log = logging.getLogger(_sast.log.name)
    sast_log.addHandler(counter)
    try:
        candidates, scanned, reported_version = _scan_corpus(
            contents, hunks, scan_candidates if scanner is None else scanner
        )
    finally:
        sast_log.removeHandler(counter)
    if version is None:
        version = reported_version
    if version is None:
        raise RuntimeError(
            "no usable opengrep on PATH: a scan-gate record without an engine "
            "version is not a measurement"
        )
    return {
        "mode": "scan-gate",
        "opengrep_version": version,
        "counts": _count_by_language_candidates(languages, candidates),
        "swift_paths_scanned": sorted(
            path for path in contents if languages[path] == "swift" and path in scanned
        ),
        "unscanned_files": [],
        "coverage_log_lines": counter.counts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--image-digest",
        help="the deployed consumer image digest (required unless --scan-only)",
    )
    parser.add_argument("--installation-id", type=int, default=0)
    parser.add_argument(
        "--scan-only", action="store_true",
        help="run the scan gate alone (no judge); for source/CI runs",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.scan_only:
            report = measure_scan_gate()
        else:
            if not args.image_digest:
                parser.exit(2, "--image-digest is required unless --scan-only\n")
            report = measure(args.image_digest, installation_id=args.installation_id)
    except (RuntimeError, ValueError) as exc:
        parser.exit(1, f"measurement refused: {exc}\n")
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
