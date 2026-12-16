"""#2076: a kubectl call retries once on a transient API-server error.

deploy.k8s run 48404572168 stopped at 21:05Z on 2026-12-09 because one
`kubectl apply -f -` could not download the API server's openapi document
("failed to download openapi ... Client.Timeout"). A re-run passed. These
tests run the kubectl shim (scripts/kube-shim/kubectl) against a fake real
kubectl, the same way test_rollout_gate runs its script.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SHIM = _ROOT / "scripts" / "kube-shim" / "kubectl"
_DEPLOY = _ROOT / ".github" / "workflows" / "deploy.k8s.yml"

_OPENAPI = (
    'error: error validating "STDIN": error validating data: failed to download openapi: '
    "unexpected error when reading response body. Please retry. Original error: "
    "net/http: request canceled (Client.Timeout or context cancellation while reading body)"
)

# The fake real kubectl: logs each call and its stdin, then answers from a
# queue of outcomes in $OUTCOMES (one line each: "ok", or "fail <code> <msg>").
_FAKE = r"""#!/usr/bin/env bash
n=$(( $(wc -l < "$CALLS") + 1 ))
echo "$*" >> "$CALLS"
if [ -n "${STDIN_LOG:-}" ]; then cat > "$STDIN_LOG.$n"; fi
line=$(sed -n "${n}p" "$OUTCOMES")
case "$line" in
  ok*) echo "applied $n"; exit 0 ;;
  fail*) set -- $line; code=$2; shift 2; echo "$*" >&2; exit "$code" ;;
