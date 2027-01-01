"""The fallback lane's switch is named in every pod that has the lane (#2260).

A pod without the name sends its jobs to the old queue while another stores
rows, and a consumer without it never starts the worker for stored rows.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

K8S = Path(__file__).resolve().parents[3] / "k8s"
LANE = "GRUG_FALLBACK_ENABLED_SSM"
ROWS = "GRUG_FALLBACK_POSTGRES_ENABLED_SSM"
# Source: the parameter infra/pulumi/__main__.py creates.
ROWS_PARAMETER = "/grug/elder-fallback-postgres-enabled"


def _containers(node: object) -> list[dict]:
    """Every container of a manifest, however deep its pod template sits."""
    if isinstance(node, list):
        return [c for item in node for c in _containers(item)]
    if not isinstance(node, dict):
        return []
    found = [c for c in node.get("containers") or [] if isinstance(c, dict)]
    return found + [c for value in node.values() for c in _containers(value)]


def _lane_pods() -> dict[str, dict[str, str]]:
    pods = {}
    for path in sorted(K8S.glob("*.yaml")):
        for container in _containers(list(yaml.safe_load_all(path.read_text()))):
            env = {e["name"]: e.get("value", "") for e in container.get("env") or []}
            if LANE in env:
                pods[path.name] = env
    return pods


def test_the_consumer_has_the_lane():
    assert "consumer-deployment.yaml" in _lane_pods()


@pytest.mark.parametrize("name", sorted(_lane_pods()))
def test_every_pod_with_the_lane_names_the_rows_switch(name):
    assert _lane_pods()[name].get(ROWS) == ROWS_PARAMETER
