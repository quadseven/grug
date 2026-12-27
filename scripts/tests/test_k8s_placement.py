"""Long-running grug pods prefer the OCI zones over the home LAN nodes.

The lan zone's arm64 nodes are small and also carry pinned stateful
workloads. With only a zone spread, one replica of each grug deployment
landed on one of them and held it above 90% of allocatable memory
(2026-10-05) while an OCI node was 17% requested. The preference must stay
SOFT so a lan node still takes the pod when both OCI nodes are down.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_K8S = Path(__file__).resolve().parents[2] / "k8s"
_DEPLOYMENTS = ["api-deployment.yaml", "consumer-deployment.yaml", "webhook-deployment.yaml"]


def _spec(name: str) -> dict:
    docs = [d for d in yaml.safe_load_all((_K8S / name).read_text()) if d]
    (dep,) = [d for d in docs if d.get("kind") == "Deployment"]
    return dep["spec"]["template"]["spec"]


def _required_terms(name: str) -> list[dict]:
    node_aff = _spec(name)["affinity"].get("nodeAffinity", {})
    return node_aff.get("requiredDuringSchedulingIgnoredDuringExecution", {}).get("nodeSelectorTerms", [])


@pytest.mark.parametrize("name", _DEPLOYMENTS)
def test_never_schedules_on_memory_constrained_nodes(name):
    # Private tracker. Terms are ORed, so EVERY term must carry the exclusion.
    terms = _required_terms(name)
    assert terms
    for term in terms:
        assert any(
            e["key"] == "memory-constrained" and e["operator"] == "DoesNotExist" for e in term["matchExpressions"]
        ), term


@pytest.mark.parametrize("name", _DEPLOYMENTS)
def test_still_requires_arm64(name):
    assert _spec(name)["nodeSelector"]["kubernetes.io/arch"] == "arm64"
    for term in _required_terms(name):
        assert any(
            e["key"] == "kubernetes.io/arch" and e["operator"] == "In" and e["values"] == ["arm64"]
            for e in term["matchExpressions"]
        ), term


@pytest.mark.parametrize("name", _DEPLOYMENTS)
def test_prefers_oci_zones_softly(name):
    node_aff = _spec(name)["affinity"].get("nodeAffinity", {})
    # The only REQUIRED terms are the arch pin and the mini exclusion; a
    # required zone term would turn this soft preference hard.
    for term in _required_terms(name):
        assert all(e["key"] != "topology.kubernetes.io/zone" for e in term["matchExpressions"])
    # Weight 100, the max: a low weight is outscored by the zone spread and
    # the pods drift back onto the lan nodes.
    zones = [
        (p["weight"], set(e["values"]))
        for p in node_aff.get("preferredDuringSchedulingIgnoredDuringExecution", [])
        for e in p["preference"]["matchExpressions"]
        if e["key"] == "topology.kubernetes.io/zone" and e["operator"] == "In"
    ]
    assert (100, {"oci-iad", "oci-ord"}) in zones


@pytest.mark.parametrize("name", _DEPLOYMENTS)
def test_zone_spread_stays_soft(name):
    # A dead zone counts as an empty one, so a strict zone rule could hold back
    # the replacement pod.
    zones = [c for c in _spec(name)["topologySpreadConstraints"] if c["topologyKey"] == "topology.kubernetes.io/zone"]
    assert [c["whenUnsatisfiable"] for c in zones] == ["ScheduleAnyway"]


@pytest.mark.parametrize("name", _DEPLOYMENTS)
def test_the_two_copies_never_share_a_machine(name):
    # On 2026-12-27 a rollout put both copies of all three on one OCI node:
    # every other rule here is a wish. Three machines take these pods, so with
    # one of them down the second copy still has a place.
    (rule,) = [c for c in _spec(name)["topologySpreadConstraints"] if c["topologyKey"] == "kubernetes.io/hostname"]
    assert (rule["maxSkew"], rule["whenUnsatisfiable"]) == (1, "DoNotSchedule")
    assert rule["labelSelector"] == {"matchLabels": {"app": "grug-" + name.removesuffix("-deployment.yaml")}}
    # Count one version at a time: else the extra pod of a rollout finds both
    # OCI nodes taken and goes to the small lan node.
    assert rule["matchLabelKeys"] == ["pod-template-hash"]


def _env(name: str) -> dict:
    (container,) = [c for c in _spec(name)["containers"] if c.get("env")][:1]
    return {e["name"]: e.get("value") for e in container["env"]}


def test_cave_models_match_the_webhook():
    # Both services call the same Cave arms; a model only one of them asks for
    # can name a model no Spark serves while the other keeps working.
    consumer, webhook = _env("consumer-deployment.yaml"), _env("webhook-deployment.yaml")
    for key in ("GRUG_CAVE_JUDGE_MODEL", "GRUG_CAVE_REVIEW_MODEL", "GRUG_CAVE_REASONER_MODEL"):
        assert consumer.get(key) == webhook.get(key), key


def test_the_judge_and_the_second_reader_ask_for_the_local_model_by_name():
    # The review model is already asked for by name; `spark:warm-any` lets the
    # router pick, so a pod that keeps it does not know who answers.
    for name in ("consumer-deployment.yaml", "webhook-deployment.yaml"):
        env = _env(name)
        named = env["GRUG_CAVE_REVIEW_MODEL"]
        assert named and named != "spark:warm-any", name
        assert env["GRUG_CAVE_JUDGE_MODEL"] == named, name
        assert env["GRUG_CAVE_REASONER_MODEL"] == named, name


def test_consumer_queue_telemetry_interval_is_300_seconds():
    """#2259 sets the interval to 300 seconds, the consumer clamp's cap.

    The expected value comes from that ticket, not from the manifest. The
    webhook runs no queue-telemetry loop, so the knob belongs only on the
    consumer.
    """
    assert _env("consumer-deployment.yaml").get("GRUG_QUEUE_TELEMETRY_INTERVAL_S") == "300"
    assert "GRUG_QUEUE_TELEMETRY_INTERVAL_S" not in _env("webhook-deployment.yaml")
