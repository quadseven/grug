"""grug#1575: Elder is back on OpenCode Go, and Go cannot drain the plan.

Paid Go calls run while the account's pace meter is under its line, and past
the line only for a daily floor of successful calls shared by every pod. A
spent or paced Go falls to the next tier without failing the review, a dead
backend never passes a review, and private code reaches only models with
verified data terms. The HTTP boundary, the meter and the floor's store are
faked."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx
import llm_client as lc
import model_availability as availability
import psycopg
import pytest
import review_ladder
from adapters.pg_rate_limit_store import try_reserve_day_slot
from llm_client import Backend, Hunk, review_diff
from review_evidence import assemble_evidence

_RESERVE_DAY = "adapters.pg_rate_limit_store.try_reserve_day_slot"
_RELEASE = "adapters.pg_rate_limit_store.release_day_slot"
_PAID = "deepseek-v4.1-flash"
_FREE_GO = "beam-free"
_NEXT_FREE_GO = "iceman-contributor-free"
_MANIFESTS = ("consumer-deployment.yaml", "webhook-deployment.yaml", "poller-cronjob.yaml")
# A free Go model trains or keeps data, so it serves known-public repos only
# (grug#2031): `_review` defaults to a public repo.
_PRIVATE = {"repo": "o/r", "pr_number": 1, "repo_private": True}
_PUBLIC = {"repo": "o/r", "pr_number": 1, "repo_private": False}
_GO_USAGE_LIMIT = httpx.Response(
    429,
    headers={"retry-after": "3600"},
    json={
        "error": {"type": "GoUsageLimitError", "message": "Go usage limit exceeded"},
        "metadata": {"limitName": "monthly"},
    },
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "test-pool-key")
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "test-or-key")
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "test-ocg-key")
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0, raising=False)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/test/opencode-go")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", _FREE_GO)
    monkeypatch.delenv("GRUG_CLOUD_FREE_TIER_MODEL", raising=False)
    monkeypatch.delenv("GRUG_OPENCODE_GO_SECOND_MODEL", raising=False)
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "openrouter:paid")
    monkeypatch.setenv("GRUG_OPENCODE_GO_DAILY_FLOOR", "2")
    monkeypatch.setattr(availability, "_opencode_go_pace_meter", _Meter(under=False))


class _Meter:
    """The account's pace meter, read as under or at its line."""

    def __init__(self, *, under: bool) -> None:
        self.under = under
        self.reads = 0

    def under_line(self) -> bool:
        self.reads += 1
        return self.under


def _meter(monkeypatch, *, under: bool) -> _Meter:
    meter = _Meter(under=under)
    monkeypatch.setattr(availability, "_opencode_go_pace_meter", meter)
    return meter


class _Counter:
    """The floor's shared store: today's reserved paid calls over the line."""

    def __init__(self, used: int = 0) -> None:
        self.used = used
        self.names: list[str] = []

    def try_reserve_day_slot(self, *, name, day_limit, now=None) -> bool:
        self.names.append(name)
        if self.used >= day_limit:
            return False
        self.used += 1
        return True

    def release_day_slot(self, *, name, now) -> None:
        self.names.append(name)
        self.used -= 1


class _Http:
    """Stands in for `httpx.post`: records model per call, answers per model."""

    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.models: list[str] = []

    def __call__(self, url, **kwargs):
        model = (kwargs.get("json") or json.loads(kwargs.get("content") or "{}")).get("model", "")
        self.models.append(model)
        answer = self.answers.get(model, httpx.ConnectError(f"no fake for {model}"))
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _finding(model: str = "m") -> httpx.Response:
    content = (
        '{"findings": [{"path": "src/x.py", "line": 1, "rule": "lost-error", '
        '"severity": "high", "message": "bug"}]}'
    )
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content, "role": "assistant"}}], "model": model,
    })


