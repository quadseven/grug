"""#2076: an image push retries once when the registry answers a 5xx.

deploy.k8s for a93780f failed at 23:07Z on 2026-12-09 in "Build + push images"
with `received unexpected HTTP status: 500 Internal Server Error`; the 23:19Z
runs passed. A registry 500 on push is its storage failing a blob rename, which
clears on its own. These tests run scripts/push_retry.sh against a fake
`docker`, the same way test_registry_login does.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "push_retry.sh"
_DEPLOY = _ROOT / ".github" / "workflows" / "deploy.k8s.yml"

# Logs each call, then answers from $OUTCOMES, one line per call:
# "ok" or "fail <code> <message>" (the message goes to stderr, as docker's).
_FAKE_DOCKER = r"""#!/usr/bin/env bash
n=$(( $(wc -l < "$CALLS") + 1 ))
echo "$*" >> "$CALLS"
line=$(sed -n "${n}p" "$OUTCOMES")
case "$line" in
  ok*) echo "latest: digest: sha256:abc size: 1234"; exit 0 ;;
  fail*) set -- $line; code=$2; shift 2; echo "$*" >&2; exit "$code" ;;
esac
echo "no outcome for call $n" >&2; exit 99
"""

_REF = "registry.example/grug-api:0123abc"


def _run(tmp_path: Path, outcomes: list[str]) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "outcomes").write_text("\n".join(outcomes) + "\n")
    (tmp_path / "calls").write_text("")
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        PUSH_RETRY_DELAY="0",
        CALLS=str(tmp_path / "calls"),
        OUTCOMES=str(tmp_path / "outcomes"),
    )
    proc = subprocess.run(["bash", str(_SCRIPT), _REF], env=env, capture_output=True,
                          text=True, timeout=30)
    return proc, (tmp_path / "calls").read_text().splitlines()


def test_a_clean_push_runs_once(tmp_path):
    proc, calls = _run(tmp_path, ["ok"])
    assert proc.returncode == 0, proc.stderr
    assert calls == [f"push {_REF}"]


def test_a_registry_500_is_retried_once_and_the_retry_wins(tmp_path):
    proc, calls = _run(tmp_path, ["fail 1 received unexpected HTTP status: 500 Internal Server Error", "ok"])
    assert proc.returncode == 0, proc.stderr
    assert calls == [f"push {_REF}", f"push {_REF}"]
    assert "500 Internal Server Error" in proc.stderr
    assert "retrying once" in proc.stderr


def test_any_5xx_status_is_retried(tmp_path):
    for status in ("502 Bad Gateway", "503 Service Unavailable", "504 Gateway Timeout"):
        sub = tmp_path / status.split()[0]
        sub.mkdir()
        proc, calls = _run(sub, [f"fail 1 received unexpected HTTP status: {status}", "ok"])
        assert proc.returncode == 0, status
        assert len(calls) == 2, status


def test_a_second_5xx_fails_the_push(tmp_path):
    proc, calls = _run(tmp_path, [
        "fail 1 received unexpected HTTP status: 500 Internal Server Error",
        "fail 1 received unexpected HTTP status: 500 Internal Server Error",
        "ok",
    ])
    assert proc.returncode == 1
    assert len(calls) == 2


def test_a_non_5xx_failure_fails_at_once(tmp_path):
    for msg in (
        "unauthorized: authentication required",
        "denied: requested access to the resource is denied",
        "received unexpected HTTP status: 404 Not Found",
        "An image does not exist locally with the tag: registry.example/grug-api",
    ):
        sub = tmp_path / str(abs(hash(msg)))
        sub.mkdir()
        proc, calls = _run(sub, [f"fail 1 {msg}", "ok"])
        assert proc.returncode == 1, msg
        assert len(calls) == 1, msg
        assert "retrying" not in proc.stderr, msg


def test_a_terminated_push_exits_and_leaves_no_temp_file(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/usr/bin/env bash\nexec sleep 30\n")
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = dict(os.environ)
    env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", TMPDIR=str(tmp), PUSH_RETRY_DELAY="0")
    proc = subprocess.Popen(["bash", str(_SCRIPT), _REF], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not any(tmp.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert any(tmp.iterdir()), "the script never made its temp file"
    time.sleep(0.2)
    proc.send_signal(signal.SIGTERM)
    rc = proc.wait(timeout=10)
    assert rc == 143
    assert list(tmp.iterdir()) == []


def test_deploy_pushes_through_the_retry():
    wf = yaml.safe_load(_DEPLOY.read_text())
    step = next(s for s in wf["jobs"]["deploy"]["steps"]
                if s.get("name", "").startswith("Build + push images"))
    assert "docker push" not in step["run"]
    assert 'bash scripts/push_retry.sh "$REGISTRY_HOST/grug-$svc:${GITHUB_SHA}"' in step["run"]
    assert "scripts/push_retry.sh" in wf[True]["push"]["paths"]
