"""Capture merged correction PRs for an offline escaped-defect sweep.

The output is an ``escape_sweep`` snapshot. Review coverage is intentionally
not inferred from a PR's changed files: only supplied review evidence is
included, so the sweep reports a missing origin instead of misclassifying it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from escape_ledger import parse_adjudicated_origins
from escape_trace import ADJUDICATED, PullRef, TraceSources, _candidates, trace_escape

_CORRECTION = re.compile(
    r"\b(?:fix(?:es|ed)?|revert(?:s|ed)?|hotfix|regression)\b",
    re.IGNORECASE,
)
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
Api = Callable[[str], object]


def _author_kind(user: dict) -> str:
    """Classify the GitHub identity, leaving missing identities explicit."""
    login = user.get("login", "")
    if (
        user.get("type") == "Bot" or login.endswith("[bot]")
        or login.startswith(("agent-", "loom-"))
    ):
        return "agent"
    if user.get("type") == "User" and login:
        return "human"
    return "unknown"


def _gh(endpoint: str) -> object:
    done = subprocess.run(
        ["gh", "api", endpoint], capture_output=True, text=True,
        check=True, timeout=60,
    )
    return json.loads(done.stdout)


def _pages(api: Api, endpoint: str) -> list[dict]:
    out: list[dict] = []
    for page in range(1, 1001):
        separator = "&" if "?" in endpoint else "?"
        rows = api(f"{endpoint}{separator}per_page=100&page={page}")
        if not isinstance(rows, list):
            raise TypeError(f"GitHub did not return a list for {endpoint}")
        out.extend(rows)
        if len(rows) < 100:
            return out
    raise ValueError(f"GitHub pagination exceeded 1000 pages for {endpoint}")


def _date(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("timestamps require a UTC offset")
    return stamp.astimezone(UTC)


def _merged_window(repo: str, as_of: datetime, api: Api) -> list[dict]:
    cutoff = as_of - timedelta(days=90)
    selected = []
    for page in range(1, 1001):
        rows = api(
            f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc"
            f"&per_page=100&page={page}"
        )
        if not isinstance(rows, list):
            raise TypeError("GitHub did not return a pull-request list")
        for row in rows:
            # A PR cannot merge after its last update. The updated ordering
            # therefore gives a safe cutoff even when old PRs get comments.
            if _date(row["updated_at"]) < cutoff:
                return selected
            merged = row.get("merged_at")
            if merged and cutoff <= _date(merged) <= as_of:
                selected.append(row)
        if len(rows) < 100:
            return selected
    raise ValueError("GitHub pull-request pagination exceeded 1000 pages")


def _pull(repo: str, row: dict, api: Api) -> dict:
    number = row["number"]
    files = _pages(api, f"repos/{repo}/pulls/{number}/files")
    commits = _pages(api, f"repos/{repo}/pulls/{number}/commits")
    return {
        "number": number,
        "title": row.get("title") or "",
        "body": row.get("body") or "",
        "merged_at": row["merged_at"],
        "files": [item["filename"] for item in files],
        "commit_messages": [item["commit"]["message"] for item in commits],
    }


def _origin_links(repo: str, pulls: dict[int, dict], api: Api) -> tuple[set[int], dict[str, int]]:
    """Resolve explicit PR and commit references from correction candidates."""
    origins: set[int] = set()
    commit_pulls: dict[str, int] = {}
    for row in pulls.values():
        ref = PullRef(
            number=row["number"], title=row["title"], body=row["body"],
            merged=True, files=tuple(row["files"]),
            commit_messages=tuple(row["commit_messages"]),
        )
        for _, target in _candidates(ref, repo):
            if isinstance(target, int):
                origins.add(target)
                continue
            matches = api(f"repos/{repo}/commits/{target}/pulls?per_page=100")
            if not isinstance(matches, list):
                raise TypeError("GitHub did not return commit PR matches")
            same_repo = [
                item for item in matches
                if item.get("base", {}).get("repo", {}).get("full_name", "").lower()
                == repo.lower()
            ]
            if same_repo:
                number = same_repo[0]["number"]
                commit_pulls[target] = number
                origins.add(number)
    return origins, commit_pulls


def _trace_candidates(
    repo: str, pulls: dict[int, dict], candidates: list[dict],
    commit_pulls: dict[str, int], adjudicated: dict[int, int],
) -> dict:
    """Trace candidates from the captured pull details without more I/O."""
    refs = {
        number: PullRef(
            number=number, title=row["title"], body=row["body"], merged=True,
            files=tuple(row["files"]),
            commit_messages=tuple(row["commit_messages"]),
        )
        for number, row in pulls.items()
    }
    sources = TraceSources(refs.get, commit_pulls.get, lambda _number: ())
    return {
        number: trace_escape(
            refs[number], repo, sources, adjudicated_origin=adjudicated.get(number),
        )
        for number in (row["number"] for row in candidates)
    }


def _annotations(
    pulls: dict[int, dict], traced: dict,
    review_evidence: dict[str, dict] | None,
    excluded_corrections: dict[str, str] | None,
    defect_paths: dict[str, list[str]] | None,
) -> tuple[dict, dict, dict]:
    """Validate adjudicated inputs before placing them in the snapshot."""
    evidence = review_evidence or {}
    if any(not str(key).isdecimal() or int(key) not in pulls for key in evidence):
        raise ValueError("review evidence must name a captured pull request")
    excluded = excluded_corrections or {}
    if any(
        not str(key).isascii() or not str(key).isdecimal()
        or int(key) not in traced or not isinstance(reason, str)
        or not reason.strip()
        for key, reason in excluded.items()
    ):
        raise ValueError("excluded corrections need captured PRs and reasons")
    defects = defect_paths or {}
    if any(
        not str(key).isascii() or not str(key).isdecimal()
        or int(key) not in traced or not isinstance(paths, list) or not paths
        or any(not isinstance(path, str) or not path for path in paths)
        for key, paths in defects.items()
    ):
        raise ValueError("defect paths need captured correction PRs and paths")
    return evidence, excluded, defects


def capture(
    repo: str, as_of: datetime, api: Api = _gh,
    *, review_evidence: dict[str, dict] | None = None,
    excluded_corrections: dict[str, str] | None = None,
    defect_paths: dict[str, list[str]] | None = None,
    adjudicated_origins: dict[str, dict] | None = None,
) -> tuple[dict, dict]:
    """Return a sweep snapshot and counts of evidence not yet supplied."""
    if not _REPO.fullmatch(repo):
        raise ValueError("repo must be OWNER/NAME")
    as_of = as_of.astimezone(UTC)
    merged = _merged_window(repo, as_of, api)
    candidates = [
        row for row in merged
        if _CORRECTION.search(row.get("title") or "")
        or "regression from" in (row.get("body") or "").lower()
        or "reverts #" in (row.get("body") or "").lower()
    ]
    pulls = {row["number"]: _pull(repo, row, api) for row in candidates}
    origins, commit_pulls = _origin_links(repo, pulls, api)
    adjudicated = parse_adjudicated_origins(adjudicated_origins or {})
    if any(number not in pulls for number in adjudicated):
        raise ValueError("adjudicated origins must name captured correction candidates")
    origins |= set(adjudicated.values())
    missing_origins = []
    for number in sorted(origins - pulls.keys()):
        row = api(f"repos/{repo}/pulls/{number}")
        if row.get("merged_at"):
            pulls[number] = _pull(repo, row, api)
        else:
            missing_origins.append(number)
    if set(adjudicated.values()) & set(missing_origins):
        raise ValueError("adjudicated origins must be merged pull requests")
    traced = _trace_candidates(repo, pulls, candidates, commit_pulls, adjudicated)
    evidence, excluded, defects = _annotations(
        pulls, traced, review_evidence, excluded_corrections, defect_paths,
    )
    unknown = sorted({
        trace.escaped_pr for number, trace in traced.items()
        if trace.traced and str(number) not in excluded
        and str(trace.escaped_pr) not in evidence
    })
    snapshot = {
        "repo": repo,
        "as_of": as_of.isoformat(),
        "merged_prs": [
            {
                "number": row["number"], "merged_at": row["merged_at"],
                "author_kind": _author_kind(row.get("user") or {}),
            }
            for row in merged
        ],
        "pulls": sorted(pulls.values(), key=lambda row: row["number"]),
        "commit_pulls": commit_pulls,
        "review_evidence": {str(number): value for number, value in evidence.items()},
        "excluded_corrections": excluded,
        "defect_paths": defects,
        "adjudicated_origins": {
            str(int(key)): value
            for key, value in sorted(
                (adjudicated_origins or {}).items(), key=lambda item: int(item[0]),
            )
        },
    }
    report = {
        "merged_90d": len(merged),
        "correction_candidates": len(candidates),
        "linked_origins": len(origins),
        "traced_corrections": sum(trace.traced for trace in traced.values()),
        "excluded_corrections": len(excluded),
        "candidates_without_explicit_origin_link": sorted(
            number for number, trace in traced.items()
            if trace.link in (None, ADJUDICATED)
        ),
        "adjudicated_corrections": len(adjudicated),
        # The work left before the 90-day window is fully classified: no
        # explicit link, no adjudicated origin and no recorded exclusion.
        "unadjudicated_candidates": sorted(
            number for number, trace in traced.items()
            if not trace.traced and str(number) not in excluded
        ),
        "missing_origin_prs": missing_origins,
        "origins_without_review_evidence": unknown,
    }
    return snapshot, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--as-of", default=datetime.now(UTC).isoformat())
    parser.add_argument("--review-evidence", type=Path)
    parser.add_argument("--excluded-corrections", type=Path)
    parser.add_argument("--defect-paths", type=Path)
    parser.add_argument(
        "--adjudicated-origins", type=Path,
        help="JSON object: correcting PR -> {origin, reason} for unlinked candidates",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        evidence = (
            json.loads(args.review_evidence.read_text(encoding="utf-8"))
            if args.review_evidence else {}
        )
        if not isinstance(evidence, dict):
            raise TypeError("review evidence must be a JSON object")
        excluded = (
            json.loads(args.excluded_corrections.read_text(encoding="utf-8"))
            if args.excluded_corrections else {}
        )
        if not isinstance(excluded, dict):
            raise TypeError("excluded corrections must be a JSON object")
        defects = (
            json.loads(args.defect_paths.read_text(encoding="utf-8"))
            if args.defect_paths else {}
        )
        if not isinstance(defects, dict):
            raise TypeError("defect paths must be a JSON object")
        adjudicated = (
            json.loads(args.adjudicated_origins.read_text(encoding="utf-8"))
            if args.adjudicated_origins else {}
        )
        if not isinstance(adjudicated, dict):
            raise TypeError("adjudicated origins must be a JSON object")
        snapshot, report = capture(
            args.repo, _date(args.as_of), review_evidence=evidence,
            excluded_corrections=excluded, defect_paths=defects,
            adjudicated_origins=adjudicated,
        )
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as exc:
        parser.error(f"capture failed: {exc}")
    args.output.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
