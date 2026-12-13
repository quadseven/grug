#!/usr/bin/env python3
"""Run the Guard planted-corpus measurement OUTSIDE a container image.

The recorded measurement (#1704) wants `guard_sast_counts.py` executed on the
deployed consumer image digest — a one-off Job, or a workflow using that
digest. When neither is reachable (no `jobs` RBAC, and the registry plus the
in-cluster gateway not routable from where the run has to happen), this script
reconstructs the image's execution surface from the source tree instead:

- the same service code (run from a tree whose `services/` is byte-identical
  to the deployed build commit — verified before the run),
- the same pinned opengrep binary (the binary on PATH must report the
  `services/Dockerfile` version and hash to the Dockerfile's pinned asset
  sha256 — verified before the run),
- the same Python major.minor as the image (`python:3.13-slim` — any other
  interpreter is refused),
- the same judge configuration environment as `k8s/consumer-deployment.yaml`.

It wraps `guard_sast_counts.measure()` unchanged — same corpus, same
`scan_candidates`, same exploitability judge prompt, redaction and parsing.
One seam differs, and the report names it when it is used: with
`GRUG_LOCAL_JUDGE_*` set (and no in-cluster gateway configured), the #2064
Cave fallback is pointed at an operator-supplied OpenAI-compatible endpoint.
`_cave_judge_config` hard-appends `/v1/chat/completions` to its base URL and
hardcodes the in-cluster placeholder key; some providers serve neither shape,
so this patch takes a FULL endpoint URL and a key from the environment. The
planted corpus is synthetic data shipped in this public repo, so the
unredacted Cave-route evidence leaves no real secret.

Usage (from a checkout, with the image's requirements installed and the
pinned opengrep on PATH):

    python scripts/guard_sast_planted_local.py \
      --image-digest sha256:<64 hex of the deployed consumer digest> \
      --deployed-commit <commit the image was built from> \
      --output /tmp/guard-sast.json

Environment:
  GRUG_LOCAL_JUDGE_URL    full chat-completions URL of an OpenAI-compatible
                          endpoint (only when the in-cluster gateway is
                          unreachable; refused together with GRUG_CAVE_GATEWAY_URL)
  GRUG_LOCAL_JUDGE_MODEL  model id to send
  GRUG_LOCAL_JUDGE_KEY    bearer key for that endpoint
  GRUG_CAVE_GATEWAY_URL   set it to run the UNPATCHED in-cluster Cave route
  GRUG_DISABLED_BACKENDS  keep the deployed value (openrouter:paid,poolside,free-pool)
                          so the per-install SaaS pick is refused exactly as in
                          production and the fallback actually carries the batch
  GRUG_SAST_RULES_DIR     optional; defaults to services/webhook/sast_rules
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = REPO_ROOT / "services" / "webhook"
SHARED_DIR = REPO_ROOT / "services" / "_shared"
DOCKERFILE = REPO_ROOT / "services" / "Dockerfile"


def _fail(message: str) -> None:
    print(f"local planted-corpus run refused: {message}", file=sys.stderr)
    sys.exit(1)


def _dockerfile_pins(dockerfile: Path) -> dict:
    """The opengrep and interpreter pins the deployed image builds with.

    Read from `services/Dockerfile` instead of restated here, so a pin bump
    cannot leave this runner verifying a stale value. The two asset digests
    are the same ones the image's `opengrep-fetch` stage checks the download
    against, selected by this host's architecture."""
    version: str | None = None
    sha_by_arch: dict[str, str] = {}
    python_base: tuple[int, int] | None = None
    for raw in dockerfile.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if m := re.fullmatch(r"ARG OPENGREP_VERSION=(\S+)", line):
            version = m.group(1)
        if m := re.fullmatch(r"ARG OPENGREP_SHA256_(AARCH64|X86)=([0-9a-f]{64})", line):
            sha_by_arch[{"AARCH64": "aarch64", "X86": "x86_64"}[m.group(1)]] = m.group(2)
        if m := re.fullmatch(r"FROM python:(\d+)\.(\d+)-slim AS runtime", line):
            python_base = (int(m.group(1)), int(m.group(2)))
    missing = [name for name, value in (
        ("ARG OPENGREP_VERSION", version),
        ("ARG OPENGREP_SHA256_AARCH64", sha_by_arch.get("aarch64")),
        ("ARG OPENGREP_SHA256_X86", sha_by_arch.get("x86_64")),
        ("FROM python:<major>.<minor>-slim AS runtime", python_base),
    ) if value is None]
    if missing:
        _fail(f"could not read the image pins from {dockerfile}: {', '.join(missing)}")
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "aarch64": "aarch64",
            "amd64": "x86_64", "x86_64": "x86_64"}.get(machine)
    if arch is None:
        _fail(f"no Dockerfile opengrep asset pin for this architecture ({machine})")
    return {
        "opengrep_version": version,
        "opengrep_sha256": sha_by_arch[arch],
        "python": python_base,
    }


