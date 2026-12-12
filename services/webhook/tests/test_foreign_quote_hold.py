"""Elder holds back a non-blocking finding whose cited code comes from another
file (#2142).

A review of a private pull request (head ae9e867, 2026-12-11) posted a medium
`missing-timeout` finding quoting `urllib.request.urlopen(req)` and a low
`broad-except-masks-bug` finding quoting `except Exception` and the urllib
error classes. The anchored file has no urllib at all: its one network call
runs a CLI through `subprocess.run(..., timeout=120)` and catches only named
errors. Both shapes came from another module of the repository that the
messages named. The unanchored-quote step (#2068) held only high and critical
findings, so both posted. The reviewed repo is private, so the head file is a
stand-in of the same shape and the messages name the other module generically.
"""

from __future__ import annotations

from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.verify import downgrade_unanchored_quotes

PATH = "tools/fleet/pr_report.py"
HEAD = '''"""pr-report [--repo OWNER/NAME ...]: one line per idle open PR."""
import argparse, json, subprocess, sys


def _gh(query):
    try:
        out = subprocess.run(["gh", "api", "graphql", "-f", "query=" + query],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError("gh: %s" % e) from e
    try:
        doc = json.loads(out.stdout or "null")
    except ValueError:
        doc = None
    if isinstance(doc, dict):
        return doc
    raise RuntimeError("gh: " + out.stderr.strip()[-300:])


def _pulls(repo, fetch):
    pulls = fetch("query{repository(name:%s){pullRequests{nodes}}}" % repo)
    return pulls.get("data") or {}


def scan(repos, fetch=_gh, out=print):
    unread = 0
    for repo in repos:
        try:
            rows = _pulls(repo, fetch)
        except RuntimeError as e:
            print("unread %s: %s" % (repo, e), file=sys.stderr)
            unread += 1
            continue
        out(rows)
    return 2 if unread else 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--repo", action="append", dest="repos")
    a = p.parse_args(argv)
    return scan(a.repos or [])
'''

MISSING_TIMEOUT = (
    "Grug see network call to GitHub API without timeout. "
    "`urllib.request.urlopen(req)` waits forever when peer hangs - worker "
    "budget drained, no diagnostic. The caller `_gh_get` in the audit "
    "emitter module uses timeout=30 (line 660), this path must too. So speaks Grug."
)
BROAD_EXCEPT = (
    "Grug see net cast too wide. `except Exception` catches NameError, "
    "KeyError - programmer bugs masked as retryable faults. The GitHub client "
    "in the audit emitter module catches only `urllib.error.HTTPError`, "
    "`urllib.error.URLError`, `json.JSONDecodeError` (lines 78-80). Narrow "
    "this net to the same. So speaks Grug."
)


def _line_of(text: str) -> int:
    return next(i for i, row in enumerate(HEAD.splitlines(), 1) if text in row)


def _finding(message: str, line: int, rule: str, severity: str) -> Finding:
    return Finding(file=PATH, line=line, severity=severity, rule_name=rule,
                   message=message, suggestion=None)


def _hunk(removed: str = "") -> DiffHunk:
    lines = range(1, len(HEAD.splitlines()) + 1)
    body = "@@ -1,1 +1,1 @@\n" + "".join(f"-{row}\n" for row in removed.splitlines())
    return DiffHunk(file_path=PATH, new_start=1, new_lines=frozenset(lines), body=body)


TIMEOUT_FINDING = _finding(MISSING_TIMEOUT, _line_of("pulls = fetch("), "missing-timeout", "medium")
EXCEPT_FINDING = _finding(BROAD_EXCEPT, _line_of("a = p.parse_args"), "broad-except-masks-bug", "low")


def test_both_posted_findings_are_held_back():
    out, rows = downgrade_unanchored_quotes(
        (TIMEOUT_FINDING, EXCEPT_FINDING), {PATH: HEAD}, hunks=(_hunk(),),
    )
    assert out == ()
    assert [r.action for r in rows] == ["held", "held"]


def test_a_note_quoting_its_fix_on_a_root_the_file_uses_is_kept():
    # `subprocess` is in the file; `check` is not. The note quotes the fix it
    # wants, which the file rightly lacks, so nothing proves it foreign.
    message = (
        "Grug see the CLI exit code ignored. Use "
        "`subprocess.run(cmd, check=True, timeout=120)` so a failed call raises."
    )
    f = _finding(message, _line_of("out = subprocess.run("), "unchecked-exit", "medium")
    out, rows = downgrade_unanchored_quotes((f,), {PATH: HEAD}, hunks=(_hunk(),))
    assert out == (f,) and rows == ()


def test_a_non_blocking_quote_the_diff_removed_is_kept():
    removed = "        with urllib.request.urlopen(req) as resp:\n"
    out, rows = downgrade_unanchored_quotes(
        (TIMEOUT_FINDING,), {PATH: HEAD}, hunks=(_hunk(removed),),
    )
    assert out == (TIMEOUT_FINDING,) and rows == ()


def test_a_non_blocking_finding_without_its_head_file_is_kept():
    out, rows = downgrade_unanchored_quotes((TIMEOUT_FINDING,), {}, hunks=(_hunk(),))
    assert out == (TIMEOUT_FINDING,) and rows == ()


def test_dispatch_drops_the_held_notes():
    from personas.code_reviewer import dispatch

    evaluation = CodeReviewEvaluation(
        findings=(TIMEOUT_FINDING, EXCEPT_FINDING), conclusion="neutral",
    )
    out = dispatch._apply_bound_name_downgrade(
        evaluation, {PATH: HEAD}, installation_id=1,
        owner="o", repo_name="r", pull_number=1, arm="tier1", hunks=(_hunk(),),
    )
    assert out.findings == ()
