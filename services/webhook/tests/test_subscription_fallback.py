"""Tests for Elder's last resort subscription fallback (grug#1276, part of #1411).

Acceptance criteria verified:
1. Routing logic attempts self-hosted -> free provider pool -> subscription
   in that fixed order, with no reordering by load or latency.
2. Subscription fallback uses operator's own headless subscription lanes
   (Claude Code / Codex) and never pay-per-token API keys.
3. Daily call cap stops processing when reached and review ends degraded
   with reason subscription_limit_reached (never paid).
4. Attribution in review body and metrics indicates which tier served.
5. Subscription is never called while self-hosted or free provider tiers
   can still serve.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import observability
import llm_client as lc
from llm_client import (
    Backend,
    BackendConfig,
    Hunk,
    review_diff,
)
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import persona as cr_persona
from review_evidence import assemble_evidence
import model_availability as availability
import provider_wire
import review_ladder

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_CAVE_URL = "http://cave.test/v1/chat/completions"
_FREE_GATEWAY_URL = "http://cave.test/free-public/v1/chat/completions"
_POOLSIDE_URL = "https://inference.poolside.ai/v1/chat/completions"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_SUBSCRIPTION_URL = "http://cave.test/subscription/v1/chat/completions"


@pytest.fixture(autouse=True)
def _setup_env(monkeypatch):
    """Set up clean fallback environment."""
    availability._subscription_daily_calls.clear()
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0, raising=False)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(
        availability, "acquire_free_tier_slot",
        lambda *a, **k: type("Admit", (), {"admitted": True})(),
    )
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "50")
    monkeypatch.setenv("GRUG_CLOUD_FREE_POOL", "true")
    yield
    availability._subscription_daily_calls.clear()


def _finding_body(file_path: str = "src/x.py", line: int = 1) -> str:
    return json.dumps({
        "choices": [{
            "message": {
                "content": json.dumps({
                    "findings": [{
                        "path": file_path,
                        "line": line,
                        "rule": "unhandled-error",
                        "severity": "high",
                        "message": "check error return",
                    }],
                }),
                "role": "assistant",
            },
        }],
        "model": "test-model",
    })


def _hunk(path: str = "src/x.py") -> Hunk:
    return Hunk(path=path, body="@@ -1 +1 @@\n-old\n+new")


class _Recorder:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.called_urls: list[str] = []
        self.call_headers: list[dict[str, str]] = []

    def __call__(self, url: str, **kwargs):
        self.called_urls.append(url)
        self.call_headers.append(kwargs.get("headers") or {})
        for pattern, resp in self.responses.items():
            if pattern in url:
                if isinstance(resp, BaseException):
                    raise resp
                if isinstance(resp, str):
                    return httpx.Response(200, text=resp)
                if isinstance(resp, httpx.Response):
                    return resp
                if callable(resp):
                    return resp(url, **kwargs)
        raise httpx.ConnectError(f"no recorded response for {url}")


def test_subscription_fallback_opt_in_behavior(monkeypatch) -> None:
    """Subscription fallback is enabled when GRUG_SUBSCRIPTION_FALLBACK is true or URL set."""
    monkeypatch.delenv("GRUG_SUBSCRIPTION_FALLBACK", raising=False)
    monkeypatch.delenv("GRUG_SUBSCRIPTION_URL", raising=False)
    assert not lc._subscription_fallback_enabled()
    assert lc._subscription_fallback_config() is None

    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    assert lc._subscription_fallback_enabled()
    cfg = lc._subscription_fallback_config()
    assert cfg is not None
    assert cfg.backend == Backend.SUBSCRIPTION
    assert cfg.url == "http://cave.test/subscription/v1/chat/completions"
    assert cfg.model == "claude-code"


def test_subscription_never_called_while_self_hosted_can_serve() -> None:
    """AC: prove subscription is never called while self-hosted tier can serve."""
    recorder = _Recorder({
        _CAVE_URL: _finding_body(),
        "free": httpx.ConnectError("free pool should not be called"),
        "subscription": httpx.ConnectError("subscription should not be called"),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.CAVE
    assert resp.tier_served == "self-hosted"
    assert len(resp.findings) == 1
    assert _CAVE_URL in recorder.called_urls
    assert not any("subscription" in u for u in recorder.called_urls)
    assert not any("/free" in u for u in recorder.called_urls)


def test_subscription_never_called_while_free_provider_pool_can_serve() -> None:
    """AC: prove subscription is never called while free provider pool can serve."""
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: _finding_body(),
        "subscription": httpx.ConnectError("subscription should not be called"),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.FREE_POOL
    assert resp.tier_served == "free-pool"
    assert len(resp.findings) == 1
    assert any("free" in u for u in recorder.called_urls)
    assert not any("subscription" in u for u in recorder.called_urls)


def test_subscription_never_called_while_free_saas_can_serve(monkeypatch) -> None:
    """AC: prove subscription is never called while free SaaS fallback can serve."""
    # Free pool behind gateway fails; Poolside succeeds.
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: _finding_body(),
        "subscription": httpx.ConnectError("subscription should not be called"),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.POOLSIDE
    assert resp.tier_served == "free-pool"
    assert len(resp.findings) == 1
    assert not any("subscription" in u for u in recorder.called_urls)


def test_subscription_called_only_after_self_hosted_and_free_tiers_fail() -> None:
    """AC: Subscription is used as last resort when self-hosted and free tiers all fail."""
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("gateway free down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: _finding_body(),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.SUBSCRIPTION
    assert resp.tier_served == "subscription"
    assert len(resp.findings) == 1

    # Verify attempt order in called URLs
    cave_idx = next(i for i, u in enumerate(recorder.called_urls) if "cave.test/v1" in u)
    free_idx = next(i for i, u in enumerate(recorder.called_urls) if "/free" in u)
    sub_idx = next(i for i, u in enumerate(recorder.called_urls) if "subscription" in u)
    assert cave_idx < free_idx < sub_idx


def test_order_is_fixed_never_reordered_by_load_or_latency() -> None:
    """AC: routing logic attempts self-hosted -> free provider pool -> subscription
    in that fixed order, with no reordering by load or latency."""
    call_sequence: list[str] = []

    def mock_post(url, **kwargs):
        if "subscription" in url:
            call_sequence.append("subscription")
            return httpx.Response(200, text=_finding_body())
        if "/free" in url or "poolside" in url or "openrouter" in url:
            call_sequence.append("free-pool")
            raise httpx.ReadTimeout("free provider slow/down")
        if "cave.test/v1" in url:
            call_sequence.append("self-hosted")
            raise httpx.ConnectTimeout("cave overloaded")
        raise httpx.ConnectError("unexpected url")

    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=mock_post):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.tier_served == "subscription"
    # Order must strictly start with self-hosted, then free-pool attempts, then subscription
    assert call_sequence[0] == "self-hosted"
    assert "free-pool" in call_sequence
    assert call_sequence[-1] == "subscription"


def test_subscription_lane_headers_and_no_pay_per_token_keys(monkeypatch) -> None:
    """AC: Subscription fallback uses operator's headless lanes and never pay-per-token API keys."""
    # Ensure even if ANTHROPIC_API_KEY is in env, it is not used
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-dummy-secret-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-openai-key")

    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: _finding_body(),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.SUBSCRIPTION
    sub_headers = next(
        h for u, h in zip(recorder.called_urls, recorder.call_headers, strict=True)
        if "subscription" in u
    )
    assert sub_headers.get("X-Loom-Lane-Type") == "subscription-headless"
    assert sub_headers.get("X-Spark-Priority") == "interactive"
    assert sub_headers.get("X-Spark-Caller") == "grug-elder-subscription"
    # Key loader gave "in-cluster", not the pay-per-token API keys
    assert sub_headers.get("Authorization") == "Bearer in-cluster"