@pytest.fixture
def live_free_models(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_FREE_DISCOVERY", "1")
    monkeypatch.setattr(availability, "_opencode_go_free_catalog", None)
    monkeypatch.setattr(availability, "_opencode_go_free_gate", None)
    monkeypatch.setattr(availability, "_opencode_go_free_models_fetch", lambda: httpx.Response(200, json={
        "data": [
            {
                "id": model,
                "type": "chat",
                "api": {"chat-completions": {}},
                "cost": {"text": {"input": {"price": price}, "output": {"price": price}}},
            }
            for model, price in ((_FREE_GO, 0), (_NEXT_FREE_GO, 0), (_PAID, 1))
        ],
    }))


def _review(
    http: _Http, store: object, pr_context: dict | None = _PUBLIC,
    body: str = "@@ -1 +1 @@\n-foo\n+bar",
):
    """`store` is a `_Counter`, or what the floor's store raises or runs."""
    if isinstance(store, _Counter):
        reserve, release = store.try_reserve_day_slot, store.release_day_slot
    else:
        reserve = release = store
    with patch.object(httpx, "post", side_effect=http), \
         patch(_RESERVE_DAY, side_effect=reserve), patch(_RELEASE, side_effect=release):
        return review_diff(
            assemble_evidence([Hunk(path="src/x.py", body=body)], pr_context=pr_context),
            installation_id=1,
        )


def test_go_serves_the_review_while_the_floor_has_room() -> None:
    http, counter = _Http({_PAID: _finding()}), _Counter()
    out = _review(http, counter)
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENCODE_GO
    assert _FREE_GO not in http.models and http.models[0] == _PAID
    assert counter.used == 1


def test_under_the_pace_line_paid_go_runs_past_the_floor_and_counts_nothing(monkeypatch) -> None:
    """The account is behind its pace: paid allowance the floor would leave
    unspent is used, and the floor stays whole for later in the day."""
    _meter(monkeypatch, under=True)
    http, counter = _Http({_PAID: _finding(), _FREE_GO: _finding()}), _Counter(used=2)
    out = _review(http, counter)
    assert out.kind == "reviewed"
    assert http.models == [_PAID]
    assert counter.used == 2
    assert counter.names == []


@pytest.mark.parametrize(("answer", "spent"), [
    pytest.param(httpx.ConnectError("refused"), 0, id="no-connection"),
    pytest.param(httpx.Response(400, json={"error": "bad request"}), 0, id="refused-4xx"),
    pytest.param(_GO_USAGE_LIMIT, 0, id="usage-limit-429"),
    pytest.param(httpx.Response(500), 1, id="server-error-kept"),
    pytest.param(httpx.ReadTimeout("slow"), 1, id="timeout-kept"),
])
def test_only_a_call_that_cannot_have_been_billed_gives_its_floor_slot_back(answer, spent) -> None:
    """A refusal or no connection is never billed; a timeout or a 5xx after
    the request went out may have been, so its slot stays spent."""
    counter = _Counter(used=0)
    _review(_Http({_PAID: answer, _FREE_GO: _finding()}), counter)
    assert counter.used == spent


def test_a_missing_key_gives_the_floor_slot_back(monkeypatch) -> None:
    monkeypatch.setattr(lc, "_load_opencode_go_key", lambda: "")
    counter = _Counter(used=0)
    _review(_Http({_FREE_GO: _finding()}), counter)
    assert counter.used == 0


def test_concurrent_reviews_never_pass_the_floor() -> None:
    """The reservation, not a later count, decides: N racing paid calls
    against a floor of K make exactly K requests."""
    import threading

    floor, n = 2, 12
    counter, lock = _Counter(), threading.Lock()

    def reserve(**kwargs) -> bool:
        with lock:
            return counter.try_reserve_day_slot(**kwargs)

    config = lc._BACKEND_CONFIGS[Backend.OPENCODE_GO]
    admitted: list[bool] = []
    barrier = threading.Barrier(n)

    def attempt() -> None:
        barrier.wait()
        try:
            availability._reserve_opencode_go_call(config)
            admitted.append(True)
        except availability.OpencodeGoCircuitOpenError:
            admitted.append(False)

    with patch(_RESERVE_DAY, side_effect=reserve), \
         patch.object(availability, "_hold_opencode_go_until"):
        threads = [threading.Thread(target=attempt) for _ in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert admitted.count(True) == floor
    assert counter.used == floor


@pytest.mark.usefixtures("live_free_models")
def test_a_retired_free_model_is_skipped_and_a_live_free_model_serves(monkeypatch, caplog) -> None:
    retired = "longcat-2.5-preview-free"
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", retired)
    http = _Http({retired: _finding(retired), _FREE_GO: _finding(_FREE_GO)})
    with caplog.at_level("INFO"):
        out = _review(http, _Counter(), _PUBLIC)
    assert http.models == [_FREE_GO]
    assert out.model_name == _FREE_GO
    served = [r.model for r in caplog.records if r.getMessage() == "opencode_go_review_served"]
    assert served == [_FREE_GO]


@pytest.mark.usefixtures("live_free_models")
def test_paid_go_runs_only_after_all_live_free_tiers_fail() -> None:
    failure = httpx.Response(503)
    http = _Http({_FREE_GO: failure, _NEXT_FREE_GO: failure, _PAID: _finding(_PAID)})
    out = _review(http, _Counter(), _PUBLIC)
    assert http.models == [_FREE_GO, _NEXT_FREE_GO, _PAID]
    assert out.model_name == _PAID


def test_over_the_line_at_the_floor_no_paid_call_is_made_and_the_free_tier_answers(caplog) -> None:
    http, counter = _Http({_PAID: _finding(), _FREE_GO: _finding()}), _Counter(used=2)
    with caplog.at_level("WARNING"):
        out = _review(http, counter)
    assert out.kind == "reviewed"
    assert http.models == [_FREE_GO]
    assert "opencode_go_paced" in [r.getMessage() for r in caplog.records]


def test_at_the_floor_every_pod_holds_off_only_until_the_meter_is_read_again() -> None:
    with patch.object(availability.shared_benches, "publish") as publish:
        before = availability.time.time()
        _review(_Http({_FREE_GO: _finding()}), _Counter(used=2))
    (kind, backend, model, until), _ = publish.call_args
    assert (kind, backend, model) == ("go", Backend.OPENCODE_GO.value, "")
    ttl = availability.opencode_go_pace.TTL_SECONDS
    assert before + ttl <= until < before + ttl + 5
    assert not availability._opencode_go_available()
    assert availability._opencode_go_available(now=until + 1)
    assert [t.model for t in lc._cloud_chain_tiers()] == [_FREE_GO, lc._POOLSIDE_MODEL]


def test_a_free_go_model_never_touches_the_meter_or_the_floor(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_MODEL", _FREE_GO)
    monkeypatch.setattr(lc, "_spark_data_class_header", lambda: "public")
    meter = _meter(monkeypatch, under=False)
    config = lc._opencode_go_extra_model_config(_FREE_GO, 5.0)
    counter = _Counter(used=2)
    with patch.object(httpx, "post", return_value=_finding()), \
         patch(_RESERVE_DAY, side_effect=counter.try_reserve_day_slot), \
         patch(_RELEASE, side_effect=counter.release_day_slot):
        lc._call_backend(config, [{"role": "user", "content": "hi"}])
    assert counter.names == []
    assert meter.reads == 0


@pytest.mark.parametrize("store", [
    pytest.param(psycopg.OperationalError("store down"), id="connection"),
    pytest.param(try_reserve_day_slot, id="missing_url"),
])
def test_a_store_outage_refuses_a_floor_call_and_opens_no_hold(monkeypatch, store) -> None:
    """No counter means no floor, so a paid call over the line does not go
    out; the hold stays shut so a store blip does not cost Go its next read."""
    http = _Http({_PAID: _finding(), _FREE_GO: _finding()})
    monkeypatch.delenv("GRUG_DATABASE_URL", raising=False)
    out = _review(http, store)
    assert out.kind == "reviewed"
    assert http.models == [_FREE_GO]
    assert availability._opencode_go_available()


def test_go_store_programming_error_propagates_before_any_model_call() -> None:
    http = _Http({_PAID: _finding(), _FREE_GO: _finding()})
    with pytest.raises(NameError, match="reservation bug"):
        _review(http, NameError("reservation bug"))
    assert http.models == []


def test_an_unset_floor_leaves_a_self_hosted_deployment_ungated(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_OPENCODE_GO_DAILY_FLOOR")
    meter, counter = _meter(monkeypatch, under=False), _Counter()
    _review(_Http({_PAID: _finding()}), counter)
    assert counter.names == []
    assert meter.reads == 0


@pytest.mark.parametrize(("under", "served"), [(False, _FREE_GO), (True, _PAID)])
def test_a_garbled_floor_leaves_only_the_meter(monkeypatch, under, served) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_DAILY_FLOOR", "lots")
    _meter(monkeypatch, under=under)
    http = _Http({_PAID: _finding(), _FREE_GO: _finding()})
    _review(http, _Counter())
    assert http.models == [served]


def test_a_spent_allowance_falls_to_the_next_backend_with_no_failed_review() -> None:
    http = _Http({_PAID: _GO_USAGE_LIMIT, _FREE_GO: _finding()})
    out = _review(http, _Counter())
    assert out.kind == "reviewed"
    assert out.backend_used == Backend.OPENCODE_GO
    assert len(out.findings) == 1
    assert http.models == [_PAID, _FREE_GO]
    assert not availability._opencode_go_available()


def test_every_backend_dead_does_not_pass_the_review() -> None:
    out = _review(_Http({_PAID: _GO_USAGE_LIMIT}), _Counter())
    assert out.kind == "all_failed"
    assert not out.findings


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": 15_000, "completion_tokens": 7},
    {"prompt_tokens": 33_000, "completion_tokens": 1792},
    None,
], ids=["short", "all-reasoning", "no-usage"])
def test_a_free_go_empty_answer_is_never_a_clean_pass(usage) -> None:
    """Live 2026-11-01: Beam Free answered empty on a 33k-token diff that
    DeepSeek found faults in, in 1792 reasoning tokens."""
    body = {"choices": [{"message": {"content": '{"findings": []}', "role": "assistant"}}]}
    if usage is not None:
        body["usage"] = usage
    http = _Http({_FREE_GO: httpx.Response(200, json=body)})
    out = _review(http, _Counter(used=2))
    assert http.models[0] == _FREE_GO
    assert (out.error or "").startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_a_free_go_empty_answer_cannot_agree_with_the_paid_model() -> None:
    def empty() -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"findings": []}', "role": "assistant"}}],
            "usage": {"prompt_tokens": 15_000, "completion_tokens": 7},
        })
    # A diff past the small-diff bound, where an empty answer is a skim (grug#1642).
    large = "@@ -1 +1 @@\n+" + "y" * review_ladder._DEGENERATE_MIN_DIFF_CHARS
    out = _review(_Http({_PAID: empty(), _FREE_GO: empty()}), _Counter(), body=large)
    assert (out.error or "").startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_beam_free_reasons_at_low_effort_or_it_never_answers() -> None:
    """Live 2026-11-01: at the default effort it spent all 8192 tokens on
    reasoning and returned nothing; `none` and `thinking` are 400s."""
    assert lc._opencode_go_extra_model_config(_FREE_GO, 5.0).extra_body == {
        "reasoning_effort": "low", "max_tokens": lc._CLOUD_CHAIN_MAX_TOKENS,
    }