esac
echo "no outcome for call $n" >&2; exit 99
"""


def _run(tmp_path: Path, outcomes: list[str], args: list[str], stdin: str | None = None,
         log_stdin: bool = False) -> tuple[subprocess.CompletedProcess, list[str]]:
    real = tmp_path / "real-kubectl"
    real.write_text(_FAKE)
    real.chmod(real.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "outcomes").write_text("\n".join(outcomes) + "\n")
    (tmp_path / "calls").write_text("")
    env = dict(os.environ)
    env.update(
        KUBECTL_REAL=str(real),
        KUBE_RETRY_DELAY="0",
        CALLS=str(tmp_path / "calls"),
        OUTCOMES=str(tmp_path / "outcomes"),
    )
    if log_stdin:
        env["STDIN_LOG"] = str(tmp_path / "stdin")
    proc = subprocess.run(
        ["bash", str(_SHIM), *args], env=env, input=stdin, capture_output=True,
        text=True, timeout=30,
    )
    return proc, (tmp_path / "calls").read_text().splitlines()


def test_a_call_that_succeeds_runs_once(tmp_path):
    proc, calls = _run(tmp_path, ["ok"], ["-n", "grug", "get", "deploy"])
    assert proc.returncode == 0, proc.stderr
    assert calls == ["-n grug get deploy"]
    assert proc.stdout == "applied 1\n"


def test_an_openapi_timeout_is_retried_once_and_the_retry_wins(tmp_path):
    proc, calls = _run(tmp_path, [f"fail 1 {_OPENAPI}", "ok"], ["-n", "grug", "get", "deploy"])
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 2
    assert "failed to download openapi" in proc.stderr
    assert "retrying once" in proc.stderr


def test_a_second_transient_failure_is_final(tmp_path):
    proc, calls = _run(tmp_path, [f"fail 1 {_OPENAPI}", "fail 1 dial tcp: i/o timeout", "ok"],
                       ["-n", "grug", "get", "deploy"])
    assert proc.returncode == 1
    assert len(calls) == 2
    assert "i/o timeout" in proc.stderr


def test_a_real_error_fails_at_once_with_its_exit_code(tmp_path):
    proc, calls = _run(
        tmp_path,
        ['fail 1 Error from server (Forbidden): deployments.apps "x" is forbidden', "ok"],
        ["-n", "grug", "get", "deploy", "x"],
    )
    assert proc.returncode == 1
    assert len(calls) == 1
    assert "Forbidden" in proc.stderr
    assert "retrying" not in proc.stderr


def test_the_retry_notice_never_echoes_the_arguments(tmp_path):
    proc, _ = _run(tmp_path, [f"fail 1 {_OPENAPI}", "ok"],
                   ["create", "secret", "docker-registry", "x", "--docker-password=PASSWORD_PLACEHOLDER"])
    assert proc.returncode == 0, proc.stderr
    assert "PASSWORD_PLACEHOLDER" not in proc.stderr + proc.stdout


def test_a_rollout_timeout_is_not_treated_as_transient(tmp_path):
    proc, calls = _run(tmp_path, ["fail 1 error: timed out waiting for the condition", "ok"],
                       ["-n", "grug", "rollout", "status", "deploy/grug-api"])
    assert proc.returncode == 1
    assert len(calls) == 1


def test_a_rollout_verdict_outranks_a_lost_connection_warning(tmp_path):
    proc, calls = _run(
        tmp_path,
        ["fail 1 error: deployment grug-api exceeded its progress deadline; i/o timeout", "ok"],
        ["-n", "grug", "rollout", "status", "deploy/grug-api"],
    )
    assert proc.returncode == 1
    assert len(calls) == 1


def test_a_server_side_overload_is_not_retried(tmp_path):
    # Narrow on purpose, as the infra repo's helper: only connect and timeout
    # errors are transient.
    proc, calls = _run(
        tmp_path,
        ["fail 1 Error from server (ServiceUnavailable): the server is currently unable to handle the request", "ok"],
        ["get", "ns"],
    )
    assert proc.returncode == 1
    assert len(calls) == 1


def test_a_stdin_fed_apply_replays_the_same_input(tmp_path):
    manifest = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: grug-last-good}\n"
    proc, calls = _run(tmp_path, [f"fail 1 {_OPENAPI}", "ok"], ["apply", "-f", "-"],
                       stdin=manifest, log_stdin=True)
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 2
    assert (tmp_path / "stdin.1").read_text() == manifest
    assert (tmp_path / "stdin.2").read_text() == manifest


def test_each_transient_marker_is_retried(tmp_path):
    for msg in (
        "Unable to connect to the server: net/http: TLS handshake timeout",
        "Unable to connect to the server: dial tcp 192.0.2.10:443: connect: connection refused",
        "Error from server (Timeout): the server was unable to return a response in the time allotted",
        "Error from server: etcdserver: request timed out, context deadline exceeded",
        "dial tcp 192.0.2.10:443: i/o timeout",
        "Get https://x/api: net/http: request canceled while waiting for connection",
    ):
        sub = tmp_path / str(abs(hash(msg)))
        sub.mkdir()
        proc, calls = _run(sub, [f"fail 1 {msg}", "ok"], ["get", "ns"])
        assert proc.returncode == 0, msg
        assert len(calls) == 2, msg


def test_the_shim_finds_the_real_kubectl_on_path_past_itself(tmp_path):
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "kubectl"
    shim.write_text(_SHIM.read_text())
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "kubectl"
    real.write_text("#!/usr/bin/env bash\necho real \"$*\"\n")
    real.chmod(real.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ)
    env.pop("KUBECTL_REAL", None)
    env["PATH"] = f"{shim_dir}{os.pathsep}{real_dir}{os.pathsep}{env['PATH']}"
    proc = subprocess.run(["kubectl", "version"], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "real version\n"


def test_deploy_puts_the_shim_on_path_right_after_the_kubeconfig():
    wf = yaml.safe_load(_DEPLOY.read_text())
    steps = wf["jobs"]["deploy"]["steps"]
    names = [s.get("name", "") for s in steps]
    kube = names.index("Write kubeconfig")
    shim_step = steps[kube + 1]
    assert "scripts/kube-shim" in shim_step["run"]
    assert "GITHUB_PATH" in shim_step["run"]
    # No kubectl call runs between the kubeconfig and the shim.
    assert "kubectl" not in steps[kube].get("run", "")
    # A change to the shim redeploys like the other deploy scripts.
    assert "scripts/kube-shim/**" in wf[True]["push"]["paths"]