def test_subscription_refuses_pay_per_token_api_key(monkeypatch) -> None:
    """AC: If a pay-per-token key is configured on subscription, it is rejected."""
    bad_config = BackendConfig(
        backend=Backend.SUBSCRIPTION,
        url="http://cave.test/subscription/v1/chat/completions",
        model="claude-code",
        key_loader=lambda: "sk-ant-api03-prohibited-pay-per-token-key",
        timeout_seconds=10.0,
        retry_attempts=1,
        transport_retry_attempts=1,
    )
    with pytest.raises(Exception) as exc_info:
        lc._call_backend(bad_config, [{"role": "user", "content": "hi"}])
    assert "pay-per-token" in str(exc_info.value).lower()


def test_subscription_daily_call_cap_stops_processing(monkeypatch) -> None:
    """AC: configured daily call cap stops processing and review ends degraded with that reason."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "2")
    availability._subscription_daily_calls.clear()

    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: _finding_body(),
    })
    evidence = assemble_evidence([_hunk()])

    # First call succeeds and increments count to 1
    with patch.object(httpx, "post", side_effect=recorder):
        resp1 = review_diff(evidence, installation_id=1)
    assert resp1.kind == "reviewed"
    assert availability._subscription_calls_today() == 1

    # Second call succeeds and increments count to 2 (cap reached)
    with patch.object(httpx, "post", side_effect=recorder):
        resp2 = review_diff(evidence, installation_id=1)
    assert resp2.kind == "reviewed"
    assert availability._subscription_calls_today() == 2

    # Third call hits daily cap: stops processing, ends degraded
    with patch.object(httpx, "post", side_effect=recorder):
        resp3 = review_diff(evidence, installation_id=1)

    assert resp3.kind == "subscription_limit_reached"
    assert resp3.error.startswith("subscription limit reached")
    assert resp3.tier_served == "subscription"

    # Evaluates to degraded reason subscription_limit_reached with neutral conclusion (never paid)
    eval_result = cr_persona.evaluate_diff(tuple(), resp3)
    assert eval_result.conclusion == "neutral"
    assert eval_result.degraded_reason == "subscription_limit_reached"
    assert eval_result.tier_served == "subscription"


def test_subscription_counter_retains_only_the_current_utc_day(monkeypatch) -> None:
    monkeypatch.setattr(availability, "_subscription_today_key", lambda: "2026-01-01")
    availability._record_subscription_call()
    availability._record_subscription_call()
    assert availability._subscription_calls_today() == 2

    monkeypatch.setattr(availability, "_subscription_today_key", lambda: "2026-01-02")
    assert availability._subscription_calls_today() == 0
    availability._record_subscription_call()
    assert availability._subscription_daily_calls == {"2026-01-02": 1}


def test_subscription_quota_429_ends_degraded() -> None:
    """When subscription returns 429 quota exhaustion, review ends degraded with subscription_limit_reached."""
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: httpx.Response(429, json={"error": {"message": "daily quota exceeded"}}),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "subscription_limit_reached"
    assert resp.tier_served == "subscription"
    eval_result = cr_persona.evaluate_diff(tuple(), resp)
    assert eval_result.degraded_reason == "subscription_limit_reached"


def test_attribution_in_review_body() -> None:
    """AC: Log each last-resort call in review body (summary and timeline stack)."""
    # 1. Clean evaluation with tier_served = "subscription"
    clean_eval = cr_persona.CodeReviewEvaluation(
        findings=(),
        conclusion="success",
        tier_served="subscription",
    )
    title, summary = cr_dispatch._summary_markdown(clean_eval)
    assert "Tier served: `subscription`." in summary

    detail = cr_dispatch._stack_detail_lines(
        review_phase="tier1", living_range="", suppressed_count=0,
        tier_served="subscription",
    )
    assert "- Tier served: `subscription`" in detail

    # 2. Free-pool tier evaluation
    free_eval = cr_persona.CodeReviewEvaluation(
        findings=(),
        conclusion="success",
        tier_served="free-pool",
    )
    _, free_summary = cr_dispatch._summary_markdown(free_eval)
    assert "Tier served: `free-pool`." in free_summary

    free_detail = cr_dispatch._stack_detail_lines(
        review_phase="tier1", living_range="", suppressed_count=0,
        tier_served="free-pool",
    )
    assert "- Tier served: `free-pool`" in free_detail

    # 3. Degraded evaluation when subscription cap reached
    degraded_eval = cr_persona.CodeReviewEvaluation(
        findings=(),
        conclusion="neutral",
        degraded_reason="subscription_limit_reached",
        tier_served="subscription",
    )
    deg_title, deg_summary = cr_dispatch._summary_markdown(degraded_eval)
    # The author is not told about the spent plan (#818).
    assert deg_title == "Grug could not review this pass (model_unavailable) - operator alerted"
    assert "subscription_limit_reached" not in deg_summary
    assert "Tier served: `subscription`." in deg_summary


def test_attribution_in_metrics(monkeypatch) -> None:
    """AC: Metrics emitted indicating which tier served and last resort calls."""
    emitted_counts: list[tuple[str, float, dict]] = []
    monkeypatch.setattr(
        observability, "emit_count",
        lambda metric, value=1, tags=None: emitted_counts.append((metric, value, tags or {})),
    )

    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: _finding_body(),
    })
    evidence = assemble_evidence([_hunk()])
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(evidence, installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.tier_served == "subscription"

    # Check metrics
    tier_metrics = [c for c in emitted_counts if c[0] == "grug.elder.tier_served"]
    assert any(tags.get("tier") == "subscription" for _, _, tags in tier_metrics)

    last_resort_metrics = [c for c in emitted_counts if c[0] == "grug.elder.last_resort_call"]
    assert any(tags.get("tier") == "subscription" for _, _, tags in last_resort_metrics)


def test_the_subscription_timeout_leaves_room_for_a_queued_call(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _SUBSCRIPTION_URL)
    monkeypatch.delenv("GRUG_SUBSCRIPTION_TIMEOUT_S", raising=False)
    assert lc._subscription_fallback_config().timeout_seconds == 120.0


@pytest.mark.parametrize(("raw", "expected"), [
    ("90", 90.0), ("", 120.0), ("soon", 120.0), ("0", 120.0), ("-5", 120.0), ("nan", 120.0), ("inf", 120.0),
])
def test_the_subscription_timeout_env_is_read_and_a_bad_value_is_ignored(
    monkeypatch, raw: str, expected: float,
) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _SUBSCRIPTION_URL)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_TIMEOUT_S", raw)
    assert lc._subscription_fallback_config().timeout_seconds == expected


def test_the_lane_bearer_comes_from_ssm_when_a_path_is_set(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _SUBSCRIPTION_URL)
    monkeypatch.setattr(lc, "get_subscription_lane_token", lambda: "lane-token")
    cfg = lc._subscription_fallback_config()
    assert provider_wire._merged_headers(cfg, cfg.key_loader())["Authorization"] == "Bearer lane-token"


def test_the_author_family_header_is_sent_only_when_a_family_is_given(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _SUBSCRIPTION_URL)
    cfg = lc._subscription_fallback_config()
    assert "X-Review-Author-Family" not in provider_wire._merged_headers(cfg, "k")
    cfg = lc._subscription_fallback_config(author_family="gpt")
    assert provider_wire._merged_headers(cfg, "k")["X-Review-Author-Family"] == "gpt"


def test_a_lane_named_for_no_family_is_not_gated_off_a_reviewed_family() -> None:
    assert not review_ladder.ReviewWalk(author_family="gpt").family_gated("subscription-lane")


def test_the_egress_policy_opens_the_lane_the_manifests_name() -> None:
    """A manifest URL means nothing if the namespace's egress fence drops it:
    the first rollout timed out on every call this way (#1546)."""
    from pathlib import Path
    from urllib.parse import urlsplit

    k8s = Path(__file__).resolve().parents[3] / "k8s"
    policy = (k8s / "networkpolicy.yaml").read_text()
    consumer = (k8s / "consumer-deployment.yaml").read_text()
    url_line = next(line for line in consumer.splitlines() if "GRUG_SUBSCRIPTION_URL" in line)
    url = url_line.split("value:")[1].strip(" }")
    assert urlsplit(url).hostname == "forward.subscription-lane.svc"
    assert "kubernetes.io/metadata.name: subscription-lane" in policy
    assert "matchLabels: {app: forward}" in policy


def _subscription_reply(served_model: str | None) -> str:
    body = json.loads(_finding_body())
    if served_model is None:
        del body["model"]
    else:
        body["model"] = served_model
    return json.dumps(body)


def _review_through_subscription(reply: str) -> lc.LlmReviewResponse:
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("free gateway down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: reply,
    })
    with patch.object(httpx, "post", side_effect=recorder):
        return review_diff(assemble_evidence([_hunk()]), installation_id=1)


