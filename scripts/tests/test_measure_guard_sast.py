"""The one-off Guard SAST measurement Job (#1704) does what its render says.

These tests run scripts/measure_guard_sast.py against a fake `kubectl` (the
same way test_rollout_gate runs its script) and its render/extract functions
in-process. The render fixture is the repo's own k8s/consumer-deployment.yaml
with the deploy-time placeholders substituted the way the deploy workflow
substitutes them - so a drift in the consumer template (a new probe, a second
container, an env rename) fails here before it silently changes what a
production measurement inherits.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "measure_guard_sast.py"
_CONSUMER = _ROOT / "k8s" / "consumer-deployment.yaml"

_REGISTRY = "registry.example/grug-webhook"
_DIGEST = "sha256:" + "ab" * 32
_LIVE_IMAGE = f"{_REGISTRY}@{_DIGEST}"
_JOB_NAME = "grug-guard-sast-measure"

_REPORT = {
    "image_digest": _DIGEST,
    "opengrep_version": "1.27.1",
    "counts": {
        "python": {"planted": 2, "candidates": 2},
        "yaml": {"planted": 3, "candidates": 3},
        "swift": {"planted": 6, "candidates": 6},
    },
    "swift_paths_scanned": ["Sources/Session.swift"],
    "unscanned_files": [],
}
# Real Job logs carry the report TWICE: the harness prints it, then the
# command echoes the sentinel and cats the file. The extractor must take
# the tail after the sentinel, not the first JSON object it sees.
_REPORT_LOGS = (
    json.dumps(_REPORT) + "\n---REPORT---\n" + json.dumps(_REPORT) + "\n"
)


def _module():
    spec = importlib.util.spec_from_file_location("measure_guard_sast", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _raw_manifest() -> dict:
    return yaml.safe_load(_CONSUMER.read_text(encoding="utf-8"))


def _live_deployment() -> dict:
    """The consumer manifest with the deploy workflow's substitutions applied."""
    deployment = _raw_manifest()
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    container["image"] = _LIVE_IMAGE
    for entry in container["env"]:
        value = entry.get("value")
        if isinstance(value, str):
            entry["value"] = (
                value.replace(
                    "REGISTRY_PLACEHOLDER/grug-webhook:TAG_PLACEHOLDER", _LIVE_IMAGE
                )
                .replace("RA_ROLE_ARN_PLACEHOLDER", "arn:aws::iam::1234/role")
                .replace("TAG_PLACEHOLDER", "v9.9.9")
            )
    return deployment


