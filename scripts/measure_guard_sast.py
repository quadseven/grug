#!/usr/bin/env python3
"""Measure the Guard planted SAST corpus on the DEPLOYED consumer image (#1704).

The one-off Job definition. This script reads the live consumer Deployment,
renders a one-off Job from that Deployment's OWN pod template, applies it,
waits for it, collects the JSON report from the Job logs, prints the report,
and deletes the Job. The Job runs services/webhook/guard_sast_counts.py with
the Deployment's immutable image digest, so per-language counts come from the
exact bytes production reviews with.

Deliberately NOT kubectl exec into a running consumer: exec would measure
whatever binary state one live pod happens to be in, inside its review
process. The only writes here are one Job create and its deletion - on
success the Job is deleted; on failure it is LEFT in place as evidence
(ttlSecondsAfterFinished removes it within an hour either way).

The render inherits the consumer's pod template wholesale - service account,
envFrom, volumes, imagePullSecrets, securityContext, scheduling constraints -
so judge configuration and the service identity stay in lockstep with
production instead of a second env copy in this repo drifting apart. The
render only changes what a measurement needs:

  - restartPolicy Never and an activeDeadlineSeconds ceiling (a Job, not a
    server; a hung measurement must die, not restart);
  - the image VERBATIM from the live Deployment (already digest-pinned; a
    tag ref would measure an image that can change under the run);
  - the container command/env swap that runs the harness (probes dropped -
    there is no traffic to probe; the digest rides in an env var so the
    command never embeds cluster state).

usage:
  python scripts/measure_guard_sast.py [--namespace grug]
      [--deployment grug-consumer] [--job-name grug-guard-sast-measure]
      [--wait-seconds 960] [--output FILE] [--keep]

Requires kubectl on PATH with a context that can read the Deployment and
create/delete Jobs in the namespace (the k8s-prod environment binding). The
report is printed on stdout (and written to --output when given); refusal
reasons and progress go to stderr. The registry host is never printed - only
sha256 digests.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# The harness writes the report to a file, echoes this exact line, and cats
# the report after it; Job logs hold pod boilerplate we must not parse.
_REPORT_SENTINEL = "---REPORT---"
_MEASURE_ENV = "GRUG_MEASURE_DIGEST"
_MEASURE_COMMAND = (
    'python guard_sast_counts.py --image-digest "$GRUG_MEASURE_DIGEST" '
    "--output /tmp/guard-sast.json && "
    f'echo {_REPORT_SENTINEL} && cat /tmp/guard-sast.json'
)
# The consumer's own review budget is 800s (GRUG_REVIEW_JOB_TIMEOUT_S); the
# measurement adds the scan gate's engine runs on top, so give the pod 900s
# and the poller 60s more than the pod gets.
_MEASURE_DEADLINE_S = 900
_WAIT_SECONDS = 960
_POLL_INTERVAL_S = 5
_DIGEST_PIN_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


def _digest_of(image: str) -> str:
    # _DIGEST_PIN_RE guarantees the part after "@" is already sha256:<64 hex>.
    return image.rsplit("@", 1)[1]


def render_job(
    deployment: dict,
    *,
    job_name: str,
    deadline_s: int = _MEASURE_DEADLINE_S,
    ttl_s: int = 3600,
) -> dict:
    """Build the one-off Job from the live consumer pod template.

    Refuses anything the measurement does not assume: a template without
    exactly one container (the command swap targets it), an image that is
    not digest-pinned (measuring a movable tag is not a measurement), or a
    template still carrying a deploy-time PLACEHOLDER (the render must come
    from the LIVE object, whose substitutions already happened)."""
    try:
        pod = copy.deepcopy(deployment["spec"]["template"])
        namespace = deployment["metadata"]["namespace"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"not a Deployment object: missing {exc}") from exc
    containers = pod["spec"].get("containers") or []
    if len(containers) != 1:
        raise ValueError(
            f"expected exactly one container in the consumer pod template, "
            f"found {len(containers)}"
        )
    if "PLACEHOLDER" in json.dumps(deployment):
        raise ValueError(
            "the deployment still carries a deploy-time PLACEHOLDER; the "
            "render must come from the live object, not the manifest"
        )
    image = containers[0].get("image") or ""
    if not _DIGEST_PIN_RE.fullmatch(image):
        raise ValueError(
            "the deployed consumer image is not pinned by digest; refusing to "
            "measure a ref that can change under the run"
        )

    pod["metadata"].setdefault("labels", {})["app"] = job_name
    spec = pod["spec"]
    spec["restartPolicy"] = "Never"
    spec["activeDeadlineSeconds"] = deadline_s
    container = containers[0]
    container.pop("args", None)
    container.pop("readinessProbe", None)
    container.pop("livenessProbe", None)
    container.pop("startupProbe", None)
    container["command"] = ["/bin/sh", "-ec", _MEASURE_COMMAND]
    env = [
        entry
        for entry in container.get("env") or ()
        if isinstance(entry, dict) and entry.get("name") != _MEASURE_ENV
    ]
    env.append({"name": _MEASURE_ENV, "value": _digest_of(image)})
    container["env"] = env
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name, "namespace": namespace},
        "spec": {
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": ttl_s,
            "template": pod,
        },
    }


def extract_report(logs: str) -> dict:
    """The JSON report after the sentinel line; refuse anything else.

    A sentinel that never appeared, a non-JSON tail, or a tail without the
    record's keys is a broken measurement, not an empty one."""
    lines = logs.splitlines()
    try:
        index = lines.index(_REPORT_SENTINEL)
    except ValueError as exc:
        raise RuntimeError("the measurement Job printed no report sentinel") from exc
    tail = "\n".join(lines[index + 1 :]).strip()
    if not tail:
        raise RuntimeError("the report sentinel printed but the report is empty")
    try:
        report = json.loads(tail)
    except json.JSONDecodeError as exc:
        raise RuntimeError("the text after the report sentinel is not JSON") from exc
    if (
        not isinstance(report, dict)
        or "image_digest" not in report
        or "counts" not in report
    ):
        raise RuntimeError(
            "the report is not a measurement record (image_digest/counts missing)"
        )
    return report