@pytest.mark.parametrize("served", ["gpt-6-luna", "claude-haiku-5-5"])
def test_models_used_is_the_model_the_lane_replied_with(monkeypatch, served) -> None:
    """The lane picks its model per call, so the request names neither."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_MODEL", "subscription-lane")
    resp = _review_through_subscription(_subscription_reply(served))

    assert resp.models_used == (served,)
    evaluation = cr_persona.evaluate_diff((), resp)
    assert evaluation.models_used == (served,)
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert f"Tier served: `subscription` (`{served}`)." in summary


def test_a_reply_naming_no_model_never_reports_the_requested_one(monkeypatch) -> None:
    """A wrong name is worse than none: the configured name is a request."""
    monkeypatch.setenv("GRUG_SUBSCRIPTION_MODEL", "subscription-lane")
    resp = _review_through_subscription(_subscription_reply(None))

    assert resp.kind == "reviewed"
    assert resp.model_name == "subscription-lane"
    assert resp.models_used == ()
    _, summary = cr_dispatch._summary_markdown(
        cr_persona.evaluate_diff((), resp),
    )
    assert "Tier served: `subscription`." in summary
    assert "subscription-lane" not in summary


def test_a_cloud_arm_reply_naming_no_model_reports_none(monkeypatch) -> None:
    """The same rule on the free tier, which reaches models_used through an arm."""
    recorder = _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: _subscription_reply(None),
    })
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.tier_served == "free-pool"
    assert resp.model_name
    assert resp.models_used == ()


def test_summary_and_detail_name_the_served_models() -> None:
    clean = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="success", tier_served="subscription",
        models_used=("gpt-6-luna", "claude-haiku-5-5"),
    )
    _, summary = cr_dispatch._summary_markdown(clean)
    assert "Tier served: `subscription` (`gpt-6-luna`, `claude-haiku-5-5`)." in summary

    detail = cr_dispatch._stack_detail_lines(
        review_phase="tier1", living_range="", suppressed_count=0,
        tier_served="subscription", models_used=("gpt-6-luna",),
    )
    assert "- Tier served: `subscription` (`gpt-6-luna`)" in detail


def test_a_backend_supplied_model_name_cannot_break_the_code_span() -> None:
    clean = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="success", tier_served="free-pool",
        models_used=("bad`name",),
    )
    _, summary = cr_dispatch._summary_markdown(clean)
    assert "`bad`name`" not in summary


def test_every_rebuild_keeps_the_models_with_their_tier() -> None:
    finding = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="success",
        tier_served="subscription", models_used=("gpt-6-luna",),
    )
    assert cr_persona.with_extra_findings(
        finding, (lc.Finding(path="a.py", line=1, severity="low", rule="r", message="m"),),
    ).models_used == ("gpt-6-luna",)
    assert cr_persona.with_findings(finding, ()).models_used == ("gpt-6-luna",)

    other = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="partial_review",
        tier_served="free-pool", models_used=("other-model",),
    )
    assert cr_persona.with_degradation(finding, other).models_used == ("gpt-6-luna",)


def test_a_degradation_takes_the_models_only_with_their_tier() -> None:
    """The name must never sit beside another pass's tier."""
    other = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="partial_review",
        tier_served="free-pool", models_used=("other-model",),
    )
    untiered = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="success", models_used=("cave-model",),
    )
    merged = cr_persona.with_degradation(untiered, other)
    assert merged.tier_served == "free-pool"
    assert merged.models_used == ("other-model",)


