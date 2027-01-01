"""Publish a recorded Elder eval baseline as a pull request (grug#1027).

benchmark.elder-eval.yml calls this after `python -m elder_eval --record`
succeeds, so re-recording the baseline needs no artifact download or manual
commit: the helper commits services/webhook/elder_eval/baseline.json on a new
branch and opens a pull request for the normal review path.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

Runner = Callable[[list[str]], str]


class PublishError(RuntimeError):
    """A git or gh command failed, or the recorded baseline is missing."""


def run_command(argv: list[str]) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PublishError(
            f"{' '.join(argv[:2])} failed (exit {proc.returncode}): {detail}"
        )
    return proc.stdout


def baseline_changed(baseline: str, run: Runner = run_command) -> bool:
    return bool(run(["git", "status", "--porcelain", "--", baseline]).strip())


def pull_request_body(baseline: str, run_url: str = "") -> str:
    run_line = f" from {run_url}" if run_url else ""
    return (
        "## Why\n\n"
        "The Elder eval record run on the benchmark environment wrote a refreshed "
        f"`{baseline}`; this pull request publishes that file so re-recording needs "
        "no artifact download or manual commit.\n\n"
        "## Summary\n\n"
        f"Only `{baseline}` changed, written by `python -m elder_eval --record`{run_line}. "
        "It still goes through normal review and merge. No check starts on this pull request "
        "until a person closes and reopens it, because the workflow's own token opened it "
        "and GitHub starts no workflow for a pull request its token opens.\n\n"
        "## Test plan\n\n"
        "- `pytest services/webhook/tests/test_elder_eval.py -q` is to run before the merge; "
        "it checks the prompt-sha gate against the committed baseline.\n"
        f"- `git diff --name-only origin/main...HEAD` lists only `{baseline}`.\n"
        "- No test, rule, corpus or workflow file changed in this pull request.\n\n"
        "## Size\n\n"
        "Size: XS\n\n"
        "## Out of scope\n\n"
        "- Recording other baselines, review behavior changes and changes to the benchmark job.\n\n"
        "Refs #1027\n"
    )


def publish(
    baseline: str,
    *,
    repo: str,
    branch: str,
    base: str = "main",
    title: str = "Record the Elder eval baseline",
    run_url: str = "",
    run: Runner = run_command,
) -> str | None:
    if not _file_exists(baseline):
        raise PublishError(f"baseline {baseline} does not exist")
    if not baseline_changed(baseline, run):
        return None
    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    run(["git", "checkout", "-B", branch])
    run(["git", "add", "--", baseline])
    run(["git", "commit", "-m", title])
    run(["git", "push", "origin", branch])
    body = pull_request_body(baseline, run_url)
    try:
        url = run([
            "gh", "pr", "create",
            "--repo", repo,
            "--base", base,
            "--head", branch,
            "--title", title,
            "--body", body,
        ])
    except PublishError as exc:
        raise PublishError(
            f"recorded baseline is on branch {branch}, but opening the pull request failed: {exc}"
        ) from exc
    return url.strip()


def _file_exists(path: str) -> bool:
    return Path(path).is_file()


def main(argv: Sequence[str] | None = None, *, run: Runner = run_command) -> int:
    parser = argparse.ArgumentParser(
        prog="elder_eval_baseline_pr.py",
        description="Commit a recorded Elder eval baseline and open its pull request.",
    )
    parser.add_argument("--baseline", required=True, help="repo-relative path of baseline.json")
    parser.add_argument("--repo", required=True, help="OWNER/NAME of the repository")
    parser.add_argument("--branch", required=True, help="branch to create and push")
    parser.add_argument("--base", default="main", help="pull request base branch")
    parser.add_argument("--title", default="Record the Elder eval baseline")
    parser.add_argument("--run-url", default="", help="benchmark run URL to name in the body")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        url = publish(
            args.baseline,
            repo=args.repo,
            branch=args.branch,
            base=args.base,
            title=args.title,
            run_url=args.run_url,
            run=run,
        )
    except PublishError as exc:
        print(f"elder_eval_baseline_pr: {exc}", file=sys.stderr)
        return 1
    if url is None:
        print("Elder eval baseline unchanged; no pull request opened")
    else:
        print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
