"""A reviewer missing from the cloud walk is named in the log (grug#1985)."""

from __future__ import annotations

import logging
import time

import pytest

import llm_client as lc
import model_availability as availability
from llm_backend import Backend

_PAID = "deepseek-v4.1-flash"
_GONE = "beam-free"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(availability, "_bench_state", {})
    monkeypatch.setattr(availability, "_slow_bench_state", {})
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0)
    monkeypatch.setattr(availability, "_left_out_logged", {}, raising=False)


def _tier(model: str):
    return lc._opencode_go_extra_model_config(model, 25.0)


def _left_out(caplog: pytest.LogCaptureFixture, event: str) -> list[tuple[str, str]]:
    return [(r.model, r.reason) for r in caplog.records if r.getMessage() == event]


def _bench(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    entry = availability._BenchEntry(benched_until=time.time() + 600)
    monkeypatch.setattr(availability, state, {(Backend.OPENCODE_GO.value, _PAID): entry})


@pytest.mark.parametrize("reason", ["provider_breaker", "model_bench", "slow_bench", "go_usage_limit"])
def test_a_tier_left_out_of_the_walk_names_its_reason_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reason: str,
) -> None:
    other = lc._poolside_chain_config()
    if reason == "provider_breaker":
        monkeypatch.setattr(
            availability, "_provider_blocked_until",
            {(Backend.OPENCODE_GO.value, "paid"): time.time() + 600},
        )
    elif reason == "model_bench":
        _bench(monkeypatch, "_bench_state")
    elif reason == "slow_bench":
        _bench(monkeypatch, "_slow_bench_state")
    else:
        monkeypatch.setattr(availability, "_opencode_go_blocked_until", time.time() + 600)

    with caplog.at_level(logging.WARNING):
        first = availability.cloud_tiers([_tier(_PAID), other])
        availability.cloud_tiers([_tier(_PAID), other])

    assert [t.model for t in first] == [other.model]
    assert _left_out(caplog, "llm_cloud_tier_left_out") == [(_PAID, reason)]


def test_a_backend_switched_off_by_configuration_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "opencode-go")
    with caplog.at_level(logging.WARNING):
        assert availability.cloud_tiers([_tier(_PAID)]) == []
    assert _left_out(caplog, "llm_cloud_tier_left_out") == []


def test_the_only_slow_tier_still_runs_and_is_not_reported_left_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _bench(monkeypatch, "_slow_bench_state")
    with caplog.at_level(logging.WARNING):
        assert [t.model for t in availability.cloud_tiers([_tier(_PAID)])] == [_PAID]
    assert _left_out(caplog, "llm_cloud_tier_left_out") == []


def test_a_configured_model_the_price_list_dropped_is_warned_once_an_hour(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    class _Catalog:
        def model_prices(self):
            return [], frozenset({_PAID})

        def verdict(self, model: str):
            return False if model == _PAID else None

    monkeypatch.setenv("GRUG_OPENCODE_GO_FREE_DISCOVERY", "true")
    monkeypatch.setattr(availability, "_opencode_go_free_catalog", _Catalog())
    now = [1_000_000.0]
    monkeypatch.setattr(availability.time, "time", lambda: now[0])
    configured = [_tier(_PAID), None, _tier(_GONE)]

    with caplog.at_level(logging.WARNING):
        chain = availability.go_chain_tiers(configured, _tier)
        availability.go_chain_tiers(configured, _tier)
        within_the_hour = _left_out(caplog, "opencode_go_configured_model_unlisted")
        now[0] += availability._LEFT_OUT_LOG_SECONDS
        availability.go_chain_tiers(configured, _tier)

    assert [t.model for t in chain] == [_PAID]
    assert within_the_hour == [(_GONE, "unlisted")]
    assert _left_out(caplog, "opencode_go_configured_model_unlisted") == [(_GONE, "unlisted")] * 2