_GARBLED = json.dumps({
    "choices": [{"message": {"content": "no json here, only prose", "role": "assistant"}}],
    "model": "free-model",
})


def test_a_garbled_cave_answer_still_reaches_the_subscription_lane() -> None:
    """A Cave parse failure is a miss, not the review's end. It kept every
    public cohort off the lane while the Cave spilled to a free model that
    spent its output on reasoning (2026-11-01)."""
    recorder = _Recorder({
        _CAVE_URL: _GARBLED,
        _FREE_GATEWAY_URL: _GARBLED,
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: _finding_body(),
    })
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.SUBSCRIPTION
    assert resp.tier_served == "subscription"
    assert len(resp.findings) == 1


def test_every_tier_garbled_or_down_stays_a_parse_failure() -> None:
    """Fail-safe: with the lane down too, no tier reviewed, so the result
    stays the specific parse failure and can never pass the check."""
    recorder = _Recorder({
        _CAVE_URL: _GARBLED,
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("gateway free down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: httpx.ConnectTimeout("lane down"),
    })
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.kind == "parse_failed"
    assert resp.backend_used == Backend.CAVE


def test_a_cancelled_review_after_a_garbled_cave_answer_asks_no_one_else() -> None:
    """A superseded review spends nothing on a snapshot about to be dropped."""
    cancel = threading.Event()

    def garble_and_cancel(url: str, **kwargs):
        cancel.set()
        return httpx.Response(200, text=_GARBLED)

    recorder = _Recorder({_CAVE_URL: garble_and_cancel})
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(
            assemble_evidence([_hunk()]), installation_id=1, cancel_event=cancel,
        )

    assert recorder.called_urls == [_CAVE_URL]
    assert resp.kind == "all_failed"
    assert resp.error.startswith("cancelled:")


_EMPTY_SHORT = json.dumps({
    "choices": [{"message": {"content": '{"findings": []}', "role": "assistant"}}],
    "model": "free-model",
    "usage": {"prompt_tokens": 30_000, "completion_tokens": 6},
})
_EMPTY_LONG = json.dumps({
    "choices": [{"message": {"content": '{"findings": []}', "role": "assistant"}}],
    "model": "free-model",
    "usage": {"prompt_tokens": 30_000, "completion_tokens": 900},
})


def _walk_to_free_pool(free_answer: str, cave: object = _GARBLED, lane: object = None):
    recorder = _Recorder({
        _CAVE_URL: cave,
        _FREE_GATEWAY_URL: free_answer,
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: lane or httpx.ConnectTimeout("lane down"),
    })
    with patch.object(httpx, "post", side_effect=recorder):
        return lc._review_cave_primary(
            assemble_evidence([_hunk()]), 1, "caveman", None, "", review_ladder.ReviewWalk(),
        )


@pytest.mark.parametrize("empty", [_EMPTY_SHORT, _EMPTY_LONG])
def test_a_free_pool_empty_after_a_garbled_cave_is_not_a_clean_pass(empty) -> None:
    """The free pool's empty answer proves nothing, whatever its length, so
    it cannot pass a review the Cave garbled."""
    resp = _walk_to_free_pool(empty)

    assert resp.kind == "parse_failed"
    assert cr_persona.evaluate_diff((), resp).degraded_reason is not None


def test_a_free_pool_empty_with_the_cave_down_is_low_confidence() -> None:
    resp = _walk_to_free_pool(_EMPTY_LONG, cave=httpx.ConnectTimeout("cave down"))

    assert resp.kind == "reviewed"
    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert cr_persona.evaluate_diff((), resp).degraded_reason == "low_confidence_review"


def test_a_free_pool_empty_walks_on_to_the_lane() -> None:
    resp = _walk_to_free_pool(_EMPTY_SHORT, lane=_finding_body())

    assert resp.backend_used == Backend.SUBSCRIPTION
    assert len(resp.findings) == 1


def test_a_free_pool_finding_is_still_a_review() -> None:
    resp = _walk_to_free_pool(_finding_body())

    assert resp.backend_used == Backend.FREE_POOL
    assert len(resp.findings) == 1
    assert resp.error == ""


def _cave_answer(model: str, completion_tokens: int) -> str:
    return json.dumps({
        "choices": [{"message": {"content": '{"findings": []}', "role": "assistant"}}],
        "model": model,
        "usage": {"prompt_tokens": 30_000, "completion_tokens": completion_tokens},
    })


@pytest.mark.parametrize(
    ("model", "tokens"),
    [
        ("nvidia/spilled-model:free", 900),
        ("spilled-model-free", 900),
        ("free-pool", 900),
        ("an-unlisted-model", 900),
        ("", 900),
        (review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL, 6),
    ],
)
def test_an_untrusted_cave_empty_walks_on_to_the_lane(model, tokens) -> None:
    """With the Sparks away the Cave route spills to free models, and a free
    model's empty answer proves nothing, whatever its length."""
    resp = _walk_to_free_pool(
        _EMPTY_LONG, cave=_cave_answer(model, tokens), lane=_finding_body(),
    )

    assert resp.backend_used == Backend.SUBSCRIPTION
    assert len(resp.findings) == 1


def test_an_untrusted_cave_empty_with_nothing_after_it_is_low_confidence() -> None:
    resp = _walk_to_free_pool(_EMPTY_LONG, cave=_cave_answer("nvidia/spilled-model:free", 900))

    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert cr_persona.evaluate_diff((), resp).degraded_reason == "low_confidence_review"


def test_the_cave_trusts_an_empty_only_from_its_own_models() -> None:
    assert {review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL, review_ladder._CAVE_REVIEW_REASONER_DEFAULT_MODEL} <= (
        review_ladder._TRUSTED_EMPTY_CAVE_MODELS
    )
    assert not review_ladder._cave_empty_is_trusted(
        lc._ArmOutcome(backend=Backend.CAVE, kind="success", model="gemma4:31b"),
    )


@pytest.mark.parametrize(("model", "tokens", "reason"), [
    ("nvidia/spilled-model:free", 900, "model_not_listed"),
    (review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL, 7, "short_answer"),
    ("", 900, "model_unnamed"),
])
def test_an_untrusted_cave_empty_logs_which_rule_refused_it(caplog, model, tokens, reason) -> None:
    with caplog.at_level("INFO"):
        _walk_to_free_pool(_EMPTY_LONG, cave=_cave_answer(model, tokens))

    row = next(r for r in caplog.records if r.getMessage() == "llm_cave_empty_untrusted")
    assert row.reason == reason
    assert not model or row.model == model


@pytest.mark.parametrize("empty", [True, False])
def test_a_swapped_cave_model_raises_the_alert_on_any_answer(monkeypatch, empty) -> None:
    """A finding from a model off the list raises too: the swap shows before
    a clean pull request waits on it."""
    raised, answered = [], []
    monkeypatch.setattr(lc, "alert_backend_unusable", lambda name, status: raised.append(name))
    monkeypatch.setattr(lc, "note_backend_answered", answered.append)
    cave = _cave_answer("swapped-model", 900)
    if not empty:
        body = json.loads(_finding_body())
        body["model"] = "swapped-model"
        cave = json.dumps(body)
    _walk_to_free_pool(_EMPTY_LONG, cave=cave)
    assert raised == [lc.UNLISTED_MODEL]
    assert lc.UNLISTED_MODEL not in answered


@pytest.mark.parametrize("model", [review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL, "asked-twice"])
def test_a_listed_cave_model_ends_the_alert(monkeypatch, model) -> None:
    monkeypatch.setenv("GRUG_CAVE_SECOND_LOOK_MODELS", "asked-twice")
    raised, answered = [], []
    monkeypatch.setattr(lc, "alert_backend_unusable", lambda name, status: raised.append(name))
    monkeypatch.setattr(lc, "note_backend_answered", answered.append)
    _walk_to_free_pool(_EMPTY_LONG, cave=_cave_answer(model, 900))
    assert raised == []
    assert lc.UNLISTED_MODEL in answered


def test_a_reply_naming_no_model_says_nothing_about_the_list(monkeypatch) -> None:
    raised = []
    monkeypatch.setattr(lc, "alert_backend_unusable", lambda name, status: raised.append(name))
    _walk_to_free_pool(_EMPTY_LONG, cave=_cave_answer("", 900))
    assert raised == []


def test_a_cave_low_confidence_answer_names_its_own_tier() -> None:
    resp = _walk_to_free_pool(_EMPTY_LONG, cave=_cave_answer("nvidia/spilled-model:free", 900))

    assert resp.tier_served == "self-hosted"


def test_a_long_free_pool_empty_in_the_cloud_chain_is_not_a_clean_pass(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    recorder = _Recorder({
        _FREE_GATEWAY_URL: _EMPTY_LONG,
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        "subscription": httpx.ConnectTimeout("lane down"),
    })
    with patch.object(httpx, "post", side_effect=recorder):
        resp = lc._review_diff_dispatch(assemble_evidence([_hunk()]), 1, "caveman", None)

    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert cr_persona.evaluate_diff((), resp).degraded_reason == "low_confidence_review"


def test_a_listed_resident_empty_of_real_length_stays_a_clean_review() -> None:
    resp = _walk_to_free_pool(
        _EMPTY_SHORT, cave=_cave_answer(review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL, 900),
    )

    assert resp.backend_used == Backend.CAVE
    assert not resp.error


def test_a_token_capped_cave_empty_keeps_its_truncation_error() -> None:
    capped = json.dumps({
        "choices": [{
            "message": {"content": '{"findings": []}', "role": "assistant"},
            "finish_reason": "length",
        }],
        "model": "nvidia/spilled-model:free",
    })
    resp = _walk_to_free_pool(_EMPTY_LONG, cave=capped)

    assert resp.error.startswith("partial review:")
    assert resp.tier_served == "self-hosted"


def test_the_trusted_empty_list_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", " resident-a , resident-b ")
    outcome = lc._ArmOutcome(backend=Backend.CAVE, kind="success", model="resident-b")
    assert review_ladder._cave_empty_is_trusted(outcome)
    assert not review_ladder._cave_empty_is_trusted(
        lc._ArmOutcome(backend=Backend.CAVE, kind="success", model=review_ladder._CAVE_REVIEW_CODER_DEFAULT_MODEL),
    )


def test_the_workloads_ship_the_model_the_sparks_serve() -> None:
    """`spark:warm-any` hides the served name, so the code defaults never match
    a reply; an empty list would mark every honest Cave empty untrusted. The
    name the gateway's alias answers with is on the second-look list alone
    (#2350); only a live reply shows a later swap, so the `UNLISTED_MODEL`
    alert watches that."""
    root = Path(__file__).resolve().parents[3] / "k8s"
    for manifest in ("consumer-deployment.yaml", "webhook-deployment.yaml"):
        text = (root / manifest).read_text()
        assert 'name: GRUG_CAVE_TRUSTED_EMPTY_MODELS, value: "nemotron-3.5-super-vl"' in text
        assert 'name: GRUG_CAVE_SECOND_LOOK_MODELS, value: "nvidia/GLM-5.3-Flash-FP4-Local"' in text


_PUBLIC_PR = {"repo": "quadseven/grug", "pr_number": 7, "repo_private": False}


_LANE_DIFF = _hunk().body + "\n+" + "x" * 9_000


def _lane_first(monkeypatch, responses: dict[str, object], *, pr=_PUBLIC_PR, author_family=None):
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "subscription")
    recorder = _Recorder(responses)
    evidence = assemble_evidence(
        [Hunk(path=_hunk().path, body=_LANE_DIFF)], pr_context=dict(pr, author_family=author_family),
    )
    with patch.object(httpx, "post", side_effect=recorder), lc._spark_job_scope(pr):
        resp = lc._review_diff_dispatch(evidence, 1, "caveman", None)
    return resp, recorder


def _lane_answer(content: str, model: str = "gpt-6-luna", completion_tokens: int = 500) -> str:
    return json.dumps({
        "choices": [{"message": {"content": content, "role": "assistant"}}],
        "model": model,
        "usage": {"prompt_tokens": 30_000, "completion_tokens": completion_tokens},
    })


_NO_FINDINGS = '{"findings": []}'


def test_a_short_lane_empty_is_not_a_clean_review_on_its_own(monkeypatch) -> None:
    resp, _ = _lane_first(monkeypatch, {"subscription": _lane_answer(_NO_FINDINGS, completion_tokens=9)})

    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert resp.backend_used == Backend.SUBSCRIPTION


def test_a_second_model_confirms_a_short_lane_empty(monkeypatch) -> None:
    resp, _ = _lane_first(monkeypatch, {
        "subscription": _lane_answer(_NO_FINDINGS, completion_tokens=9),
        "opencode": _lane_answer(_NO_FINDINGS, "deepseek-v4.1-flash", 7),
    })

    assert resp.kind == "reviewed"
    assert not resp.error


def test_a_lane_empty_of_real_length_is_a_clean_review(monkeypatch) -> None:
    resp, recorder = _lane_first(monkeypatch, {"subscription": _lane_answer(_NO_FINDINGS)})

    assert resp.backend_used == Backend.SUBSCRIPTION
    assert not resp.error
    assert len(recorder.called_urls) == 1


def test_a_short_lane_empty_logs_low_confidence(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _lane_first(monkeypatch, {"subscription": _lane_answer(_NO_FINDINGS, completion_tokens=9)})

    [event] = [r for r in caplog.records if r.message == "elder_subscription_lane_empty"]
    assert event.levelno == logging.INFO
    assert (event.model, event.input_tokens, event.output_tokens) == ("gpt-6-luna", 30_000, 9)
    assert event.diff_chars == len(_LANE_DIFF)
    assert event.trusted is False
    [warning] = [r for r in caplog.records if r.message == "llm_review_degenerate_empty"]
    assert warning.backend == Backend.SUBSCRIPTION.value


def test_a_lane_empty_of_real_length_logs_trust(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _lane_first(monkeypatch, {"subscription": _lane_answer(_NO_FINDINGS)})

    [event] = [r for r in caplog.records if r.message == "elder_subscription_lane_empty"]
    assert event.trusted is True
    assert "llm_review_degenerate_empty" not in caplog.messages


def test_a_lane_answer_with_findings_does_not_log_an_empty(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    content = json.loads(_finding_body())["choices"][0]["message"]["content"]
    resp, _ = _lane_first(monkeypatch, {"subscription": _lane_answer(content, completion_tokens=9)})

    assert resp.backend_used == Backend.SUBSCRIPTION
    assert resp.findings
    assert "elder_subscription_lane_empty" not in caplog.messages


def test_a_private_repo_asks_neither_the_lane_nor_go(monkeypatch) -> None:
    """Private code is reviewed on self-hosted models only."""
    private = dict(_PUBLIC_PR, repo_private=True)
    resp, recorder = _lane_first(
        monkeypatch,
        {"subscription": _finding_body(), "opencode": _finding_body()},
        pr=private,
    )

    assert resp.kind != "reviewed"
    assert recorder.called_urls
    assert all("/private/v1/" in url for url in recorder.called_urls)


def test_the_lane_hears_the_data_class(monkeypatch) -> None:
    _, recorder = _lane_first(monkeypatch, {"subscription": _finding_body()})

    assert recorder.call_headers[0]["X-Spark-Data-Class"] == "public"


def test_a_lane_answer_from_the_authors_family_is_a_miss(monkeypatch) -> None:
    monkeypatch.setattr(review_ladder, "model_family", lambda model: "openai" if "gpt" in model else "other")
    resp, _ = _lane_first(
        monkeypatch,
        {"subscription": _lane_answer(json.loads(_finding_body())["choices"][0]["message"]["content"]),
         "opencode": _finding_body()},
        author_family="openai",
    )

    assert resp.backend_used == Backend.OPENCODE_GO


@pytest.mark.parametrize("priority", ["cloud", "subscription"])
def test_the_cloud_chain_is_on_for_both_priorities(monkeypatch, priority) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    assert lc._cloud_chain_enabled()


def test_the_cloud_chain_is_off_for_the_cave_priority(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    assert not lc._cloud_chain_enabled()


def test_the_lane_reviews_first_when_it_is_the_priority(monkeypatch) -> None:
    resp, recorder = _lane_first(monkeypatch, {"subscription": _finding_body()})

    assert resp.backend_used == Backend.SUBSCRIPTION
    assert len(recorder.called_urls) == 1


def test_a_refusing_lane_hands_on_to_go_and_is_not_asked_twice(monkeypatch) -> None:
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.Response(429, json={"error": {"message": "limit"}}),
        "opencode": _finding_body(),
    })

    assert resp.backend_used == Backend.OPENCODE_GO
    assert sum("subscription" in url for url in recorder.called_urls) == 1


def test_a_lane_failure_with_every_rung_down_passes_nothing(monkeypatch) -> None:
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.ConnectTimeout("lane down"),
    })

    assert resp.kind != "reviewed"
    assert sum("subscription" in url for url in recorder.called_urls) == 1


def test_the_workloads_ship_the_lane_first_within_its_cap() -> None:
    root = Path(__file__).resolve().parents[3] / "k8s"
    for manifest in ("consumer-deployment.yaml", "webhook-deployment.yaml"):
        text = (root / manifest).read_text()
        assert "name: GRUG_REVIEW_BACKEND_PRIORITY, value: subscription" in text
        assert 'name: GRUG_SUBSCRIPTION_DAILY_CAP, value: "3000"' in text


# Elder last-resort tier: a paid OpenCode Go tier called from the cluster, behind a flag
# that is off by default, so Elder keeps a non-free verdict with no operator
# machine and no Sparks.
_GO_URL = "https://opencode.ai/zen/go/v1/chat/completions"


def _all_down_but_go(go_response) -> _Recorder:
    return _Recorder({
        _CAVE_URL: httpx.ConnectTimeout("cave down"),
        _FREE_GATEWAY_URL: httpx.ConnectTimeout("gateway free down"),
        _POOLSIDE_URL: httpx.ConnectTimeout("poolside down"),
        _OPENROUTER_URL: httpx.ConnectTimeout("openrouter down"),
        _SUBSCRIPTION_URL: httpx.ConnectTimeout("lane relay down"),
        _GO_URL: go_response,
    })


def test_go_last_resort_serves_when_the_lane_and_sparks_are_away(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    recorder = _all_down_but_go(_finding_body())
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.kind == "reviewed"
    assert resp.tier_served == "go-last-resort"
    assert resp.backend_used == Backend.OPENCODE_GO
    assert len(resp.findings) == 1
    sub_idx = next(i for i, u in enumerate(recorder.called_urls) if "subscription" in u)
    go_idx = next(i for i, u in enumerate(recorder.called_urls) if u == _GO_URL)
    assert sub_idx < go_idx


def test_go_last_resort_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_ELDER_GO_LAST_RESORT", raising=False)
    recorder = _all_down_but_go(_finding_body())
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.tier_served != "go-last-resort"
    assert resp.kind != "reviewed"
    assert _GO_URL not in recorder.called_urls


def test_go_last_resort_never_runs_while_the_lane_can_serve(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    recorder = _all_down_but_go(_finding_body())
    recorder.responses[_SUBSCRIPTION_URL] = _finding_body()
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.tier_served == "subscription"
    assert _GO_URL not in recorder.called_urls


def test_go_last_resort_refuses_a_free_model(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT_MODEL", "some-model-free")
    assert lc._go_last_resort_config() is None


def test_go_last_resort_refuses_a_model_off_the_approved_list(monkeypatch) -> None:
    # A typo or an unvetted name never reaches the paid key: the tier is off.
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    for name in ("deepseek-v4.1-flsh", "some-paid-model", "deepseek-v4.1-flash; DROP"):
        monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT_MODEL", name)
        assert lc._go_last_resort_config() is None, name
    recorder = _all_down_but_go(_finding_body())
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)
    assert resp.tier_served != "go-last-resort"
    assert _GO_URL not in recorder.called_urls


def test_go_last_resort_takes_an_approved_paid_model(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT_MODEL", "deepseek-v4.1-flash")
    config = lc._go_last_resort_config()
    assert config is not None and config.model == "deepseek-v4.1-flash"


def test_go_last_resort_stops_at_the_daily_cap(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")

    def refuse(config):
        raise availability.OpencodeGoCircuitOpenError("opencode Go daily cap reached")

    monkeypatch.setattr(availability, "_reserve_opencode_go_call", refuse)
    recorder = _all_down_but_go(_finding_body())
    with patch.object(httpx, "post", side_effect=recorder):
        resp = review_diff(assemble_evidence([_hunk()]), installation_id=1)

    assert resp.tier_served != "go-last-resort"
    assert _GO_URL not in recorder.called_urls


# grug#1811: Elder can name more than one lane, in order. A lane that is asleep
# or failing hands the same call to the next one, so one machine, one relay or
# one forwarder is no longer the only way to the subscription tier, and the
# log names the lane that answered.
_STANDBY_URL = "http://standby.test/v1/chat/completions"


def _with_standby(monkeypatch, raw: str = f"standby={_STANDBY_URL}") -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_STANDBY_URLS", raw)
    monkeypatch.setattr(lc, "_FLAP_SLEEP", lambda s: None)


def _served_lane(caplog) -> str:
    [served] = [r for r in caplog.records if r.message == "elder_last_resort_tier_served"]
    return served.lane


def test_a_sleeping_first_lane_hands_the_review_to_the_standby(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _with_standby(monkeypatch)
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.ConnectTimeout("lid closed"),
        "standby": _finding_body(),
    })

    assert resp.kind == "reviewed"
    assert resp.backend_used == Backend.SUBSCRIPTION
    assert resp.tier_served == "subscription"
    lane_calls = [u for u in recorder.called_urls if "subscription" in u or "standby" in u]
    assert lane_calls == [_SUBSCRIPTION_URL, _STANDBY_URL]
    assert _served_lane(caplog) == "standby"
    [failover] = [r for r in caplog.records if r.message == "elder_subscription_lane_failover"]
    assert (failover.lane, failover.next_lane, failover.reason) == ("primary", "standby", "transport")


def test_a_gateway_error_on_the_first_lane_fails_over(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _with_standby(monkeypatch)
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.Response(502, text="bad gateway"),
        "standby": _finding_body(),
    })

    assert resp.kind == "reviewed"
    assert recorder.called_urls.count(_STANDBY_URL) == 1
    assert _served_lane(caplog) == "standby"


def test_the_first_lane_answers_and_names_itself(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _with_standby(monkeypatch)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_LANE_NAME", "station")
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": _finding_body(),
        "standby": _finding_body(),
    })

    assert resp.kind == "reviewed"
    assert _STANDBY_URL not in recorder.called_urls
    assert _served_lane(caplog) == "station"


def test_a_spent_lane_does_not_fail_over(monkeypatch) -> None:
    # A quota refusal opens the shared subscription breaker, so the next lane
    # would be refused anyway; the walk moves on as it always has.
    _with_standby(monkeypatch)
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.Response(429, json={"error": {"message": "limit"}}),
        "opencode": _finding_body(),
    })

    assert resp.backend_used == Backend.OPENCODE_GO
    assert _STANDBY_URL not in recorder.called_urls