def _fake_kubectl(tmp_path: Path) -> None:
    """A kubectl that serves the fixture files by path and records its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "kubectl"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$CALLS"\n'
        'case "$*" in\n'
        '  *"-o jsonpath="*) echo "[]" ;;\n'
        '  *"get deployment grug-consumer -o json") cat "$DEPLOY_FILE" ;;\n'
        '  *"delete job "*) echo "$*" >> "$DELETES" ;;\n'
        '  *"create -f "*) cp "${*: -1}" "$CREATED"; echo "job.batch created" ;;\n'
        '  *"get job "*) cat "$JOB_FILE" ;;\n'
        '  *"logs job/"*) cat "$LOGS_FILE" ;;\n'
        "  *) echo \"unexpected kubectl call: $*\" >&2; exit 1 ;;\n"
        "esac\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)


def _run(tmp_path: Path, deployment: dict, *, logs: str, job_status: str = "succeeded"):
    _fake_kubectl(tmp_path)
    deploy_file = tmp_path / "deployment.json"
    deploy_file.write_text(json.dumps(deployment), encoding="utf-8")
    job_file = tmp_path / "job.json"
    job_file.write_text(
        json.dumps({"status": {"succeeded": 1} if job_status == "succeeded"
                    else {"failed": 1}}),
        encoding="utf-8",
    )
    logs_file = tmp_path / "logs.txt"
    logs_file.write_text(logs, encoding="utf-8")
    calls = tmp_path / "calls"
    deletes = tmp_path / "deletes"
    created = tmp_path / "created.json"
    for path in (calls, deletes, created):
        path.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env.update(
        PATH=f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}",
        DEPLOY_FILE=str(deploy_file),
        JOB_FILE=str(job_file),
        LOGS_FILE=str(logs_file),
        CALLS=str(calls),
        DELETES=str(deletes),
        CREATED=str(created),
    )
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--namespace", "grug"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    return proc, calls.read_text().splitlines(), deletes.read_text().splitlines(), created


def test_render_of_the_real_consumer_manifest_is_a_valid_oneoff_job():
    job = _module().render_job(_live_deployment(), job_name=_JOB_NAME)
    assert job["apiVersion"] == "batch/v1"
    assert job["kind"] == "Job"
    assert job["metadata"] == {"name": _JOB_NAME, "namespace": "grug"}
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["ttlSecondsAfterFinished"] == 3600
    template = job["spec"]["template"]
    assert template["spec"]["restartPolicy"] == "Never"
    assert template["spec"]["activeDeadlineSeconds"] == 900
    container = template["spec"]["containers"][0]
    # The image is the live ref VERBATIM: the Job reviews the exact bytes
    # production reviews with, registry included.
    assert container["image"] == _LIVE_IMAGE
    command = container["command"]
    assert command[0] == "/bin/sh" and command[1] == "-ec"
    assert "guard_sast_counts.py --image-digest" in command[2]
    assert "echo ---REPORT---" in command[2]
    env = {entry["name"]: entry.get("value") for entry in container["env"]}
    assert env["GRUG_MEASURE_DIGEST"] == _DIGEST
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert probe not in container
    # Everything the judge and the AWS auth path need rides along untouched.
    assert template["spec"]["serviceAccountName"] == "grug-smasher-launcher"
    assert template["spec"]["securityContext"]["runAsNonRoot"] is True
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert {"name": "grug-pki", "mountPath": "/var/run/grug-pki", "readOnly": True} in (
        container["volumeMounts"]
    )
    assert template["spec"]["imagePullSecrets"] == [{"name": "registry-pull"}]
    assert {"secretRef": {"name": "grug-secrets"}} in container["envFrom"]
    assert {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}} in template["spec"]["volumes"]


def test_render_refuses_an_unpinned_image():
    deployment = _live_deployment()
    deployment["spec"]["template"]["spec"]["containers"][0]["image"] = (
        f"{_REGISTRY}:v9.9.9"
    )
    try:
        _module().render_job(deployment, job_name=_JOB_NAME)
    except ValueError as exc:
        assert "not pinned by digest" in str(exc)
    else:
        raise AssertionError("rendered a Job for a movable tag ref")


def test_render_refuses_an_unsubstituted_manifest():
    # The deploy workflow rewrites every PLACEHOLDER before apply; a render
    # from the raw manifest would bake the placeholders into the Job.
    try:
        _module().render_job(_raw_manifest(), job_name=_JOB_NAME)
    except ValueError as exc:
        assert "PLACEHOLDER" in str(exc)
    else:
        raise AssertionError("rendered a Job straight from the raw manifest")


def test_extract_report_takes_the_tail_after_the_sentinel():
    assert _module().extract_report(_REPORT_LOGS) == _REPORT


def test_extract_report_refuses_broken_logs():
    module = _module()
    for logs, message in (
        ("no sentinel here at all\n", "no report sentinel"),
        ("---REPORT---\n", "report is empty"),
        ("---REPORT---\nnot json\n", "not JSON"),
        ('---REPORT---\n{"counts": 1}\n', "not a measurement record"),
    ):
        try:
            module.extract_report(logs)
        except RuntimeError as exc:
            assert message in str(exc)
        else:
            raise AssertionError(f"accepted broken logs: {logs!r}")


def test_cli_measures_the_live_digest_and_cleans_up(tmp_path):
    proc, calls, deletes, created = _run(
        tmp_path, _live_deployment(), logs=_REPORT_LOGS
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == _REPORT
    job = json.loads(created.read_text())
    assert job["kind"] == "Job" and job["spec"]["backoffLimit"] == 0
    assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
    assert job["spec"]["template"]["spec"]["containers"][0]["image"] == _LIVE_IMAGE
    assert job["spec"]["template"]["spec"]["containers"][0]["command"][2].startswith(
        "python guard_sast_counts.py --image-digest"
    )
    # Pre-clear before the create, cleanup delete after the report.
    assert len(deletes) == 2 and len([c for c in calls if "create -f" in c]) == 1
    # The registry host never reaches the operator's terminal - digests only.
    assert _REGISTRY not in proc.stdout + proc.stderr


def test_cli_refuses_an_unpinned_live_image_before_creating_anything(tmp_path):
    deployment = _live_deployment()
    deployment["spec"]["template"]["spec"]["containers"][0]["image"] = (
        f"{_REGISTRY}:v9.9.9"
    )
    proc, calls, _deletes, created = _run(
        tmp_path, deployment, logs=_REPORT_LOGS
    )
    assert proc.returncode == 2
    assert "not pinned by digest" in proc.stderr
    assert "create -f" not in " ".join(calls)
    assert created.read_text() == ""


def test_cli_leaves_the_job_in_place_when_the_pod_fails(tmp_path):
    proc, _calls, deletes, _created = _run(
        tmp_path, _live_deployment(), logs=_REPORT_LOGS, job_status="failed"
    )
    assert proc.returncode == 1
    assert "left in place" in proc.stderr
    # Evidence stays: only the pre-clear delete ran, never the cleanup one.
    assert len(deletes) == 1
