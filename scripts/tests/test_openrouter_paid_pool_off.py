"""Every grug container that reads the shared OpenRouter key keeps its paid pool off.

The shared key now carries a small credit limit that belongs to one fleet
lane outside grug, tracked in the infrastructure repo. Grug must stay on the
key's `:free` models, so every container given the key sets
`GRUG_DISABLED_BACKENDS` with
`openrouter:paid` (or all of `openrouter`). The API pod had the key and no
such entry, so its pre-PR review fallback could send the paid default model.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_K8S = Path(__file__).resolve().parents[2] / "k8s"


def _containers(node):
    if isinstance(node, dict):
        if "env" in node and "name" in node and isinstance(node["env"], list):
            yield node
        for v in node.values():
            yield from _containers(v)
    elif isinstance(node, list):
        for v in node:
            yield from _containers(v)


def _keyed_containers():
    out = []
    for path in sorted(_K8S.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text()):
            for c in _containers(doc or {}):
                env = {
                    e.get("name"): e.get("value")
                    for e in c["env"]
                    if isinstance(e, dict)
                }
                if "GRUG_OPENROUTER_API_KEY_SSM" in env:
                    out.append(pytest.param(env, id=f"{path.name}:{c['name']}"))
    return out


_KEYED = _keyed_containers()


def test_the_key_is_mounted_somewhere():
    # The api, webhook, consumer and poller containers all read it today.
    assert len(_KEYED) >= 4


@pytest.mark.parametrize("env", _KEYED)
def test_a_container_with_the_key_switches_the_paid_pool_off(env):
    entries = {
        e.strip().lower() for e in (env.get("GRUG_DISABLED_BACKENDS") or "").split(",")
    }
    assert entries & {"openrouter:paid", "openrouter"}, env.get(
        "GRUG_DISABLED_BACKENDS"
    )