def test_each_go_answer_logs_what_it_cost_the_allowance(caplog) -> None:
    body = _finding().json()
    body["usage"] = {"opencode": {"billing_source": "go", "allowance": 0.00115}}
    http = _Http({_PAID: httpx.Response(200, json=body)})
    with caplog.at_level("INFO"):
        _review(http, _Counter())
    usage = [r for r in caplog.records if r.getMessage() == "opencode_go_usage"]
    assert [(r.model, r.allowance) for r in usage] == [(_PAID, 0.00115)]


def _shipped(name: str) -> dict[str, str]:
    root = Path(__file__).resolve().parents[3] / "k8s"
    found: dict[str, str] = {}
    for manifest in _MANIFESTS:
        values = re.findall(
            r'name: ' + name + r', value: "([^"]*)"', (root / manifest).read_text(),
        )
        assert len(values) == 1, (manifest, values)
        found[manifest] = values[0]
    return found


def test_every_workload_ships_go_on_with_paid_openrouter_and_poolside_off() -> None:
    assert set(_shipped("GRUG_DISABLED_BACKENDS").values()) == {"openrouter:paid,poolside,free-pool"}


def test_every_workload_ships_the_same_daily_floor() -> None:
    caps = set(_shipped("GRUG_OPENCODE_GO_DAILY_FLOOR").values())
    assert len(caps) == 1
    assert int(caps.pop()) > 0


