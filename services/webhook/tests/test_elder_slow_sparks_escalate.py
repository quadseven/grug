"""A slow but healthy Spark must not starve the chunks behind it.

Live 2026-12-10: a nine-file private-repo diff reviewed chunk by chunk on the
Sparks. They answered every chunk, but at 100-350s each, so the staged budget
ran out with the last chunks "never attempted". The review failed as partial
twice, and `/grug improve` asked the same Sparks the same way. The ladder
never reached its next tier because no Spark call failed.

Once the Sparks' pace cannot cover the chunks left, those chunks go to the
next tier on their first attempt.
"""
from __future__ import annotations

import json
import time

import httpx
import llm_client as lc
import pytest
from llm_client import Hunk, review_diff
from review_evidence import assemble_evidence
import model_availability as availability
import provider_wire

_BASE = "https://cave.test"
_LANE = f"{_BASE}/subscription/v1/chat/completions"


@pytest.fixture(autouse=True)
def _sparks_then_lane(monkeypatch):
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _BASE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "100")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "700")
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "330")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "8000")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_FILES", "1")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS", "opencode-go,poolside,openrouter,free-pool,cave-reasoner",
    )
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)


class _Clock:
    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


def _hunk(path: str) -> Hunk:
    body = "@@ -1 +1 @@\n" + "\n".join(f"+{path} line {i}" for i in range(150))
    return Hunk(path=path, body=body)


def _review(monkeypatch, *, sparks_seconds: float, lane_seconds: float, lane_up: bool = True):
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    routes: list[str] = []

    def fake_post(url, *, json: dict, headers, timeout):
        route = "sparks" if url == f"{_BASE}/v1/chat/completions" else "lane"
        routes.append(route)
        if route == "lane" and not lane_up:
            raise httpx.ConnectError("offline")
        clock.now += sparks_seconds if route == "sparks" else lane_seconds
        return httpx.Response(200, json={
            "model": "served-model",
            "choices": [{"message": {"content": globals()["_EMPTY"]}}],
        })

    monkeypatch.setattr(provider_wire, "post", fake_post)
    hunks = [_hunk(f"src/m{i}.py") for i in range(6)]
    assert lc.review_is_staged(hunks)
    evidence = assemble_evidence(hunks, pr_context={"repo": "o/r", "pr_number": 1, "repo_private": False})
    return review_diff(evidence, installation_id=2), routes


_FINDING = {
    "path": "src/m0.py", "line": 1, "rule": "unhandled-error",
    "severity": "high", "message": "Check the return value.",
}
_EMPTY = json.dumps({"findings": [_FINDING]})


def test_chunks_the_sparks_cannot_reach_go_to_the_next_tier(monkeypatch) -> None:
    """Six chunks at 150s each on the Sparks need 900s of a 700s budget. After
    the first chunk shows that pace, the rest ask the next tier and the review
    is complete."""
    out, routes = _review(monkeypatch, sparks_seconds=150.0, lane_seconds=5.0)

    assert out.coverage is not None
    assert out.coverage.unattempted_cohorts == ()
    assert out.coverage.completed_cohorts == out.coverage.total_cohorts == 6
    assert out.kind == "reviewed", out.error
    assert not out.error.startswith("partial review")
    assert routes[0] == "sparks"
    assert routes.count("lane") >= 1


def test_fast_sparks_keep_every_chunk(monkeypatch) -> None:
    out, routes = _review(monkeypatch, sparks_seconds=20.0, lane_seconds=5.0)

    assert out.coverage is not None
    assert out.coverage.completed_cohorts == 6
    assert set(routes) == {"sparks"}


def test_a_rerouted_chunk_the_next_tier_cannot_serve_asks_the_sparks_again(monkeypatch, flap_waits) -> None:
    """With the next tier down, the demotion costs nothing it did not already
    lose: the retry still reaches the Sparks, so the pass covers at least
    what it covered before."""
    out, routes = _review(monkeypatch, sparks_seconds=150.0, lane_seconds=5.0, lane_up=False)

    assert out.coverage is not None
    assert out.coverage.completed_cohorts >= 4
    assert routes.count("sparks") >= 4
    assert flap_waits
    pairs, remainder = divmod(len(flap_waits), 2)
    assert remainder == 0
    assert flap_waits == pytest.approx([5.0, 8.0] * pairs, rel=0.1)
