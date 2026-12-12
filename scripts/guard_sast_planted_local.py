#!/usr/bin/env python3
"""Run the Guard planted-corpus measurement OUTSIDE a container image.

The recorded measurement (#1704) wants `guard_sast_counts.py` executed on the
deployed consumer image digest — a one-off Job, or a workflow using that
digest. When neither is reachable (no `jobs` RBAC, and the registry plus the
in-cluster gateway not routable from where the run has to happen), this script
reconstructs the image's execution surface from the source tree instead:

- the same service code (run from a tree whose `services/` is byte-identical
  to the deployed build commit — verify with `git diff <deployed-commit> -- services/`),
- the same pinned opengrep binary (version + sha256 from `services/Dockerfile`),
- the same Python major.minor as the image (`python:3.13-slim`),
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
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = REPO_ROOT / "services" / "webhook"
SHARED_DIR = REPO_ROOT / "services" / "_shared"


def _fail(message: str) -> None:
    print(f"local planted-corpus run refused: {message}", file=sys.stderr)
    sys.exit(1)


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
    if subprocess.run(["sh", "-c", "command -v opengrep >/dev/null"], check=False).returncode != 0:
        _fail("opengrep not on PATH - install the Dockerfile-pinned binary first")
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
