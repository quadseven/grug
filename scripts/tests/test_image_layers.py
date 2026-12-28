"""The unchanged layers of the service images are stored and used by every build.

Two deploys of 2026-12-27 (runs 52181470558 and 52183261354) pushed every layer
but the Python base anew, because a hosted runner starts empty. The script runs
here against a fake docker that records its arguments; the real build is the
image-build check of the pull request that changes it.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "build_service_image.sh"
_WORKFLOWS = _ROOT / ".github" / "workflows"
_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$@" >> "$DOCKER_CALLS"
for a in "$@"; do
  case "$a" in type=local,dest=*) mkdir -p "${a#type=local,dest=}"; echo new > "${a#type=local,dest=}/index.json" ;; esac
done
exit "${DOCKER_EXIT:-0}"
"""


@pytest.fixture
def build(tmp_path):
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(_FAKE_DOCKER)
    fake.chmod(0o755)
    calls = tmp_path / "calls"

    def run(*args, **env):
        calls.write_text("")
        done = subprocess.run(
            ["bash", str(_SCRIPT), *args], cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
            env={**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}", "DOCKER_CALLS": str(calls),
                 "GITHUB_REPOSITORY": "owner/repo", **env},
        )
        return done, calls.read_text().splitlines()

    run.dir = tmp_path
    return run


def _store(build, svc="webhook", text="old"):
    folder = build.dir / ".image-layers" / svc
    folder.mkdir(parents=True)
    (folder / "index.json").write_text(text)
    return folder


def test_a_build_reads_the_stored_layers_of_its_service(build):
    _store(build)
    done, calls = build("webhook", "reg/img:1", "abc")
    assert done.returncode == 0, done.stderr
    assert calls[0] == (
        "buildx build services -f services/Dockerfile --build-arg SERVICE=webhook "
        "--cache-from type=local,src=.image-layers/webhook --load -t reg/img:1 "
        "--build-arg DD_GIT_REPOSITORY_URL=github.com/owner/repo --build-arg DD_GIT_COMMIT_SHA=abc"
    )


def test_a_build_without_stored_layers_makes_them_itself(build):
    _store(build, "webhook")
    done, calls = build("api", "reg/img:1", "abc")
    assert done.returncode == 0, done.stderr
    assert "--cache-from" not in calls[0]
    assert "no stored layers for api" in done.stdout


def test_a_failed_build_fails(build):
    done, _ = build("webhook", "reg/img:1", "abc", DOCKER_EXIT="7")
    assert done.returncode == 7


def test_storing_replaces_the_folder_and_builds_only_the_unchanged_stage(build):
    folder = _store(build)
    (folder / "left-over").write_text("x")
    done, calls = build("webhook", "--store")
    assert done.returncode == 0, done.stderr
    assert "--target runtime" in calls[0]
    assert (folder / "index.json").read_text() == "new\n"
    assert not (folder / "left-over").exists()


def test_a_failed_store_keeps_the_folder(build):
    folder = _store(build)
    done, _ = build("webhook", "--store", DOCKER_EXIT="1")
    assert done.returncode == 1
    assert (folder / "index.json").read_text() == "old"


def test_nothing_that_changes_with_a_commit_is_in_the_stored_stage():
    text = (_ROOT / "services" / "Dockerfile").read_text()
    stored = text[text.index(" AS runtime"):text.index("FROM runtime AS service")]
    lines = [line for line in stored.splitlines() if not line.startswith("#")]
    assert not [line for line in lines if "DD_GIT" in line]
    assert [line for line in lines if line.startswith("COPY ") and "--from=" not in line] == [
        "COPY ${SERVICE}/requirements.txt ."
    ]


@pytest.mark.parametrize("workflow", ["deploy.k8s.yml", "check.image-build.yml"])
def test_every_build_restores_the_layers_first(workflow):
    (job,) = yaml.safe_load((_WORKFLOWS / workflow).read_text())["jobs"].values()
    steps = job["steps"]
    (restore,) = [i for i, s in enumerate(steps) if s.get("uses") == "./.github/actions/image-layers"]
    (built,) = [i for i, s in enumerate(steps) if "build_service_image.sh" in s.get("run", "")]
    assert restore < built
    assert steps[restore].get("if") == steps[built].get("if")
    assert not [s for s in steps if re.search(r"docker (buildx )?build ", s.get("run", ""))]


def test_what_is_stored_has_the_name_a_build_looks_for():
    """The name holds the week, so the first build of a week installs afresh."""
    restore = yaml.safe_load((_ROOT / ".github/actions/image-layers/action.yml").read_text())["runs"]["steps"][1]["with"]
    steps = yaml.safe_load((_WORKFLOWS / "image-layers.yml").read_text())["jobs"]["store"]["steps"]
    save = steps[-1]["with"]
    assert restore["restore-keys"] == "image-layers-${{ runner.arch }}-${{ steps.week.outputs.week }}-"
    assert save["key"] == "image-layers-${{ runner.arch }}-${{ steps.build.outputs.key }}"
    assert "key=$(date -u +%G-%V)-" in steps[-2]["run"]
    assert restore["path"] == save["path"] == ".image-layers"
