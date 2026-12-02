"""Operator alert for an unusable LLM backend (grug#818).

A billing or key failure (402, 401) must reach an operator as one issue per
backend per day, and must never copy the provider's error text. A rate limit
(429) opens nothing.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest

import llm_client as lc
import operator_alert as oa

DAY = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)


class FakeGitHub:
    """Records issue writes; one open issue list shared across calls."""

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.posts: list[dict] = []
        self.patches: list[dict] = []
        self.post_status = 201

    def get(self, url, **kw):
        if url.endswith("/installation"):
            return httpx.Response(200, json={"id": 7}, request=httpx.Request("GET", url))
        assert kw["params"]["labels"] == oa.ALERT_LABEL
        return httpx.Response(200, json=list(self.issues), request=httpx.Request("GET", url))

    def post(self, url, **kw):
        self.posts.append(kw["json"])
        if self.post_status < 300:
            self.issues.append({"number": len(self.issues) + 1, **kw["json"]})
        return httpx.Response(self.post_status, json={}, request=httpx.Request("POST", url))

    def patch(self, url, **kw):
        self.patches.append(kw["json"])
        number = int(url.rsplit("/", 1)[1])
        for issue in self.issues:
            if issue["number"] == number:
                issue["body"] = kw["json"]["body"]
        return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv(oa.ALERT_REPO_ENV, "example-org/grug")
    oa._seen.clear()
    fake = FakeGitHub()
    claims: set[str] = set()

    def claim(key, ttl):
        if key in claims:
            return False
        claims.add(key)
        return True

    with patch.object(oa.httpx, "get", side_effect=fake.get), \
         patch.object(oa.httpx, "post", side_effect=fake.post), \
         patch.object(oa.httpx, "patch", side_effect=fake.patch), \
         patch("github_app_auth.get_app_jwt", return_value="jwt"), \
         patch("github_app_auth.with_install_token_retry", side_effect=lambda i, fn, **k: fn("tok")), \
         patch("adapters.install_store.claim_operator_alert", side_effect=claim), \
         patch("adapters.install_store.release_operator_alert", side_effect=claims.discard):
        fake.claims = claims
        yield fake
    oa._seen.clear()


def test_a_402_opens_one_labelled_issue_without_the_provider_text(gh) -> None:
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "opened"
    assert len(gh.posts) == 1
    issue = gh.posts[0]
    assert issue["labels"] == ["loom:factory"]
    assert "openrouter" in issue["title"] and "2026-12-02" in issue["title"]
    assert "402" in issue["body"]
    assert "credits" not in issue["body"].lower()


def test_a_second_402_the_same_day_refreshes_the_issue(gh) -> None:
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "opened"
    # Inside the hour the process only counts the event.
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "throttled"
    # Backdate the last write past the hour (a fresh runner's monotonic
    # clock can itself be under an hour, so never use a small constant).
    oa._seen[("openrouter", "2026-12-02")] = (
        time.monotonic() - oa._REFRESH_SECONDS - 1
    )
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "refreshed"
    assert len(gh.posts) == 1 and len(gh.patches) == 1
    assert "Events" not in gh.issues[0]["body"]


def test_another_pod_holding_the_claim_opens_nothing(gh) -> None:
    gh.claims.add("llm_backend_unusable:openrouter:2026-12-02")
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "skipped"
    assert gh.posts == []


def test_a_refused_write_frees_the_claim_and_never_raises(gh) -> None:
    gh.post_status = 422
    assert oa.raise_backend_unusable("poolside", 404, now=DAY) == "failed"
    assert gh.claims == set()
    gh.post_status = 201
    assert oa.raise_backend_unusable("poolside", 404, now=DAY) == "opened"


def test_unset_repo_disables_the_alert(monkeypatch) -> None:
    monkeypatch.delenv(oa.ALERT_REPO_ENV, raising=False)
    with patch.object(oa.httpx, "post") as post:
        assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "disabled"
    assert post.call_count == 0


def test_only_an_unusable_failure_triggers_the_alert() -> None:
    with patch.object(lc, "alert_backend_unusable") as alert:
        lc._log_backend_failure(backend_value="poolside", status=402, error="e")
        lc._log_backend_failure(backend_value="poolside", status=429, error="e")
        lc._log_backend_failure(backend_value="poolside", status=503, error="e")
    alert.assert_called_once_with("poolside", 402)


def test_the_issue_is_found_on_a_later_page(gh) -> None:
    marker = oa._marker("openrouter", "2026-12-02")
    full = [{"number": n, "body": "x"} for n in range(1, 101)]
    pages = {1: full, 2: [{"number": 101, "body": marker}]}

    def paged(url, **kw):
        if url.endswith("/installation"):
            return httpx.Response(200, json={"id": 7}, request=httpx.Request("GET", url))
        return httpx.Response(
            200, json=pages.get(kw["params"]["page"], []),
            request=httpx.Request("GET", url),
        )

    with patch.object(oa.httpx, "get", side_effect=paged):
        assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "refreshed"
    assert gh.posts == []


def test_old_days_are_pruned_from_the_throttle_map(gh) -> None:
    oa._seen[("openrouter", "2026-11-30")] = 1.0
    oa.raise_backend_unusable("openrouter", 402, now=DAY)
    assert set(oa._seen) == {("openrouter", "2026-12-02")}
