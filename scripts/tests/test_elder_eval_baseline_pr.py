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


def test_the_generated_body_names_the_prompt_sha_test_as_still_to_run():
    # Ticket box 2 / review requirement: the publish job does not run the
    # prompt-sha test, so the body must not claim it passed.
    body = publish_pr.pull_request_body(_BASELINE)
    assert "passes the prompt-sha gate" not in body
    assert "to run before the merge" in body


def test_the_generated_body_says_no_check_starts_until_a_person_reopens_it():
    # Requirement: the pull request the workflow token opens starts no workflow,
    # so its body must say a person must close and reopen it before checks run.
    body = publish_pr.pull_request_body(_BASELINE)
    assert "No check starts on this pull request until a person closes and reopens it" in body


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


def test_a_failed_pull_request_opening_names_the_branch():
    # Requirement: when the opening fails after the push, the error must name
    # the branch that holds the recorded baseline.
    run, calls = _fake_run(changed=True, fail_on="pr")
    with pytest.raises(publish_pr.PublishError, match="elder-eval-baseline-7-1"):
        publish_pr.publish(
            _BASELINE, repo="quadseven/grug", branch="elder-eval-baseline-7-1",
            title="Record the Elder eval baseline", run=run,
        )
    assert ["git", "push", "origin", "elder-eval-baseline-7-1"] in calls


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


def _job(name: str) -> dict:
    return _workflow()["jobs"][name]


def _job_steps(name: str) -> list[dict]:
    return _job(name)["steps"]


def test_the_eval_job_has_no_write_right():
    # Requirement: the job that joins the tailnet, reaches LLM backends and
    # reads foreign diffs must stay contents: read only.
    doc = _workflow()
    top = doc.get("permissions") or {}
    assert top.get("contents") == "read"
    assert "write" not in (top.get("pull-requests") or "")
    eval_perms = _job("eval").get("permissions") or {}
    assert "write" not in (eval_perms.get("contents") or "")
    assert "write" not in (eval_perms.get("pull-requests") or "")


def test_the_publish_job_has_the_write_rights_and_no_secret_but_the_token():
    # Requirement: a second job, needs: eval, only on record, no tailnet, no
    # uv, no backend secrets, carries the write rights and helper.
    job = _job("publish")
    assert job.get("needs") == "eval"
    condition = str(job.get("if", ""))
    assert "success()" in condition and "inputs.mode == 'record'" in condition
    perms = job.get("permissions") or {}
    assert perms.get("contents") == "write"
    assert perms.get("pull-requests") == "write"
    assert job.get("timeout-minutes") == 10
    text = yaml.safe_dump(job)
    assert "join-tailnet" not in text
    assert "uv run" not in text
    assert "secrets." not in text
    assert "environment" not in job
    token_envs = [
        str(step.get("env", {}).get("GH_TOKEN", ""))
        for step in job["steps"] if "GH_TOKEN" in (step.get("env") or {})
    ]
    assert token_envs == ["${{ github.token }}"]


def test_the_record_job_keeps_the_baseline_artifact_and_the_publish_job_downloads_it():
    # Requirement: the artifact stays on the eval job so a failed opening does
    # not lose the 90-minute record; the publish job downloads it.
    eval_upload = [
        step for step in _job_steps("eval")
        if "upload-artifact" in str(step.get("uses", ""))
        and (step.get("with") or {}).get("name") == "elder-eval-baseline"
    ]
    assert len(eval_upload) == 1
    publish_download = [
        step for step in _job_steps("publish")
        if "download-artifact" in str(step.get("uses", ""))
        and (step.get("with") or {}).get("name") == "elder-eval-baseline"
    ]
    assert len(publish_download) == 1


def test_the_publish_job_runs_the_publish_helper():
    # Ticket box 2 and the job-separation requirement: the publish job calls
    # the helper on the downloaded baseline path.
    steps = _job_steps("publish")
    names = [step.get("name", "") for step in steps]
    assert "Open a pull request with the recorded baseline" in names
    publish = steps[names.index("Open a pull request with the recorded baseline")]
    run = str(publish.get("run", ""))
    assert "gh auth setup-git" in run
    assert "scripts/elder_eval_baseline_pr.py" in run
    assert _BASELINE in run