def test_the_shipped_daily_floor_is_480() -> None:
    assert set(_shipped("GRUG_OPENCODE_GO_DAILY_FLOOR").values()) == {"480"}


def test_every_shipped_go_model_has_verified_data_terms() -> None:
    shipped = {
        *_shipped("GRUG_OPENCODE_GO_FALLBACK_MODEL").values(),
        lc._OPENCODE_GO_DEFAULT_MODEL,
    }
    assert shipped <= availability._OPENCODE_GO_PRIVATE_SAFE_MODELS


@pytest.mark.parametrize("off_list", ["muse-spark-1.3-contributor", "iceman-contributor-free"])
@pytest.mark.parametrize("pr_context", [_PRIVATE, {"repo": "o/r", "pr_number": 1}, None],
                         ids=["private", "visibility-unknown", "no-context"])
def test_a_model_off_the_list_never_receives_a_private_diff(
    monkeypatch, off_list, pr_context,
) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", off_list)
    http = _Http({_PAID: httpx.ConnectError("down"), _FREE_GO: _finding()})
    _review(http, _Counter(), pr_context)
    assert off_list not in http.models
    # A private diff asks the Sparks before Go, so compare the Go calls only;
    # the free Go model is not private-safe, so only the paid one is asked.
    assert [m for m in http.models if m in (_PAID, _FREE_GO)] == [_PAID]


