"""Restart-resilience manifest pins (grug#1275).

A consumer rollout must never drop review capacity or kill a review
mid-flight: surge-first strategy, and a termination grace sized to the
review deadline so the SIGTERM hand-back (SQS lease reset, claim
released) always completes before SIGKILL.
"""
from __future__ import annotations

from pathlib import Path

import yaml

import consumer

K8S = Path(__file__).resolve().parents[3] / "k8s"


def _load(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((K8S / name).read_text()) if d]


def _consumer() -> dict:
    (doc,) = [d for d in _load("consumer-deployment.yaml") if d["kind"] == "Deployment"]
    return doc


def _env(container: dict) -> dict[str, str]:
    return {e["name"]: str(e.get("value", "")) for e in container.get("env", [])}


def test_consumer_rollout_surges_and_never_dips_below_full_capacity():
    spec = _consumer()["spec"]
    assert spec["replicas"] == 2
    assert spec["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}


def test_consumer_runs_four_rerun_workers_per_pod_for_eight_slots():
    """#2232: 8 slots (4 per pod x 2 replicas), up from the 6-slot budget of
    the #701 split, because Elder reviews waited ~24 min for a slot while the
    workers sat idle on the network. The first try (#2236) was reverted after
    two review-deadline restarts; the GitHub retry backoff now ends when a
    review is cancelled. The Postgres pool must stay above the per-pod worker
    count, because each worker's claim heartbeat also holds a connection."""
    doc = _consumer()
    env = _env(doc["spec"]["template"]["spec"]["containers"][0])
    workers = int(env["GRUG_RERUN_WORKERS"])
    assert workers == 4
    assert workers * doc["spec"]["replicas"] == 8
    assert int(env["GRUG_PG_POOL_MAX"]) > workers


def test_consumer_pdb_still_lets_a_node_drain():
    """A rollout ignores PDBs, so capacity through a deploy comes from the
    strategy above. The PDB must keep allowing one voluntary disruption:
    maxUnavailable 0 would block every node drain forever."""
    docs = _load("pdb.yaml")
    consumer = next(d for d in docs if d["metadata"]["name"] == "grug-consumer")
    assert consumer["spec"].get("minAvailable") == 1
    assert consumer["spec"].get("maxUnavailable") != 0


def test_consumer_grace_period_is_sized_to_the_review_deadline():
    doc = _consumer()
    pod = doc["spec"]["template"]["spec"]
    container = pod["containers"][0]
    review_timeout = int(_env(container)["GRUG_REVIEW_JOB_TIMEOUT_S"])
    # A review that began right before SIGTERM reaches its deadline and has 60s
    # to publish; the hand-back of what is left then fits before SIGKILL.
    assert consumer._SHUTDOWN_DRAIN_S >= review_timeout + 60
    assert (
        pod["terminationGracePeriodSeconds"]
        >= consumer._SHUTDOWN_DRAIN_S + consumer._REVIEW_CLEANUP_TIMEOUT_S + 30
    )
    assert "preStop" not in container.get("lifecycle", {}), (
        "no endpoints to drain: a preStop delay would keep the pod taking "
        "new reviews after it was told to stop"
    )


def test_consumer_memory_has_room_above_the_measured_use():
    """#2232: at a 1Gi limit two consumer pods were OOMKilled on 2026-12-22,
    with a sampled peak of 1022Mi and a mean of 637Mi. The limit is 1.5 times
    the old one and the request covers the mean."""
    container = _consumer()["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["limits"]["memory"] == "1536Mi"
    assert container["resources"]["requests"]["memory"] == "768Mi"
