"""report.guard-sast.yml: the planted-corpus run on the deployed image (#2047)."""

from pathlib import Path

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))


def test_the_measurement_runs_from_main_only_and_never_on_a_pull_request() -> None:
    wf = _load("report.guard-sast.yml")
    triggers = wf[True]  # YAML reads a bare `on:` key as true
    assert set(triggers) == {"workflow_dispatch", "push"}
    assert triggers["push"]["branches"] == ["main"]
    job = wf["jobs"]["measure"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "k8s-prod"


def test_a_measurement_and_a_deploy_never_run_together() -> None:
    wf = _load("report.guard-sast.yml")
    assert wf["concurrency"] == _load("deploy.k8s.yml")["concurrency"]
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_a_refused_measurement_fails_the_run() -> None:
    steps = _load("report.guard-sast.yml")["jobs"]["measure"]["steps"]
    [measure] = [s for s in steps if "measure_guard_sast.py" in s.get("run", "")]
    assert measure["run"].startswith("set -euo pipefail\n")
    assert "continue-on-error" not in measure
    assert steps[-1]["if"] == "always()"
    assert ".kube/config" in steps[-1]["run"]