@pytest.mark.parametrize("trains", [
    "beam-free", "beam-contributor", "muse-spark-1.3-contributor",
    "iceman-contributor-free", "subq-savant-1.4-free",
])
def test_a_training_go_model_serves_known_public_repos_only(trains) -> None:
    """grug#2031: OpenCode retired Beam Free for Beam Contributor, which
    trains on request data. No Beam, contributor or SubQ model may be
    approved for private code, and the gate refuses it before the network."""
    assert trains not in availability._OPENCODE_GO_PRIVATE_SAFE_MODELS
    tier = lc._opencode_go_extra_model_config(trains, 5.0)
    with pytest.raises(lc.BackendDisabledError):
        availability._refuse_unusable_backend(tier, public=False)
    availability._refuse_unusable_backend(tier, public=True)


def test_past_the_even_line_and_the_floor_the_review_goes_to_the_cave_not_another_cloud_tier(
    monkeypatch,
) -> None:
    """With the shipped switches, paid Go spent for the day hands the review to
    the Cave: no paid Go call, and no Poolside or OpenRouter call first."""
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "openrouter:paid,poolside,free-pool")
    monkeypatch.setenv("GRUG_OPENCODE_GO_FALLBACK_MODEL", _PAID)
    urls: list[str] = []

    class _Recording(_Http):
        def __call__(self, url, **kwargs):
            urls.append(str(url))
            return super().__call__(url, **kwargs)

    http = _Recording({_PAID: _finding(_PAID)})
    _review(http, _Counter(used=2), _PRIVATE)
    assert _PAID not in http.models
    assert urls, "the Cave was never asked"
    assert all(urlsplit(url).hostname == "cave.test" for url in urls), urls


def test_a_model_off_the_list_may_read_a_public_diff(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_OPENCODE_GO_SECOND_MODEL", "kimi-k3")
    http = _Http({_PAID: httpx.ConnectError("down"), "kimi-k3": _finding()})
    _review(http, _Counter(), _PUBLIC)
    assert http.models == [_PAID, "kimi-k3"]


def test_a_review_go_served_reports_go_not_the_free_pool(monkeypatch) -> None:
    """grug#1596: the check summary called a Go-served run `free-pool`."""
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    body = {
        "choices": [{"message": {"role": "assistant", "content": json.dumps({"findings": [{
            "path": "src/x.py", "line": 1, "rule": "r", "severity": "high", "message": "m",
        }]})}}],
        "model": "deepseek-v4.1-flash",
    }
    with patch.object(httpx, "post", return_value=httpx.Response(200, json=body)):
        out = lc.review_diff(
            assemble_evidence([lc.Hunk(path="src/x.py", body="@@ -1 +1 @@\n-a\n+b")], pr_context=_PUBLIC),
            installation_id=1,
        )

    assert out.backend_used == lc.Backend.OPENCODE_GO
    assert out.tier_served == "opencode-go"
