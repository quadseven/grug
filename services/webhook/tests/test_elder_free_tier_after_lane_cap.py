"""A capped subscription lane must not end a cohort while a free tier is left.

Production switches off OpenRouter's paid pool and names a `:free` model as
`GRUG_OPENROUTER_REVIEW_MODEL`. The free tier still built its OpenRouter call
from the paid default model, so the switch-off emptied the tier: a cohort the
Sparks could not serve went straight to the lane, and the lane's daily-limit
429 became `subscription_limit_reached` and a partial review.

A second path ends the same way. The lane keeps its reserve at the end of each
cohort's share, and every other rung must finish before it. When the Sparks
spend the rungs' share, the free tier is refused on the deadline before it is
asked; once the lane refuses too, its unused reserve belongs to the free tier.
"""
from __future__ import annotations

import json
import time
from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Backend, Hunk, review_diff
from review_evidence import assemble_evidence

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_CAVE_URL = "http://cave.test/v1/chat/completions"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_LANE_URL = "http://lane.test/v1/chat/completions"
_FREE_MODEL = "vendor/review-model:free"


@pytest.fixture(autouse=True)
def _production_shape(monkeypatch):
    availability._subscription_daily_calls.clear()
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(
        availability, "acquire_free_tier_slot",
        lambda *a, **k: type("Admit", (), {"admitted": True})(),
    )
    monkeypatch.setattr(lc, "_OPENROUTER_REVIEW_MODEL", _FREE_MODEL)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE_URL)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "50")
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "openrouter:paid,poolside,free-pool")
    yield
    availability._subscription_daily_calls.clear()


def _findings() -> str:
    return json.dumps({
        "choices": [{
            "message": {"content": json.dumps({"findings": [{
                "path": "src/x.py", "line": 1, "rule": "unhandled-error",
                "severity": "high", "message": "error swallowed",
                "confidence": "high",
            }]})},
            "finish_reason": "stop",
        }],
        "model": _FREE_MODEL,
    })


def _lane_capped() -> httpx.Response:
    return httpx.Response(429, json={"error": {"message": "subscription daily limit reached"}})


class _Calls:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.urls: list[str] = []
        self.models: list[str] = []

    def __call__(self, url: str, **kwargs):
        self.urls.append(url)
        self.models.append((kwargs.get("json") or {}).get("model", ""))
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                if isinstance(answer, httpx.Response):
                    return answer
                return httpx.Response(200, text=answer)
        raise httpx.ConnectError(f"unrouted {url}")


def _review(calls: _Calls) -> lc.LlmReviewResponse:
    evidence = assemble_evidence([Hunk(path="src/x.py", body="@@ -1 +1 @@\n-old\n+new")])
    with patch.object(httpx, "post", side_effect=calls):
        return review_diff(evidence, installation_id=1)


def test_the_free_tier_asks_the_configured_free_openrouter_model() -> None:
    calls = _Calls({
        _CAVE_URL: httpx.ConnectTimeout("sparks away"),
        _OPENROUTER_URL: _findings(),
        _LANE_URL: _lane_capped(),
    })

    resp = _review(calls)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.OPENROUTER
    assert len(resp.findings) == 1
    assert calls.models[calls.urls.index(_OPENROUTER_URL)] == _FREE_MODEL
    assert _LANE_URL not in calls.urls


def test_a_paid_openrouter_model_is_never_the_free_tier(monkeypatch) -> None:
    monkeypatch.setattr(lc, "_OPENROUTER_REVIEW_MODEL", "vendor/paid-model")
    calls = _Calls({
        _CAVE_URL: httpx.ConnectTimeout("sparks away"),
        _OPENROUTER_URL: _findings(),
        _LANE_URL: _lane_capped(),
    })

    resp = _review(calls)

    assert resp.kind == "subscription_limit_reached"
    assert _OPENROUTER_URL not in calls.urls


def test_a_capped_lane_hands_its_reserve_to_the_free_tier() -> None:
    """The Sparks spent the rungs' share; the lane refuses at its daily limit."""
    calls = _Calls({
        _CAVE_URL: httpx.ConnectTimeout("sparks away"),
        _OPENROUTER_URL: _findings(),
        _LANE_URL: _lane_capped(),
    })
    now = time.monotonic()
    with lc._review_deadline(now + 300.0):
        rung = lc._RUNG_DEADLINE.set(now + 1.0)
        try:
            resp = _review(calls)
        finally:
            lc._RUNG_DEADLINE.reset(rung)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.OPENROUTER
    assert calls.urls.index(_LANE_URL) < calls.urls.index(_OPENROUTER_URL)


def test_a_lane_that_answers_keeps_its_reserve() -> None:
    lane_answer = json.loads(_findings())
    lane_answer["model"] = "lane-model"
    calls = _Calls({
        _CAVE_URL: httpx.ConnectTimeout("sparks away"),
        _OPENROUTER_URL: _findings(),
        _LANE_URL: json.dumps(lane_answer),
    })
    now = time.monotonic()
    with lc._review_deadline(now + 300.0):
        rung = lc._RUNG_DEADLINE.set(now + 1.0)
        try:
            resp = _review(calls)
        finally:
            lc._RUNG_DEADLINE.reset(rung)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.SUBSCRIPTION
    assert _OPENROUTER_URL not in calls.urls
