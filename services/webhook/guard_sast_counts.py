"""Measure planted SAST fixtures at Guard's scan and exploitability gates.

Run inside the deployed consumer image with its immutable digest:

    python guard_sast_counts.py --image-digest sha256:<64 hex> --output /tmp/guard-sast.json

The output is a measurement only when opengrep scanned every planted file and
the model judge returned a complete verdict. An outage exits without a report.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping
from pathlib import Path

from personas.code_reviewer.sast import judge_candidates, scan_candidates
from sast_candidate_counts import LANGUAGES, build_corpus


def measure(
    image_digest: str,
    fixtures: Mapping[str, tuple[str, str]] | None = None,
    *,
    installation_id: int = 0,
    scanner=None,
    judge=None,
) -> dict:
    """Return per-language fixture counts, refusing incomplete scan/judge work."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
        raise ValueError("image digest must be a full sha256 digest")
    contents, languages, hunks = build_corpus(fixtures)
    if not contents:
        raise ValueError("the planted corpus is empty")
    scan = scan_candidates if scanner is None else scanner
    judge_fn = judge_candidates if judge is None else judge
    coverage: list[set[str]] = []

    def scan_report(data: dict, prefix: str, staged: set[str]) -> None:
        if data.get("errors"):
            raise RuntimeError("opengrep reported file or rule errors")
        scanned = {
            str(path).removeprefix(prefix)
            for path in (data.get("paths") or {}).get("scanned") or ()
        }
        if staged != set(contents) or not set(contents) <= scanned:
            missing = sorted(set(contents) - scanned)
            raise RuntimeError(f"opengrep did not scan every planted file: {missing}")
        coverage.append(scanned)

    candidates = scan(
        hunks, file_contents=contents, engine="opengrep", scan_report=scan_report
    )
    if len(coverage) != 1:
        raise RuntimeError("opengrep produced no scan coverage report")
    if not candidates:
        raise RuntimeError("opengrep produced no planted candidates")
    if any(candidate.file not in contents for candidate in candidates):
        raise RuntimeError("scanner returned a candidate outside the planted corpus")

    judge_status: list[bool] = []
    findings = judge_fn(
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

    candidate_paths = {candidate.file for candidate in candidates}
    finding_paths = {finding.file for finding in findings}
    counts = {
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
    return {
        "image_digest": image_digest,
        "counts": counts,
        "swift_paths_scanned": sorted(
            path for path in contents if languages[path] == "swift" and path in coverage[0]
        ),
        "unscanned_files": [],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--installation-id", type=int, default=0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = measure(args.image_digest, installation_id=args.installation_id)
    except (RuntimeError, ValueError) as exc:
        parser.exit(1, f"measurement refused: {exc}\n")
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
