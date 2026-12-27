"""Regression tests: wrong-shape model answers must never pass as clean reviews."""
from __future__ import annotations

import json

import httpx
import llm_client as lc
import model_availability as availability
import pytest
from llm_client import Backend, BackendConfig, Hunk
from review_evidence import ElderEvidence
from review_ladder import ReviewWalk

pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_DIFF = "@@ -1,2 +1,4 @@\n+def check(user_input):\n+    return eval(user_input)\n"
_HUNKS = [Hunk(path="src/auth.py", body=_DIFF)]
_MESSAGES = [{"role": "user", "content": _DIFF}]

_WRONG_SHAPES = [
    pytest.param(
        json.dumps({"issues": [{"path": "src/auth.py", "line": 2, "severity": "critical", "message": "eval"}]}),
        id="wrong-top-level-key",
    ),
    pytest.param(
        json.dumps({"findings": [{"file": "src/auth.py", "line": 2, "severity": "critical", "message": "eval"}]}),
        id="malformed-finding-dropped",
    ),
    pytest.param("[]", id="bare-empty-array"),
]


def _chat_resp(content: str, model: str = "test-model", completion_tokens: int = 120) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": model,
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": completion_tokens},
        },
        request=httpx.Request("POST", "http://test.local/v1/chat/completions"),
    )


@pytest.fixture(autouse=True)
def _clean_availability(monkeypatch):
    availability._subscription_daily_calls.clear()
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(
        availability, "acquire_free_tier_slot",
        lambda *a, **k: type("Admit", (), {"admitted": True})(),
    )
    yield
    availability._subscription_daily_calls.clear()


@pytest.mark.parametrize("content", _WRONG_SHAPES)
def test_cloud_primary_does_not_approve_wrong_shape_output(monkeypatch, content: str) -> None:
    cfg = BackendConfig(
        backend=Backend.OPENCODE_GO,
        url="http://go.test/v1/chat/completions",
        model="kimi-k2.5",
        key_loader=lambda: "k",
        timeout_seconds=10.0,
        retry_attempts=1,
    )
    monkeypatch.setattr(lc, "_cloud_chain_tiers", lambda: (cfg,))
    monkeypatch.setattr(lc, "_call_backend", lambda *a, **k: _chat_resp(content, model="kimi-k2.5"))

    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False)
    res = lc._try_cloud_primary(
        _HUNKS, _MESSAGES, "v2", {}, installation_id=1, pr_context=None,
        cancel_event=None, walk=walk,
    )

    assert res.answer is None
    assert res.low_confidence is not None
    assert res.low_confidence.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert lc._UNREAD_ANSWER in res.low_confidence.error


def test_cloud_primary_unread_output_does_not_confirm_held_empty(monkeypatch) -> None:
    cfg = BackendConfig(
        backend=Backend.OPENCODE_GO,
        url="http://go.test/v1/chat/completions",
        model="kimi-k2.5",
        key_loader=lambda: "k",
        timeout_seconds=10.0,
        retry_attempts=1,
    )
    monkeypatch.setattr(lc, "_cloud_chain_tiers", lambda: (cfg,))
    monkeypatch.setattr(
        lc, "_call_backend",
        lambda *a, **k: _chat_resp('{"issues": [{"path": "src/auth.py", "line": 2}]}', model="kimi-k2.5"),
    )

    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False)
    res = lc._try_cloud_primary(
        _HUNKS, _MESSAGES, "v2", {}, installation_id=1, pr_context=None,
        cancel_event=None, held_empty=(Backend.SUBSCRIPTION, "gpt-6-luna"), walk=walk,
    )

    assert res.answer is None