def _opengrep_binary_path(binary: str | None) -> str:
    """The engine binary to verify: the given path, else opengrep on PATH."""
    path = binary if binary is not None else shutil.which("opengrep")
    if path is None:
        _fail("opengrep not on PATH - install the Dockerfile-pinned binary first")
    return path


def _report_engine_version() -> str:
    """The `opengrep --version` output (stdout and stderr), or refuse.

    A private writable HOME: the bundled-interpreter binary dies on a
    read-only or missing one, and the process env must not decide whether
    the pin check runs (same setup as `guard_sast_counts._engine_version`)."""
    try:
        with tempfile.TemporaryDirectory(prefix="grug-sast-version-") as home:
            proc = subprocess.run(
                ["opengrep", "--version"],
                capture_output=True, text=True, check=False, timeout=120,
                env={
                    **os.environ,
                    "HOME": home,
                    "XDG_CACHE_HOME": os.path.join(home, ".cache"),
                    "PYTHONUTF8": "1", "LANG": "C.UTF-8",
                },
            )
    except (OSError, subprocess.SubprocessError) as exc:
        _fail(f"opengrep --version could not run: {exc}")
    if proc.returncode != 0:
        _fail(f"opengrep --version failed (exit {proc.returncode})")
    # The pin verdict reads stdout alone; stderr is only the fallback when the
    # binary prints no version there, so a warning banner on stderr can never
    # bless a build the real --version line contradicts.
    return (proc.stdout or "").strip() or (proc.stderr or "")


def _verify_version_pin(version_report: str, pinned: str) -> None:
    """The report must carry the pinned version as a whole token, so 9.9.90
    does not pass for 9.9.9."""
    reported = {token for line in version_report.splitlines() for token in line.split()}
    if pinned not in reported:
        _fail(
            f"opengrep on PATH does not report the Dockerfile-pinned version "
            f"{pinned} - a measurement from another engine build "
            f"is not comparable with the recorded baseline"
        )


def _verify_binary_digest(binary_path: str, pinned_sha256: str) -> None:
    try:
        digest = hashlib.sha256(Path(binary_path).read_bytes()).hexdigest()
    except OSError as exc:
        _fail(f"could not read the opengrep binary at {binary_path}: {exc}")
    if digest != pinned_sha256:
        _fail(
            f"opengrep binary at {binary_path} hashes {digest}, not the Dockerfile-pinned "
            f"asset sha256 - install the pinned release asset "
            f"(services/Dockerfile, opengrep-fetch stage)"
        )


def _verify_engine_pins(
    pins: dict,
    *,
    interpreter: tuple[int, int] | None = None,
    version_report: str | None = None,
    binary: str | None = None,
) -> None:
    """Refuse to run unless this host's interpreter and engine match the image
    pins. The docstring's reconstruction claims are checked here, not taken on
    the operator's word: the keyword arguments are the test seams (the live
    check derives every value from this host)."""
    python_base = interpreter if interpreter is not None else (sys.version_info[0], sys.version_info[1])
    if python_base != pins["python"]:
        _fail(
            f"interpreter {python_base[0]}.{python_base[1]} does not match the image base "
            f"python:{pins['python'][0]}.{pins['python'][1]}-slim - run under that major.minor"
        )
    binary_path = _opengrep_binary_path(binary)
    _verify_version_pin(
        version_report if version_report is not None else _report_engine_version(),
        pins["opengrep_version"],
    )
    _verify_binary_digest(binary_path, pins["opengrep_sha256"])