def test_every_lane_down_is_one_exhausted_line(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _with_standby(monkeypatch)
    resp, recorder = _lane_first(monkeypatch, {
        "subscription": httpx.ConnectTimeout("lid closed"),
        "standby": httpx.ConnectTimeout("standby down"),
    })

    assert resp.kind != "reviewed"
    assert recorder.called_urls.count(_STANDBY_URL) == 1
    [exhausted] = [r for r in caplog.records if r.message == "elder_subscription_lanes_exhausted"]
    assert exhausted.lanes == "primary,standby"
    assert exhausted.levelno == logging.ERROR


def test_one_lane_down_is_not_an_error(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    _with_standby(monkeypatch)
    _lane_first(monkeypatch, {
        "subscription": httpx.ConnectTimeout("lid closed"),
        "standby": _finding_body(),
    })

    assert not [r for r in caplog.records if r.message == "elder_subscription_lanes_exhausted"]
    [failover] = [r for r in caplog.records if r.message == "elder_subscription_lane_failover"]
    assert failover.levelno == logging.INFO


def test_without_a_standby_the_lane_is_asked_once(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=lc.log.name)
    monkeypatch.delenv("GRUG_SUBSCRIPTION_STANDBY_URLS", raising=False)
    resp, recorder = _lane_first(monkeypatch, {"subscription": httpx.ConnectTimeout("lid closed")})

    assert resp.kind != "reviewed"
    assert sum("subscription" in u for u in recorder.called_urls) == 1
    assert not [r for r in caplog.records if r.message.startswith("elder_subscription_lane")]


def test_a_bad_standby_entry_is_skipped_and_never_logged_whole(monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING, logger=lc.log.name)
    secretish = "http://user:fake-token@bad.test/v1/chat/completions"
    monkeypatch.setenv(
        "GRUG_SUBSCRIPTION_STANDBY_URLS",
        f"Bad Name={secretish}, noscheme=bad.test/v1, ={_STANDBY_URL}, "
        f"standby={_STANDBY_URL}, again={_STANDBY_URL}, primary=http://other.test/v1",
    )

    lanes = lc._subscription_lanes()

    assert lanes == (("primary", _SUBSCRIPTION_URL), ("standby", _STANDBY_URL))
    assert caplog.records
    assert all("fake-token" not in r.getMessage() and "fake-token" not in str(r.__dict__)
               for r in caplog.records)


def test_a_lane_refusal_holds_the_lane_and_frees_the_cohort_reserve(monkeypatch) -> None:
    """Every model behind the lane refused (paced out): the lane is held for
    its Retry-After, capped, is not asked again, and no cohort keeps time back
    for it, so the Sparks get the whole share."""
    refusal = httpx.Response(429, headers={"Retry-After": "40000"}, text="limit")
    resp, _ = _lane_first(monkeypatch, {"subscription": refusal, "opencode": _finding_body()})

    assert resp.backend_used == Backend.OPENCODE_GO
    assert availability.subscription_status(lc._subscription_fallback_config()) == "unavailable"
    assert not lc._subscription_lane_can_answer()
    left = availability._provider_blocked_until[("subscription", "subscription")] - availability.time.time()
    assert availability._SUBSCRIPTION_HOLD_MAX_SECONDS - 5 < left <= availability._SUBSCRIPTION_HOLD_MAX_SECONDS

    _, again = _lane_first(monkeypatch, {"opencode": _finding_body()})
    assert not any("subscription" in url for url in again.called_urls)


def test_a_lane_refusal_without_retry_after_holds_for_the_default(monkeypatch) -> None:
    _lane_first(monkeypatch, {"subscription": httpx.Response(429, text="limit"), "opencode": _finding_body()})
    left = availability._provider_blocked_until[("subscription", "subscription")] - availability.time.time()
    assert availability._SUBSCRIPTION_HOLD_DEFAULT_SECONDS - 5 < left <= availability._SUBSCRIPTION_HOLD_DEFAULT_SECONDS


@pytest.mark.parametrize("backend,pool", [
    (Backend.FREE_POOL, "free"),
    (Backend.SUBSCRIPTION, "subscription"),
])
def test_a_call_while_its_pause_is_on_is_refused(monkeypatch, backend, pool) -> None:
    """grug#2375: the free pool and the subscription are not asked while
    their provider pause (breaker) is on."""
    cfg = BackendConfig(
        backend=backend, url="http://paused.test/v1/chat/completions",
        model="m", key_loader=lambda: "k",
    )
    monkeypatch.setattr(
        availability, "_provider_blocked_until",
        {(backend.value, pool): availability.time.time() + 3600},
    )
    with patch.object(httpx, "post", side_effect=AssertionError("paused backend was called")):
        with pytest.raises(lc.BackendDisabledError):
            lc._call_backend(cfg, [{"role": "user", "content": "hi"}])


def test_a_deepseek_seven_token_empty_is_no_pass(monkeypatch) -> None:
    """The Go model's 7-token empty falls through: alone it is low confidence,
    never a clean review."""
    resp, _ = _lane_first(monkeypatch, {
        "subscription": httpx.Response(429, text="limit"),
        "opencode": _lane_answer(_NO_FINDINGS, "deepseek-v4.1-flash", 7),
    })
    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
