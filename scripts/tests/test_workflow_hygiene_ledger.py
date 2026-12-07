"""The workflow-hygiene gate must say which rule set produced its verdict
(infra-public#204).

The gate runs the public linter fetched at a pinned SHA. Three fleet repos
pinned three different SHAs, so one repo read clean on rules another repo's
linter applied, and no run log said which rule set ran. The gate now prints
the linter SHA it checked out and that SHA's rule-scope ledger (implemented
rules, skipped rules, scanned and unscanned trees) before it lints.

These tests run the print step itself against a stand-in linter checkout, so
they prove the output, not just the presence of a step.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "check.workflow-hygiene.yml"

_FAKE_LINTER = '''
IMPLEMENTED_RULES = (1, 5)
SKIPPED_RULES = {2: "probe-skip-reason-two", 13: "probe-skip-reason-thirteen"}
SCANNED_TREES = {".github/workflows/*.yml": "probe-scanned-reason"}
UNSCANNED_TREES = {"probe/**/*.sh": "probe-unscanned-reason"}
if __name__ == "__main__":
    raise SystemExit("the ledger step must not run the linter")
'''


def _steps() -> list[dict]:
    doc = yaml.safe_load(_WORKFLOW.read_text())
    return doc["jobs"]["lint"]["steps"]


def _fetch_step() -> dict:
    fetch = [
        s for s in _steps() if (s.get("with") or {}).get("repository") == "quadseven/infra-public"
    ]
    assert len(fetch) == 1, fetch
    return fetch[0]


def _ledger_index() -> int:
    hits = [i for i, s in enumerate(_steps()) if "rev-parse HEAD" in (s.get("run") or "")]
    assert len(hits) == 1, "expected exactly one step that prints the linter SHA"
    return hits[0]


def _lint_index() -> int:
    hits = [i for i, s in enumerate(_steps()) if "workflow_hygiene.py)" in (s.get("run") or "")]
    assert len(hits) == 1, hits
    return hits[0]


def _stand_in_checkout(tmp_path: Path, linter: str) -> str:
    path = tmp_path / _fetch_step()["with"]["path"]
    scripts = path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "workflow_hygiene.py").write_text(linter)
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "stand-in"], check=True)
    return subprocess.run(
        git[:3] + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _run_ledger_step(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    script = _steps()[_ledger_index()]["run"]
    return subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False
    )


def test_the_pin_is_a_full_sha():
    assert re.fullmatch(r"[0-9a-f]{40}", _fetch_step()["with"]["ref"])


def test_the_ledger_prints_before_the_verdict():
    assert _ledger_index() < _lint_index()


def test_the_step_prints_the_checked_out_sha_and_the_ledger(tmp_path):
    sha = _stand_in_checkout(tmp_path, _FAKE_LINTER)
    out = _run_ledger_step(tmp_path)
    assert out.returncode == 0, out.stderr
    assert f"quadseven/infra-public@{sha}" in out.stdout
    assert "implemented rules: [1, 5]" in out.stdout
    for text in (
        "2: probe-skip-reason-two",
        "13: probe-skip-reason-thirteen",
        ".github/workflows/*.yml: probe-scanned-reason",
        "probe/**/*.sh: probe-unscanned-reason",
    ):
        assert text in out.stdout, out.stdout


def test_a_pin_without_a_ledger_says_so(tmp_path):
    _stand_in_checkout(tmp_path, "IMPLEMENTED_RULES = (1,)\n")
    out = _run_ledger_step(tmp_path)
    assert out.returncode == 0, out.stderr
    assert out.stdout.count("not ledgered at this pin") == 3, out.stdout
