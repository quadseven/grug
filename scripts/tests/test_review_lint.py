"""Tests for scripts/review_lint.py, Elder's lint rules on added lines.

The selection comes from lint.py itself, so these tests pin the reading of it,
the added-line and noqa rules, and one real run of ruff on a throwaway repo:
an added S310 call fails, the same call already on the base does not.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import review_lint as rl  # noqa: E402

FETCH = "import urllib.request\n\n\ndef get(url):\n    return urllib.request.urlopen(url).read()"
SECOND = "\n\ndef get2(url):\n    return urllib.request.urlopen(url).read()\n"


def urlopen_rows(text: str) -> list[int]:
    """1-based rows of the `urlopen(` calls in a fixture, counted here and not
    by the code under test: S310 is the rule for exactly that call."""
    return [i for i, line in enumerate(text.splitlines(), 1) if "urlopen(" in line]


def test_selection_is_read_from_elders_lint_module():
    sel = rl.load_selection()
    # The families and ignores lint.py documents (#681, #707).
    assert sel.select == ("S", "B", "ASYNC")
    assert set(sel.ignore) == {"S101", "B008", "S603", "S607"}
    assert set(sel.test_ignore) == {"S101", "S102", "S105", "S106", "S107", "S311"}
    assert sel.ruff == "ruff>=0.16,<0.17"


def test_a_changed_selection_in_lint_py_changes_the_check():
    src = '_SELECT = "S,B,ASYNC,PERF"\n_IGNORE = "S101"\n_TEST_NOISE_RULES = frozenset({"S105"})\n'
    sel = rl.parse_selection(src, "ruff>=0.17,<0.18\n")
    assert sel.select == ("S", "B", "ASYNC", "PERF")
    assert sel.ruff == "ruff>=0.17,<0.18"


def test_an_unreadable_lint_module_fails():
    with pytest.raises(ValueError):
        rl.parse_selection("nothing", "ruff>=0.16,<0.17\n")


def test_added_lines_reads_new_side_hunks():
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -3,0 +4,2 @@\n+a\n+b\n@@ -9 +11 @@\n-c\n+d\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )
    assert rl.added_lines(diff) == {"x.py": {4, 5, 11}}


@pytest.mark.parametrize("line,bare", [
    ("x = 1  # noqa: S310", True),
    ("x = 1  # noqa", True),
    ("x = 1  # noqa: S310, B904 -", True),
    ("x = 1  # noqa: S310 - fixed https constant", False),
    ("x = 1  # noqa: S310  # fixed https constant", False),
    ("import x  # noqa: E402", False),
    ("x = 1  # noqa: SIM102", False),
    ("x = 1", False),
])
def test_noqa_needs_a_reason(line, bare):
    assert (rl.bare_noqa(line, ("S", "B", "ASYNC")) is not None) is bare


def test_test_only_rules_drop_in_test_files_only():
    sel = rl.load_selection()
    root = Path("/r")
    res = [
        {"code": "S105", "filename": "/r/tests/t.py", "location": {"row": 1}, "message": "m"},
        {"code": "S105", "filename": "/r/app.py", "location": {"row": 1}, "message": "m"},
        {"code": "S310", "filename": "/r/tests/t.py", "location": {"row": 2}, "message": "m"},
        {"code": "S310", "filename": "/r/app.py", "location": {"row": 9}, "message": "m"},
    ]
    added = {"tests/t.py": {1, 2}, "app.py": {1}}
    got = [(p.path, p.code) for p in rl.findings_on_added(res, added, sel, root)]
    assert got == [("app.py", "S105"), ("tests/t.py", "S310")]


needs_tools = pytest.mark.skipif(not (shutil.which("uvx") and shutil.which("git")),
                                 reason="needs uvx and git")


@pytest.fixture
def repo(tmp_path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, env=env)

    git("init", "-q", "-b", "main")
    (tmp_path / "old.py").write_text(FETCH + "\n")
    git("add", "old.py")
    git("commit", "-q", "--no-verify", "-m", "base")
    return tmp_path


@needs_tools
def test_the_base_stays_green_with_an_existing_finding(repo):
    assert rl.lint(repo, "main", rl.load_selection()) == []


@needs_tools
def test_an_added_s310_fails_and_old_lines_do_not(repo):
    with open(repo / "old.py", "a") as fh:
        fh.write(SECOND)
    old_row, new_row = urlopen_rows(FETCH + "\n" + SECOND)
    got = [(p.path, p.line, p.code) for p in rl.lint(repo, "main", rl.load_selection())]
    # Only the appended call counts; the one already on the base does not.
    assert got == [("old.py", new_row, "S310")]
    assert old_row not in [line for _, line, _ in got]


@needs_tools
def test_a_bare_noqa_fails_and_a_reasoned_one_passes(repo):
    sel = rl.load_selection()
    (repo / "new.py").write_text(FETCH + "  # noqa: S310\n")
    assert [p.code for p in rl.lint(repo, "main", sel)] == ["NOQA-REASON"]
    (repo / "new.py").write_text(FETCH + "  # noqa: S310 - fixed https constant\n")
    assert rl.lint(repo, "main", sel) == []


@needs_tools
def test_the_cli_exits_1_and_names_the_rule(repo):
    (repo / "new.py").write_text(FETCH + "\n")
    proc = subprocess.run(
        [sys.executable, str(Path(rl.__file__)), "--base", "main", "--root", str(repo)],
        capture_output=True, text=True)
    assert proc.returncode == 1, proc.stderr
    (row,) = urlopen_rows(FETCH)
    assert f"new.py:{row}: S310" in proc.stdout


def test_a_base_that_names_no_commit_fails(repo, monkeypatch):
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    with pytest.raises(SystemExit, match="does not name a commit"):
        rl.diff_base(repo, "no-such-ref")
