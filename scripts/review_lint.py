#!/usr/bin/env python3
"""Elder's own lint rules on the lines a change adds, before push.

Elder's lint (services/_shared/personas/code_reviewer/lint.py) runs ruff with
the flake8-bandit (S), flake8-bugbear (B) and async (ASYNC) families on the
files a PR changes and reports a finding only on a line the PR added. This
repo's tests do not run that selection, so a finding on grug's own code first
appeared in grug's own review. This script runs the same selection the same
way, so it fails here first.

    make review-lint                                     # vs origin/main
    python3 scripts/review_lint.py --base REF

The selection is read from lint.py itself (`_SELECT`, `_IGNORE`,
`_TEST_NOISE_RULES`), the ruff range from services/webhook/requirements.txt,
and the test-path rule is lint.py's own `is_test_file`, so nothing here can
drift from Elder.

Rules applied, as Elder applies them:
- ruff `--isolated`: no repo config changes the verdict.
- Only lines the change adds count, so existing findings never fail.
- In a test file the test-only rules (assert, fake secrets, seeded random)
  are dropped.
- A `# noqa` on an added line that names a selected rule, or names none,
  must carry a reason after the codes: `# noqa: S310 - fixed https URL`.
  Elder does not honor a suppression the PR itself adds, so a bare one only
  moves the finding into review.

In a shallow CI checkout of a pull request's merge commit there is no
merge-base to diff against, so the script fetches the base branch
(GITHUB_BASE_REF) at depth 1 and diffs the merge commit against it.

Stdlib only; it fetches ruff with `uvx`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LINT = REPO / "services" / "_shared" / "personas" / "code_reviewer" / "lint.py"
REQUIREMENTS = REPO / "services" / "webhook" / "requirements.txt"

sys.path.insert(0, str(REPO / "services" / "_shared"))
from personas.code_reviewer.test_paths import is_test_file  # noqa: E402

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_NOQA = re.compile(
    r"#\s*noqa(?P<colon>\s*:\s*(?P<codes>[A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*))?(?P<rest>.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Selection:
    ruff: str
    select: tuple[str, ...]
    ignore: tuple[str, ...]
    test_ignore: tuple[str, ...]


@dataclass(frozen=True)
class Problem:
    path: str
    line: int
    code: str
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.code} {self.message}"


def _const(source: str, name: str) -> str:
    m = re.search(rf"^{name}\s*=\s*(.+)$", source, re.M)
    if m is None:
        raise ValueError(f"{name} not found in lint.py")
    return m.group(1).split("#")[0]


def parse_selection(lint_source: str, requirements: str) -> Selection:
    """Elder's selection as lint.py sets it, and ruff's pinned range."""
    select = tuple(re.findall(r"[A-Z]+[0-9]*", _const(lint_source, "_SELECT")))
    ignore = tuple(re.findall(r"[A-Z]+[0-9]+", _const(lint_source, "_IGNORE")))
    test = tuple(sorted(re.findall(r'"([A-Z]+[0-9]+)"', _const(lint_source, "_TEST_NOISE_RULES"))))
    m = re.search(r"^(ruff[<>=!~][^\s#]+)", requirements, re.M)
    if not (select and ignore and test and m):
        raise ValueError("could not read Elder's lint selection or the ruff pin")
    return Selection(m.group(1), select, ignore, test)


def load_selection() -> Selection:
    return parse_selection(LINT.read_text(encoding="utf-8"), REQUIREMENTS.read_text(encoding="utf-8"))


def added_lines(diff: str) -> dict[str, set[int]]:
    """New-side line numbers each file adds, from `git diff -U0` output."""
    out: dict[str, set[int]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            path = target[2:] if target.startswith("b/") else None
            if path is not None:
                out.setdefault(path, set())
            continue
        m = _HUNK.match(line)
        if m and path is not None:
            start, count = int(m.group(1)), int(m.group(2) or "1")
            out[path].update(range(start, start + count))
    return {p: rows for p, rows in out.items() if rows}


def _selected(code: str, prefixes: tuple[str, ...]) -> bool:
    """A rule family is its letters then digits: S selects S310, not SIM102."""
    return any(code.startswith(p) and code[len(p):].isdigit() for p in prefixes)


def bare_noqa(text: str, select: tuple[str, ...]) -> str | None:
    """The noqa on this line when it suppresses a selected rule and gives no
    reason, else None. A blanket `# noqa` suppresses every rule, so it needs a
    reason too."""
    m = _NOQA.search(text)
    if m is None:
        return None
    codes = [c for c in re.split(r"[\s,]+", m.group("codes") or "") if c]
    if codes and not any(_selected(c.upper(), select) for c in codes):
        return None
    if re.search(r"[A-Za-z]", m.group("rest") or ""):
        return None
    return m.group(0).strip()


def findings_on_added(
    results: list[dict], added: dict[str, set[int]], sel: Selection, root: Path
) -> list[Problem]:
    problems = []
    for r in results:
        code = r.get("code") or ""
        try:
            path = Path(r["filename"]).resolve().relative_to(root.resolve()).as_posix()
            row = int(r["location"]["row"])
        except (KeyError, TypeError, ValueError):
            continue
        if code in sel.test_ignore and is_test_file(path):
            continue
        if row in added.get(path, set()):
            problems.append(Problem(path, row, code, r.get("message", "")))
    return problems


def noqa_problems(added: dict[str, set[int]], sel: Selection, root: Path) -> list[Problem]:
    problems = []
    for path, rows in added.items():
        try:
            lines = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for row in sorted(rows):
            if row <= len(lines) and (hit := bare_noqa(lines[row - 1], sel.select)):
                problems.append(Problem(
                    path, row, "NOQA-REASON",
                    f"`{hit}` needs a reason after the codes, e.g. `# noqa: S310 - fixed https URL`",
                ))
    return problems


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise SystemExit(f"review_lint: git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def diff_base(root: Path, base: str) -> str:
    """The commit to diff the working tree against. `base` must name a
    commit: a mistyped ref fails here instead of diffing the wrong history."""
    known = _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", check=False)
    if known.returncode == 0:
        found = _git(root, "merge-base", base, "HEAD", check=False)
        if found.returncode == 0:
            return found.stdout.strip()
    # A shallow pull-request checkout has no origin/main and no merge-base:
    # HEAD is the merge commit of the PR into the base branch's tip, so the
    # base tip itself is the right side.
    base_ref = os.environ.get("GITHUB_BASE_REF", "")
    if base_ref:
        _git(root, "fetch", "--no-tags", "--depth=1", "origin", base_ref)
        return _git(root, "rev-parse", "FETCH_HEAD").stdout.strip()
    if known.returncode != 0:
        raise SystemExit(f"review_lint: --base {base!r} does not name a commit")
    raise SystemExit(f"review_lint: no merge-base between {base} and HEAD")


def changed(root: Path, base: str) -> dict[str, set[int]]:
    """Added lines of the working tree against `base`, untracked files whole."""
    diff = _git(root, "diff", "-U0", "--no-color", "--no-ext-diff",
                "--diff-filter=AMR", diff_base(root, base), "--", "*.py").stdout
    added = added_lines(diff)
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--", "*.py").stdout
    for path in untracked.splitlines():
        n = len((root / path).read_text(encoding="utf-8", errors="replace").splitlines())
        if n:
            added[path] = set(range(1, n + 1))
    return {p: rows for p, rows in added.items() if (root / p).is_file()}


def run_ruff(sel: Selection, root: Path, paths: list[str]) -> list[dict]:
    cmd = ["uvx", "--from", sel.ruff, "ruff", "check", "--no-cache", "--isolated",
           "--select", ",".join(sel.select), "--ignore", ",".join(sel.ignore),
           "--output-format", "json", "--", *paths]
    try:
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    except FileNotFoundError:
        raise SystemExit("review_lint: uvx not found; install uv to run this check") from None
    # ruff exits 1 when it finds violations; only >= 2 is an error.
    if proc.returncode >= 2:
        raise SystemExit(f"review_lint: ruff failed ({proc.returncode}): {proc.stderr.strip()[-2000:]}")
    return json.loads(proc.stdout or "[]")


def lint(root: Path, base: str, sel: Selection) -> list[Problem]:
    added = changed(root, base)
    if not added:
        return []
    results = run_ruff(sel, root, sorted(added))
    return findings_on_added(results, added, sel, root) + noqa_problems(added, sel, root)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="origin/main", help="ref to diff against (merge-base)")
    ap.add_argument("--root", type=Path, default=REPO, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    sel = load_selection()
    problems = lint(args.root, args.base, sel)
    for p in problems:
        print(p.render())
    if problems:
        print(f"review_lint: {len(problems)} finding(s) Elder would flag on added lines. "
              "Fix each, or add `# noqa: CODE - reason`.", file=sys.stderr)
        return 1
    print(f"review_lint: no Elder lint findings on added lines ({','.join(sel.select)}, {sel.ruff})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