@pytest.mark.parametrize("content", _WRONG_SHAPES)
def test_free_provider_fallback_does_not_approve_wrong_shape_output(monkeypatch, content: str) -> None:
    cfg = BackendConfig(
        backend=Backend.OPENROUTER,
        url="http://or.test/v1/chat/completions",
        model="trusted/free-model",
        key_loader=lambda: "k",
        timeout_seconds=10.0,
        retry_attempts=1,
    )
    monkeypatch.setattr(lc, "_free_provider_fallback_configs", lambda: [cfg])
    monkeypatch.setattr(lc, "_empty_confirms_nothing", lambda _key: False)
    monkeypatch.setattr(lc, "_call_backend", lambda *a, **k: _chat_resp(content, model="trusted/free-model"))

    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False)
    resp, _pf, _err, low_conf = lc._run_free_provider_fallback(
        _MESSAGES, "v2", {}, _HUNKS, None, installation_id=1, walk=walk,
    )

    assert resp is None
    assert low_conf is not None
    assert low_conf.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert lc._UNREAD_ANSWER in low_conf.error


@pytest.mark.parametrize("content", _WRONG_SHAPES)
def test_subscription_fallback_does_not_approve_wrong_shape_output(monkeypatch, content: str) -> None:
    monkeypatch.setenv("GRUG_SUBSCRIPTION_FALLBACK", "true")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", "http://lane.test/v1/chat/completions")
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "50")
    monkeypatch.setattr(lc, "_call_backend", lambda *a, **k: _chat_resp(content, model="gpt-6-luna"))

    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False)
    resp = lc._run_subscription_fallback(
        _MESSAGES, "v2", {}, _HUNKS, None, installation_id=1, walk=walk,
    )

    assert resp is not None
    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert lc._UNREAD_ANSWER in resp.error


@pytest.mark.parametrize("content", _WRONG_SHAPES)
def test_go_last_resort_does_not_approve_wrong_shape_output(monkeypatch, content: str) -> None:
    cfg = BackendConfig(
        backend=Backend.OPENCODE_GO,
        url="http://go.test/v1/chat/completions",
        model="kimi-k2.5",
        key_loader=lambda: "k",
        timeout_seconds=10.0,
        retry_attempts=1,
    )
    monkeypatch.setattr(lc, "_go_last_resort_config", lambda: cfg)
    monkeypatch.setattr(lc, "_empty_confirms_nothing", lambda _key: False)
    monkeypatch.setattr(lc, "_call_backend", lambda *a, **k: _chat_resp(content, model="kimi-k2.5"))

    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False)
    resp = lc._run_go_last_resort(
        _MESSAGES, "v2", {}, _HUNKS, None, installation_id=1, walk=walk,
    )

    assert resp is not None
    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert lc._UNREAD_ANSWER in resp.error


def test_an_unread_answer_of_the_subscription_lane_waits_for_no_second_empty(monkeypatch) -> None:
    """Two empty answers may clear a small change. One that could not be read is none."""
    asked = []
    unread = lc._untrusted_empty_review(
        Backend.SUBSCRIPTION, "gpt-6-luna", ("gpt-6-luna",), None, "subscription", unread=True,
    )
    monkeypatch.setattr(lc, "_run_subscription_fallback", lambda *a, **k: unread)

    def cloud(*args, **kwargs):
        asked.append(args[7])
        return lc._CloudPrimaryResult(answer=None)

    monkeypatch.setattr(lc, "_try_cloud_primary", cloud)
    walk = ReviewWalk(diff_chars=len(_DIFF), mechanical_diff=False, lane_first=True)
    lc._review_cloud_primary(ElderEvidence(hunks=tuple(_HUNKS)), 1, "caveman", None, "", walk)
    assert asked == [None]


def test_recover_fenced_json_prefers_findings_envelope_over_earlier_json_block() -> None:
    content = (
        "Here is the snippet from the PR:\n"
        "```json\n"
        '{"timeout": 30}\n'
        "```\n"
        "And here are my review findings:\n"
        "```json\n"
        '{"findings": [{"path": "src/auth.py", "line": 2, "rule": "eval-injection", "severity": "critical", "message": "eval injection"}]}\n'
        "```\n"
    )
    parsed = lc._parse_findings_content(content, "test-model")
    assert parsed.error == ""
    assert not parsed.unread_findings
    assert len(parsed.findings) == 1
    assert parsed.findings[0].path == "src/auth.py"
