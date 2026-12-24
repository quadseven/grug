"""A re-run after a degraded pass must not start on the tier that just failed.

Live 2026-12-10: one private-repo head (+526/-5) took ten degraded Elder passes
in three hours. Each pass ended in a read timeout on the self-hosted tier about
six minutes in, ended `low_confidence_review`, and the queue re-ran it, which
asked the same self-hosted tier first and timed out the same way. The ladder
only moves on after a failure inside one walk, and nothing carried the failed
pass into the next delivery.

The queue's delivery count says how many earlier passes did not settle. One
earlier pass: the re-run's first attempt leaves the self-hosted arms out.
`GRUG_ELDER_RERUN_STRONGEST_AFTER` earlier passes (default 2): it also asks the
subscription lane before the free pool.
"""
from __future__ import annotations

import json

import httpx
import llm_client as lc
import model_availability as availability
import provider_wire
import pytest
from llm_client import Hunk, review_diff
from review_evidence import assemble_evidence

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_BASE = "https://cave.test"
_SELF_HOSTED = f"{_BASE}/v1/chat/completions"
_LANE = f"{_BASE}/subscription/v1/chat/completions"
_FREE_POOL = f"{_BASE}/free-public/v1/chat/completions"
_FINDING = {
    "path": "src/m0.py", "line": 1, "rule": "unhandled-error",
    "severity": "high", "message": "Check the return value.",
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _BASE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "100")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "opencode-go,poolside,openrouter,cave-reasoner")
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    monkeypatch.delenv("GRUG_ELDER_RERUN_STRONGEST_AFTER", raising=False)


def _route(url: str) -> str:
    if url == _SELF_HOSTED:
        return "self-hosted"
    if url == _LANE:
        return "lane"
    if url == _FREE_POOL:
        return "free-pool"
    return "other"


def _pass(monkeypatch, *, prior: int, lane_up: bool = True, self_hosted_up: bool = False):
    """One Elder pass over a small public-repo diff. The self-hosted tier
    times out unless `self_hosted_up`."""
    routes: list[str] = []

    def fake_post(url, *, json: dict, headers, timeout):
        route = _route(url)
        routes.append(route)
        if route == "self-hosted" and not self_hosted_up:
            raise httpx.ReadTimeout("read timed out")
        if route == "free-pool":
            raise httpx.ConnectError("free pool offline")
        if route == "lane" and not lane_up:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={
            "model": "served-model",
            "choices": [{"message": {"content": _answer()}}],
        })

    monkeypatch.setattr(provider_wire, "post", fake_post)
    hunks = [Hunk(path="src/m0.py", body="@@ -1 +1 @@\n" + "\n".join(f"+line {i}" for i in range(40)))]
    pr_context = {"repo": "o/r", "pr_number": 1, "repo_private": False}
    if prior:
        pr_context["prior_degraded_passes"] = prior
    out = review_diff(assemble_evidence(hunks, pr_context=pr_context), installation_id=2)
    return out, routes


def _answer() -> str:
    return json.dumps({"findings": [_FINDING]})


def test_rerun_after_a_self_hosted_read_timeout_does_not_start_on_it(monkeypatch, flap_waits) -> None:
    """Pass one: the self-hosted tier times out and the lane is down, so the
    pass degrades and starts on the self-hosted tier. The re-run (one earlier
    pass) starts on the lane."""
    first, first_routes = _pass(monkeypatch, prior=0, lane_up=False)
    assert first.kind != "reviewed"
    assert first_routes[0] == "self-hosted"
    assert "lane" in first_routes
    assert flap_waits == pytest.approx([5.0, 8.0], rel=0.1)

    rerun, routes = _pass(monkeypatch, prior=1)
    assert routes[0] != "self-hosted"
    assert routes[0] == "lane"
    assert rerun.kind == "reviewed", rerun.error
    assert "self-hosted" not in routes


def test_a_first_pass_still_starts_on_the_self_hosted_tier(monkeypatch) -> None:
    _, routes = _pass(monkeypatch, prior=0, self_hosted_up=True)
    assert routes == ["self-hosted"]


def test_a_rerun_with_every_later_tier_down_still_asks_the_self_hosted_tier(monkeypatch, flap_waits) -> None:
    """The skip is for the first attempt only: with the lane down the retry
    reaches the self-hosted tier, as before the change."""
    out, routes = _pass(monkeypatch, prior=1, lane_up=False, self_hosted_up=True)
    assert out.kind == "reviewed", out.error
    assert routes[0] == "lane"
    assert "self-hosted" in routes
    assert flap_waits == pytest.approx([5.0, 8.0], rel=0.1)


def test_repeated_degraded_passes_ask_the_lane_before_the_free_pool(monkeypatch) -> None:
    """With two earlier passes the lane goes ahead of the free pool; with one
    the free pool keeps its place."""
    monkeypatch.setenv("GRUG_CLOUD_FREE_POOL", "true")
    _, one = _pass(monkeypatch, prior=1)
    _, two = _pass(monkeypatch, prior=2)
    assert one[:2] == ["free-pool", "lane"]
    assert two == ["lane"]


def test_the_strongest_threshold_is_configurable(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_RERUN_STRONGEST_AFTER", "3")
    assert lc._rerun_strongest_after() == 3
    assert lc._RerunStart.of({"prior_degraded_passes": 2, "repo_private": False}).strongest_first is False
    assert lc._RerunStart.of({"prior_degraded_passes": 3, "repo_private": False}).strongest_first is True
    monkeypatch.setenv("GRUG_ELDER_RERUN_STRONGEST_AFTER", "junk")
    assert lc._rerun_strongest_after() == 2
    assert lc._RerunStart.of({}) == lc._RerunStart()


def test_a_disabled_lane_is_passed_over_not_used(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "opencode-go,poolside,openrouter,cave-reasoner,subscription")
    out, routes = _pass(monkeypatch, prior=2, self_hosted_up=True)
    assert "lane" not in routes
    assert out.kind == "reviewed", out.error
