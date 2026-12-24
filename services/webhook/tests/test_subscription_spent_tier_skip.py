"""A spent subscription lane is a tier skip, not a failed review.

Under `GRUG_REVIEW_BACKEND_PRIORITY=subscription` the lane answers 429 (or the
local daily cap is reached) once its plan quota for the day is used. The walk
must go on to the tiers behind it, and only when every tier is spent or refused
does the review end degraded, with a reason that names each tier.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Backend, Hunk, review_diff
from review_evidence import assemble_evidence

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_CAVE = "http://cave.test/v1/chat/completions"
_LANE = "http://lane.test/v1/chat/completions"
_GO = "https://opencode.ai/"
_PUBLIC = {"repo": "o/r", "pr_number": 1, "repo_private": False}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    availability._subscription_daily_calls.clear()
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0, raising=False)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "subscription")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "50")
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/test/opencode-go")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS", "openrouter,poolside,free-pool,cave-reasoner",
    )
    yield
    availability._subscription_daily_calls.clear()


def _answer(model: str) -> httpx.Response:
    content = json.dumps({"findings": [{
        "path": "src/x.py", "line": 1, "rule": "lost-error",
        "severity": "high", "message": "bug",
    }]})
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content, "role": "assistant"}}], "model": model,
    })


def _capped() -> httpx.Response:
    return httpx.Response(429, json={"error": {"message": "subscription daily limit reached"}})


class _Http:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.urls: list[str] = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        raise httpx.ConnectError(f"unrouted {url}")


def _review(http: _Http, context: dict) -> lc.LlmReviewResponse:
    evidence = assemble_evidence(
        [Hunk(path="src/x.py", body="@@ -1 +1 @@\n-old\n+new")], pr_context=context,
    )
    with patch.object(httpx, "post", side_effect=http):
        return review_diff(evidence, installation_id=1)


@pytest.mark.parametrize("priority", ["cave", "subscription"])
def test_a_lane_429_goes_on_to_the_cave(monkeypatch, priority) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    http = _Http({_LANE: _capped(), _CAVE: _answer("cave-model")})

    resp = _review(http, _PUBLIC)

    assert resp.kind == "reviewed", resp
    assert resp.backend_used == Backend.CAVE


@pytest.mark.parametrize("priority", ["cave", "subscription"])
def test_the_local_daily_cap_goes_on_to_the_cave(monkeypatch, priority) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "0")
    http = _Http({_LANE: _answer("lane-model"), _CAVE: _answer("cave-model")})

    resp = _review(http, _PUBLIC)

    assert resp.kind == "reviewed", resp
    assert resp.backend_used == Backend.CAVE
    assert _LANE not in http.urls


def test_every_tier_spent_names_each_tier(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "0")
    http = _Http({_CAVE: httpx.ConnectError("sparks away")})

    resp = _review(http, _PUBLIC)

    assert resp.kind == "subscription_limit_reached", resp
    assert "subscription" in resp.error
    assert "cave" in resp.error


def _under_line(monkeypatch) -> None:
    class _Meter:
        def under_line(self) -> bool:
            return True

    monkeypatch.setattr(availability, "_opencode_go_pace_meter", _Meter())


@pytest.mark.parametrize("cap", ["0", "50"], ids=["local-cap", "lane-429"])
def test_a_spent_lane_goes_on_to_go_when_the_cave_cannot_answer(monkeypatch, cap) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", cap)
    _under_line(monkeypatch)
    http = _Http({
        _CAVE: httpx.ConnectError("sparks away"),
        _LANE: _capped(),
        _GO: _answer("deepseek-v4.1-flash"),
    })

    resp = _review(http, _PUBLIC)

    assert resp.kind == "reviewed", resp
    assert resp.backend_used == Backend.OPENCODE_GO


def test_the_public_walk_names_the_spent_lane_when_no_other_tier_answers(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "0")
    http = _Http({_CAVE: httpx.ConnectError("sparks away")})

    resp = _review(http, _PUBLIC)

    assert resp.kind in ("all_failed", "subscription_limit_reached"), resp
    assert "subscription limit reached" in resp.error
