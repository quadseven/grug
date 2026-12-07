"""The post-deploy edge probe must not roll back a deploy over an edge policy.

On 2026-12-07 three healthy deploys rolled back because a Cloudflare
security rule answered 403 to the runner's probe of the api /livez: the
rule keyed on where the runner reached Cloudflare, not on the deploy.
These tests run scripts/edge_probe.sh against a fake `curl` that replays
scripted (status, body) answers, the same way test_rollout_gate runs its
script against a fake `kubectl`.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_PROBE = _ROOT / "scripts" / "edge_probe.sh"
_DEPLOY = _ROOT / ".github" / "workflows" / "deploy.k8s.yml"

# Replays answer N (1-based call count) from $ANSWERS/N.code and N.body,
# repeating the last answer once the script runs past them. Records each
# call's arguments so the tests can check the Accept header.
_FAKE_CURL = r"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
n=$(wc -l < "$CALLS" | tr -d ' ')
last=$(ls "$ANSWERS"/*.code | wc -l | tr -d ' ')
[ "$n" -le "$last" ] || n=$last
out=""
while [ $# -gt 0 ]; do
  case "$1" in -o) out=$2; shift ;; esac
  shift
done
[ -n "$out" ] && cat "$ANSWERS/$n.body" > "$out"
cat "$ANSWERS/$n.code"
"""

_CF_BLOCK_JSON = (
    '{"title":"Error 1020: Access denied","status":403,"error_code":1020,'
    '"cloudflare_error":true}'
)
_CF_BLOCK_HTML = (
    "<html><title>Attention Required! | Cloudflare</title><h1>Sorry, you have "
    "been blocked</h1><p>Cloudflare Ray ID: 0000000000000000</p></html>"
)
_CF_BLOCK_TEXT = "error code: 1020"
_APP_403 = '{"detail":"Forbidden"}'


def _run(tmp_path: Path, answers: list[tuple[str, str]]) -> tuple[int, str, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(_FAKE_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
    adir = tmp_path / "answers"
    adir.mkdir()
    for i, (code, body) in enumerate(answers, start=1):
        (adir / f"{i}.code").write_text(code)
        (adir / f"{i}.body").write_text(body)
    calls = tmp_path / "calls"
    calls.write_text("")
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        ANSWERS=str(adir),
        CALLS=str(calls),
        EDGE_PROBE_ATTEMPTS="3",
        EDGE_PROBE_DELAY="0",
    )
    proc = subprocess.run(
        ["bash", str(_PROBE), "https://api.example.com/livez"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr, calls.read_text().splitlines()


def test_200_passes_on_first_answer(tmp_path: Path) -> None:
    rc, _, calls = _run(tmp_path, [("200", '{"status":"ok"}')])
    assert rc == 0
    assert len(calls) == 1


def test_transient_failure_then_200_passes(tmp_path: Path) -> None:
    rc, _, calls = _run(tmp_path, [("502", "bad gateway"), ("200", "ok")])
    assert rc == 0
    assert len(calls) == 2


def test_sustained_5xx_fails(tmp_path: Path) -> None:
    rc, out, calls = _run(tmp_path, [("502", "bad gateway")])
    assert rc == 1
    assert len(calls) == 3
    assert "last status for https://api.example.com/livez: 502" in out


def test_redirect_is_not_success(tmp_path: Path) -> None:
    rc, _, _ = _run(tmp_path, [("307", "")])
    assert rc == 1


def test_unreachable_fails(tmp_path: Path) -> None:
    rc, out, _ = _run(tmp_path, [("000", "")])
    assert rc == 1
    assert "000" in out


def test_cloudflare_block_every_time_is_exit_3(tmp_path: Path) -> None:
    for i, body in enumerate((_CF_BLOCK_JSON, _CF_BLOCK_HTML, _CF_BLOCK_TEXT)):
        sub = tmp_path / str(i)
        sub.mkdir()
        rc, out, calls = _run(sub, [("403", body)])
        assert rc == 3, body
        assert len(calls) == 3
        assert "Cloudflare blocked every probe" in out


def test_app_403_still_fails(tmp_path: Path) -> None:
    rc, _, _ = _run(tmp_path, [("403", _APP_403)])
    assert rc == 1


def test_block_mixed_with_a_real_failure_fails(tmp_path: Path) -> None:
    rc, _, _ = _run(tmp_path, [("403", _CF_BLOCK_JSON), ("502", "bad gateway")])
    assert rc == 1


def test_probe_asks_for_json_errors(tmp_path: Path) -> None:
    _, _, calls = _run(tmp_path, [("200", "ok")])
    assert "Accept: application/json" in calls[0]


def test_deploy_synthetic_warns_on_block_and_fails_otherwise() -> None:
    wf = yaml.safe_load(_DEPLOY.read_text())
    steps = wf["jobs"]["deploy"]["steps"]
    synthetic = next(s for s in steps if s.get("id") == "synthetic")
    script = synthetic["run"]
    assert "bash scripts/edge_probe.sh" in script
    assert "3) echo \"::warning::" in script
    assert '*) fail "$2"' in script
    for host in ("webhook", "api"):
        for path in ("livez", "readyz"):
            assert f'edge "https://{host}.${{GRUG_DOMAIN}}/{path}"' in script
    paths = wf[True]["push"]["paths"] if True in wf else wf["on"]["push"]["paths"]
    assert "scripts/edge_probe.sh" in paths