def _last_stderr(proc: subprocess.CompletedProcess) -> str:
    return (proc.stderr.strip().splitlines() or ["(no stderr)"])[-1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--namespace", default="grug")
    parser.add_argument("--deployment", default="grug-consumer")
    parser.add_argument("--job-name", default="grug-guard-sast-measure")
    parser.add_argument("--wait-seconds", type=int, default=_WAIT_SECONDS)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--keep", action="store_true",
        help="do not delete the Job on success (it still expires via "
        "ttlSecondsAfterFinished)",
    )
    args = parser.parse_args(argv)

    def kubectl(*kubectl_args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["kubectl", "-n", args.namespace, *kubectl_args],
            capture_output=True, text=True, check=False, timeout=120,
        )

    def refuse(message: str) -> int:
        print(f"measurement refused: {message}", file=sys.stderr)
        return 2

    read = kubectl("get", "deployment", args.deployment, "-o", "json")
    if read.returncode != 0:
        return refuse(
            f"could not read the {args.deployment} Deployment: {_last_stderr(read)}"
        )
    try:
        deployment = json.loads(read.stdout)
        job = render_job(deployment, job_name=args.job_name)
    except (json.JSONDecodeError, ValueError) as exc:
        return refuse(str(exc))
    digest = _digest_of(job["spec"]["template"]["spec"]["containers"][0]["image"])

    clear = kubectl("delete", "job", args.job_name, "--ignore-not-found=true")
    if clear.returncode != 0:
        return refuse(
            f"could not clear a previous measurement Job: {_last_stderr(clear)}"
        )
    with tempfile.TemporaryDirectory(prefix="grug-measure-") as tmp:
        rendered_file = Path(tmp) / "job.json"
        rendered_file.write_text(json.dumps(job), encoding="utf-8")
        created = kubectl("create", "-f", str(rendered_file))
    if created.returncode != 0:
        return refuse(f"could not create the measurement Job: {_last_stderr(created)}")
    print(
        f"measurement Job {args.job_name} created (digest {digest}, deadline "
        f"{job['spec']['template']['spec']['activeDeadlineSeconds']}s)",
        file=sys.stderr,
    )

    deadline = time.monotonic() + args.wait_seconds
    status: dict = {}
    while True:
        poll = kubectl("get", "job", args.job_name, "-o", "json")
        if poll.returncode == 0:
            try:
                status = json.loads(poll.stdout).get("status") or {}
            except json.JSONDecodeError:
                status = {}
            if status.get("succeeded"):
                break
            if status.get("failed"):
                return _job_failed(args, kubectl, digest)
        if time.monotonic() >= deadline:
            return _job_failed(args, kubectl, digest)
        time.sleep(_POLL_INTERVAL_S)

    logs = kubectl("logs", f"job/{args.job_name}")
    if logs.returncode != 0:
        return refuse(
            f"could not read the measurement Job's logs: {_last_stderr(logs)}"
        )
    try:
        report = extract_report(logs.stdout)
    except RuntimeError as exc:
        return refuse(str(exc))

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")

    if not args.keep:
        kubectl("delete", "job", args.job_name, "--ignore-not-found=true")
    print(
        f"measured digest {digest} on {args.deployment}; "
        f"{'kept' if args.keep else 'deleted'} Job {args.job_name}",
        file=sys.stderr,
    )
    return 0


def _job_failed(args: argparse.Namespace, kubectl, digest: str) -> int:
    """Report a failed/timed-out measurement and LEAVE the Job for evidence."""
    poll = kubectl(
        "get", "job", args.job_name, "-o", "jsonpath={.status.conditions}"
    )
    print(
        f"measurement failed or timed out for digest {digest}; the Job "
        f"{args.job_name} is left in place (ttlSecondsAfterFinished removes "
        f"it within an hour). Conditions: {poll.stdout.strip() or '(unknown)'}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