def _check_environment() -> None:
    gateway = os.getenv("GRUG_CAVE_GATEWAY_URL", "").strip()
    local_url = os.getenv("GRUG_LOCAL_JUDGE_URL", "").strip()
    if gateway and local_url:
        _fail(
            "both GRUG_CAVE_GATEWAY_URL and GRUG_LOCAL_JUDGE_URL are set - "
            "the report could not name the judge route; unset one"
        )
    if local_url and not (os.getenv("GRUG_LOCAL_JUDGE_MODEL", "").strip()
                          and os.getenv("GRUG_LOCAL_JUDGE_KEY", "").strip()):
        _fail("GRUG_LOCAL_JUDGE_URL needs GRUG_LOCAL_JUDGE_MODEL and GRUG_LOCAL_JUDGE_KEY")
    _verify_engine_pins(_dockerfile_pins(DOCKERFILE))
    if not (SERVICE_DIR / "guard_sast_counts.py").is_file():
        _fail(f"harness not found at {SERVICE_DIR / 'guard_sast_counts.py'}")


def _verify_tree(deployed_commit: str | None) -> dict:
    """Record which tree the measurement ran against."""
    tree = {"repo_root": str(REPO_ROOT)}
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip()
    tree["head"] = head
    if deployed_commit:
        diff = subprocess.run(
            ["git", "diff", "--stat", deployed_commit, "HEAD", "--", "services/"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        tree["services_differs_from_deployed_commit"] = bool(diff)
        if diff:
            _fail(f"services/ differs from the deployed commit {deployed_commit}:\n{diff}")
        tree["deployed_commit"] = deployed_commit
    return tree


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image-digest", required=True,
                        help="the deployed consumer image digest this run stands in for")
    parser.add_argument("--deployed-commit",
                        help="commit the deployed image was built from; refuses if services/ diverged")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    _check_environment()
    if not os.getenv("GRUG_SAST_RULES_DIR"):
        os.environ["GRUG_SAST_RULES_DIR"] = str(SERVICE_DIR / "sast_rules")

    sys.path.insert(0, str(SHARED_DIR))
    sys.path.insert(0, str(SERVICE_DIR))

    local_url = os.getenv("GRUG_LOCAL_JUDGE_URL", "").strip()
    judge_route: dict = {"kind": "in-cluster cave gateway (unpatched)"}
    if local_url:
        # Patch ONLY the Cave-config seam the #2064 fallback reads. The
        # exploitability judge prompt, batching, redaction rules and verdict
        # parsing all stay the shipped code paths.
        os.environ.setdefault("GRUG_REVIEW_LLM_TIMEOUT_S", "330")
        from llm_backend import Backend
        from llm_client import _CAVE_THINKING_OFF

        def _local_cave_config():
            from llm_backend import BackendConfig
            return BackendConfig(
                backend=Backend.CAVE,
                url=local_url,
                model=os.environ["GRUG_LOCAL_JUDGE_MODEL"].strip(),
                key_loader=lambda: os.environ["GRUG_LOCAL_JUDGE_KEY"].strip(),
                extra_body={**_CAVE_THINKING_OFF, "max_tokens": 4_096},
                timeout_seconds=float(os.environ["GRUG_REVIEW_LLM_TIMEOUT_S"]),
            )

        import personas.code_reviewer.sast as sast_module
        sast_module._cave_judge_config = _local_cave_config
        judge_route = {
            "kind": "DEVIATION: local judge endpoint",
            "url": local_url,
            "model": os.environ["GRUG_LOCAL_JUDGE_MODEL"].strip(),
            "note": (
                "the deployed consumer image could not be reached from where "
                "this run executed, so the #2064 Cave fallback was pointed at "
                "an operator-supplied OpenAI-compatible endpoint; the judge "
                "prompt, batching and parsing are unchanged"
            ),
        }
        print(f"JUDGE ROUTE (deviation): {local_url}", file=sys.stderr)
    else:
        print("JUDGE ROUTE: in-cluster cave gateway (unpatched)", file=sys.stderr)

    from guard_sast_counts import measure

    disabled = os.getenv("GRUG_DISABLED_BACKENDS", "")
    print(f"GRUG_DISABLED_BACKENDS={disabled or '<unset>'} (deployed: openrouter:paid,poolside,free-pool)",
          file=sys.stderr)

    report = measure(args.image_digest)
    report["judge_route"] = judge_route
    report["local_run"] = {
        **_verify_tree(args.deployed_commit),
        "rules_dir": os.environ["GRUG_SAST_RULES_DIR"],
    }
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
