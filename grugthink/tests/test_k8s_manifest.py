"""The grugthink manifest keeps one replica serving through a host loss.

State lives in Postgres and one replica holds the Discord lease, so the
Deployment runs two replicas that never share a host, rolls without dropping
below one, and a PodDisruptionBudget holds one up through a drain.
"""

from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "deployment.yaml"


def _docs():
    return [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]


def _one(kind):
    found = [d for d in _docs() if d["kind"] == kind]
    assert len(found) == 1, f"expected one {kind}, found {len(found)}"
    return found[0]


def test_two_replicas_roll_without_dropping_below_one():
    spec = _one("Deployment")["spec"]
    assert spec["replicas"] == 2
    assert spec["strategy"]["type"] == "RollingUpdate"
    assert spec["strategy"]["rollingUpdate"]["maxUnavailable"] == 0


def test_replicas_never_share_a_host():
    pod = _one("Deployment")["spec"]["template"]["spec"]
    terms = pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert {"labelSelector": {"matchLabels": {"app": "grugthink"}}, "topologyKey": "kubernetes.io/hostname"} in terms
    assert "kubernetes.io/hostname" not in pod.get("nodeSelector", {}), "a hostname pin defeats the spread"


def test_a_disruption_budget_keeps_one_replica():
    pdb = _one("PodDisruptionBudget")
    assert pdb["spec"]["minAvailable"] == 1
    assert pdb["spec"]["selector"]["matchLabels"] == {"app": "grugthink"}


def test_no_pod_mounts_a_volume_claim():
    pod = _one("Deployment")["spec"]["template"]["spec"]
    assert not [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert not [d for d in _docs() if d["kind"] == "PersistentVolumeClaim"]


def test_pods_advertise_their_address_and_have_time_to_hand_over():
    pod = _one("Deployment")["spec"]["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["GRUGTHINK_POD_IP"]["valueFrom"]["fieldRef"]["fieldPath"] == "status.podIP"
    assert pod["terminationGracePeriodSeconds"] >= 30
