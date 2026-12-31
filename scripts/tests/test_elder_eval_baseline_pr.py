"""grug#1027 box 2: a benchmark record run publishes its own baseline pull request.

The benchmark.elder-eval record job must not leave someone to download the
elder-eval-baseline artifact and commit services/webhook/elder_eval/baseline.json
by hand. These tests pin the helper the workflow calls (scripts/elder_eval_baseline_pr.py)
and the workflow wiring that reaches it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import elder_eval_baseline_pr as publish_pr

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "benchmark.elder-eval.yml"
_BASELINE = "services/webhook/elder_eval/baseline.json"


def _fake_run(*, changed: bool, fail_on: str | None = None):
    # Expected outputs come from the contract in scripts/elder_eval_baseline_pr.py:
    # git status prints one modified path when baseline.json changed, and
    # gh pr create prints the new pull request URL.
    status = f" M {_BASELINE}\n" if changed else ""
    pr_url = "https://github.com/quadseven/grug/pull/9999"
    calls: list[list[str]] = []

    def run(argv: list[str]) -> str:
        calls.append(argv)
        if fail_on and fail_on in argv:
            raise publish_pr.PublishError(f"{fail_on} failed with exit 1")
        if argv[:3] == ["git", "status", "--porcelain"]:
            return status
        if argv[:3] == ["gh", "pr", "create"]:
            return pr_url + "\n"
        return ""

    return run, calls


def test_an_unchanged_baseline_opens_no_pull_request():
    # Ticket box 2 is about a recorded baseline; with no recorded change there
    # is nothing to publish and no branch, commit or pull request is made.
    run, calls = _fake_run(changed=False)
    result = publish_pr.publish(
        _BASELINE, repo="quadseven/grug", branch="elder-eval-baseline-1",
        title="Record the Elder eval baseline", run=run,
    )
    assert result is None
    assert calls == [["git", "status", "--porcelain", "--", _BASELINE]]


def test_a_changed_baseline_is_committed_on_a_branch_and_opened_as_a_pull_request():
    # Ticket box 2: the record run reaches an open pull request without a
    # manual artifact download or commit. The command order is the helper's
    # contract: identity, branch, add, commit, push, then gh pr create.
    run, calls = _fake_run(changed=True)
    url = publish_pr.publish(
        _BASELINE, repo="quadseven/grug", branch="elder-eval-baseline-7-1",
        title="Record the Elder eval baseline",
        run_url="https://github.com/quadseven/grug/actions/runs/7", run=run,
    )
    assert url == "https://github.com/quadseven/grug/pull/9999"
    assert calls[0] == ["git", "status", "--porcelain", "--", _BASELINE]
    assert ["git", "config", "user.name", "github-actions[bot]"] in calls
    assert ["git", "checkout", "-B", "elder-eval-baseline-7-1"] in calls
    assert ["git", "add", "--", _BASELINE] in calls
    assert ["git", "commit", "-m", "Record the Elder eval baseline"] in calls
    assert ["git", "push", "origin", "elder-eval-baseline-7-1"] in calls
    assert calls[-1][:3] == ["gh", "pr", "create"]
    assert "--repo" in calls[-1] and "quadseven/grug" in calls[-1]
    assert "--base" in calls[-1] and "main" in calls[-1]
    assert "--head" in calls[-1] and "elder-eval-baseline-7-1" in calls[-1]
    assert calls.index(["git", "push", "origin", "elder-eval-baseline-7-1"]) < len(calls) - 1
    body = calls[-1][calls[-1].index("--body") + 1]
    for needed in ("## Why", "## Test plan", "Size: XS", "## Out of scope", "Refs #1027",
                   "https://github.com/quadseven/grug/actions/runs/7"):
        assert needed in body
    assert body.count("\n- ") >= 3


def test_a_failed_push_is_reported_and_no_pull_request_is_opened():
    # A refused push must fail the record job loudly, not fall through to a
    # pull request for a branch that was never pushed.
    run, calls = _fake_run(changed=True, fail_on="push")
    with pytest.raises(publish_pr.PublishError, match="push"):
        publish_pr.publish(
            _BASELINE, repo="quadseven/grug", branch="elder-eval-baseline-7-1",
            title="Record the Elder eval baseline", run=run,
        )
    assert not any(call[:3] == ["gh", "pr", "create"] for call in calls)


def test_a_missing_baseline_is_refused_before_any_git_command(tmp_path):
    # Rejected path: --record promises the file exists; a missing path must
    # fail rather than read as "unchanged" and report success.
    run, calls = _fake_run(changed=False)
    with pytest.raises(publish_pr.PublishError, match="does not exist"):
        publish_pr.publish(
            str(tmp_path / "baseline.json"), repo="quadseven/grug",
            branch="elder-eval-baseline-7-1", title="Record the Elder eval baseline",
            run=run,
        )
    assert calls == []


def test_main_returns_nonzero_when_a_command_fails():
    # The workflow step gates on the script's exit code, so a failed command
    # must leave main with a non-zero code and a message on stderr.
    run, _ = _fake_run(changed=True, fail_on="push")
    code = publish_pr.main(
        ["--baseline", _BASELINE, "--repo", "quadseven/grug",
         "--branch", "elder-eval-baseline-7-1"],
        run=run,
    )
    assert code == 1


def _workflow() -> dict:
    result = yaml.safe_load(_WORKFLOW.read_text())
    assert isinstance(result, dict)
    return result


def _steps() -> list[dict]:
    return _workflow()["jobs"]["eval"]["steps"]


def test_the_record_job_has_the_permissions_to_push_a_branch_and_open_a_pull_request():
    # Ticket box 2 requires the record run to publish itself; for that the job's
    # GitHub token needs contents: write (branch push) and pull-requests: write.
    doc = _workflow()
    perms = doc["jobs"]["eval"].get("permissions") or doc.get("permissions") or {}
    assert perms.get("contents") == "write"
    assert perms.get("pull-requests") == "write"


def test_the_record_job_runs_the_publish_helper_and_no_longer_uploads_the_baseline_artifact():
    # Ticket box 2: the manual path was the elder-eval-baseline artifact; the
    # record run now commits the file and opens the pull request in the job.
    steps = _steps()
    names = [step.get("name", "") for step in steps]
    assert "Run Elder eval" in names
    assert "Open a pull request with the recorded baseline" in names
    assert "Upload recorded baseline" not in names
    publish = steps[names.index("Open a pull request with the recorded baseline")]
    condition = str(publish.get("if", ""))
    assert "success()" in condition and "inputs.mode == 'record'" in condition
    run = str(publish.get("run", ""))
    assert "gh auth setup-git" in run
    assert "scripts/elder_eval_baseline_pr.py" in run
    assert _BASELINE in run
    assert "GH_TOKEN" in (publish.get("env") or {})
    assert names.index("Open a pull request with the recorded baseline") > names.index("Run Elder eval")
