"""Operator alert for an unusable LLM backend (grug#818).

A billing or key failure (402, 401) must reach an operator as one issue per
backend per day, and must never copy the provider's error text. A rate limit
(429) opens nothing.

One bad answer is not a dead backend (grug#2301): the alert waits for a streak
with no good answer in it, and closes its own issue when the backend answers.
The times in the flake test are the ones read on 2026-12-22.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

import llm_client as lc
import operator_alert as oa

DAY = datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc)


def after(hours: float) -> datetime:
    return DAY + timedelta(hours=hours)


class FakeStreaks:
    """The streak rows of `pg_install_store`, in memory. The SQL itself is
    tested against Postgres in `services/api/tests/test_pg_stores.py`."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def note(self, backend, *, now, min_answers, min_seconds):
        row = self.rows.setdefault(backend, {"since": now, "count": 0, "alerted": False})
        if row["count"] == 0:
            # Like the SQL: a streak's first answer never sets `alerted`.
            row.update(since=now, count=1)
            return dict(row)
        row["count"] += 1
        if row["count"] >= min_answers and now - row["since"] >= min_seconds:
            row["alerted"] = True
        return dict(row)

    def end(self, backend):
        row = self.rows.get(backend)
        if row is None:
            return False
        row["count"] = 0
        return row["alerted"]

    def is_over(self, backend):
        return backend not in self.rows or self.rows[backend]["count"] == 0

    def clear(self, backend):
        if self.is_over(backend):
            self.rows.pop(backend, None)


class FakeGitHub:
    """Records issue writes; one issue list shared across calls."""

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.posts: list[dict] = []
        self.patches: list[dict] = []
        self.post_status = 201
        self.patch_status = 200

    def get(self, url, **kw):
        if url.endswith("/installation"):
            return httpx.Response(200, json={"id": 7}, request=httpx.Request("GET", url))
        assert kw["params"]["labels"] == oa.ALERT_LABEL
        found = [i for i in self.issues if i.get("state", "open") == "open"]
        first = (kw["params"]["page"] - 1) * 100
        found = found[first:first + 100]
        return httpx.Response(200, json=found, request=httpx.Request("GET", url))

    def post(self, url, **kw):
        self.posts.append(kw["json"])
        if self.post_status < 300:
            self.issues.append({"number": len(self.issues) + 1, **kw["json"]})
        return httpx.Response(self.post_status, json={}, request=httpx.Request("POST", url))

    def patch(self, url, **kw):
        self.patches.append(kw["json"])
        number = int(url.rsplit("/", 1)[1])
        for issue in self.issues:
            if issue["number"] == number and self.patch_status < 300:
                issue.update(kw["json"])
        return httpx.Response(self.patch_status, json={}, request=httpx.Request("PATCH", url))


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv(oa.ALERT_REPO_ENV, "example-org/grug")
    oa._seen.clear()
    oa._good_reported.clear()
    fake = FakeGitHub()
    streaks = FakeStreaks()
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
         patch("adapters.install_store.release_operator_alert", side_effect=claims.discard), \
         patch("adapters.install_store.note_backend_failure_streak", side_effect=streaks.note), \
         patch("adapters.install_store.end_backend_failure_streak", side_effect=streaks.end), \
         patch("adapters.install_store.backend_streak_is_over", side_effect=streaks.is_over), \
         patch("adapters.install_store.clear_backend_alert", side_effect=streaks.clear):
        fake.claims = claims
        yield fake
    oa._seen.clear()
    oa._good_reported.clear()


def bad_from(hours: float, backend: str = "openrouter") -> None:
    """Two bad answers, an hour apart: one short of an alert."""
    for hour in (hours, hours + 1):
        assert oa.raise_backend_unusable(backend, 402, now=after(hour)) == "counted"


def test_a_402_streak_opens_one_labelled_issue_without_the_provider_text(hub) -> None:
    bad_from(-3)
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "opened"
    assert len(hub.posts) == 1
    issue = hub.posts[0]
    assert issue["labels"] == ["loom:factory"]
    assert "openrouter" in issue["title"] and "2026-12-02" in issue["title"]
    assert "402" in issue["body"]
    assert "credits" not in issue["body"].lower()


def test_a_later_402_the_same_day_refreshes_the_issue(hub) -> None:
    bad_from(-3)
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "opened"
    # Inside the hour the process only counts the event in the store.
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "throttled"
    # Backdate the last write past the hour (a fresh runner's monotonic
    # clock can itself be under an hour, so never use a small constant).
    oa._seen[("openrouter", "2026-12-02")] = (
        time.monotonic() - oa._REFRESH_SECONDS - 1
    )
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "refreshed"
    assert len(hub.posts) == 1 and len(hub.patches) == 1
    assert "Events" not in hub.issues[0]["body"]


def test_another_pod_holding_the_claim_opens_nothing(hub) -> None:
    bad_from(-3)
    hub.claims.add("llm_backend_unusable:openrouter:2026-12-02")
    assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "skipped"
    assert hub.posts == []


def test_a_refused_write_frees_the_claim_and_never_raises(hub) -> None:
    bad_from(-3, "poolside")
    hub.post_status = 422
    assert oa.raise_backend_unusable("poolside", 404, now=DAY) == "failed"
    assert hub.claims == set()
    hub.post_status = 201
    assert oa.raise_backend_unusable("poolside", 404, now=DAY) == "opened"


def test_an_unlisted_self_hosted_model_opens_one_issue_and_a_listed_one_closes_it(hub) -> None:
    bad_from(-3, oa.UNLISTED_MODEL)
    assert oa.raise_backend_unusable(oa.UNLISTED_MODEL, 0, now=DAY) == "opened"
    issue = hub.posts[0]
    assert "is on no list" in issue["title"]
    assert "GRUG_CAVE_TRUSTED_EMPTY_MODELS" in issue["body"]
    assert "GRUG_CAVE_SECOND_LOOK_MODELS" in issue["body"]
    assert "HTTP" not in issue["body"]
    assert oa.resolve_backend_usable(oa.UNLISTED_MODEL, now=after(1)) == "closed"
    assert hub.issues[0]["state"] == "closed"


def test_unset_repo_disables_the_alert(monkeypatch) -> None:
    monkeypatch.delenv(oa.ALERT_REPO_ENV, raising=False)
    with patch.object(oa.httpx, "post") as post, patch.object(oa, "_start") as start:
        assert oa.raise_backend_unusable("openrouter", 402, now=DAY) == "disabled"
        assert oa.resolve_backend_usable("openrouter", now=DAY) == "disabled"
        oa.alert_backend_unusable("openrouter", 402)
        oa.note_backend_answered("openrouter")
    assert post.call_count == 0 and start.call_count == 0


def test_only_an_unusable_failure_triggers_the_alert() -> None:
    with patch.object(lc, "alert_backend_unusable") as alert:
        lc._log_backend_failure(backend_value="poolside", status=402, error="e")
        lc._log_backend_failure(backend_value="poolside", status=429, error="e")
        lc._log_backend_failure(backend_value="poolside", status=503, error="e")
    alert.assert_called_once_with("poolside", 402)


def test_the_issue_is_found_on_a_later_page(hub) -> None:
    bad_from(-3)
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
    assert hub.posts == []


def test_old_days_are_pruned_from_the_throttle_map(hub) -> None:
    bad_from(-3)
    oa._seen[("openrouter", "2026-11-30")] = 1.0
    oa.raise_backend_unusable("openrouter", 402, now=DAY)
    assert set(oa._seen) == {("openrouter", "2026-12-02")}


# --- grug#2301: one bad answer is not a dead backend ------------------------


def test_the_flake_of_2026_12_22_opens_nothing(hub) -> None:
    # Every 404 both pods logged for one free route, then the 200 at 07:21Z.
    for clock in ("06:21:14", "06:23:24", "06:25:05", "06:25:25", "06:44:55",
                  "06:46:02", "07:10:26", "07:16:23"):
        at = datetime.fromisoformat(f"2026-12-22T{clock}+00:00")
        assert oa.raise_backend_unusable("openrouter", 404, now=at) == "counted"
    assert oa.resolve_backend_usable("openrouter") == "healthy"
    assert hub.posts == [] and hub.patches == []


@pytest.mark.parametrize("status", [401, 402, 403, 404])
def test_a_dead_backend_raises_three_hours_in(hub, status) -> None:
    # One call an hour, the least a dead key gets while its breaker is open.
    outcomes = [
        oa.raise_backend_unusable("openrouter", status, now=after(hour))
        for hour in range(4)
    ]
    assert outcomes == ["counted", "counted", "counted", "opened"]
    assert "since 2026-12-02 05:00:00Z" in hub.issues[0]["body"]


def test_two_stray_bad_answers_hours_apart_open_nothing(hub) -> None:
    assert oa.raise_backend_unusable("openrouter", 404, now=DAY) == "counted"
    assert oa.raise_backend_unusable("openrouter", 404, now=after(9)) == "counted"


def test_a_good_answer_starts_the_streak_again(hub) -> None:
    bad_from(0)
    assert oa.resolve_backend_usable("openrouter") == "healthy"
    bad_from(3)
    assert hub.posts == []


def test_one_backend_answering_does_not_clear_another(hub) -> None:
    bad_from(0)
    assert oa.resolve_backend_usable("poolside") == "healthy"
    assert oa.raise_backend_unusable("openrouter", 404, now=after(3)) == "opened"


def test_recovery_closes_every_day_of_its_own_alert_only(hub) -> None:
    bad_from(0)
    for hour in (3, 27):
        assert oa.raise_backend_unusable("openrouter", 404, now=after(hour)) == "opened"
    other = {"number": 90, "body": oa._marker("poolside", "2026-12-02")}
    unrelated = {"number": 91, "body": "a factory fault"}
    hub.issues += [other, unrelated]

    assert oa.resolve_backend_usable("openrouter", now=after(28)) == "closed"
    mine = [i for i in hub.issues if i["number"] < 90]
    assert [i["state"] for i in mine] == ["closed", "closed"]
    assert all("answered again at 2026-12-03 09:00:00Z" in i["body"] for i in mine)
    assert "state" not in other and "state" not in unrelated
    # Nothing left to do: the next good answer writes nothing.
    writes = len(hub.patches)
    assert oa.resolve_backend_usable("openrouter") == "healthy"
    assert len(hub.patches) == writes


def test_a_second_failure_the_same_day_opens_a_new_issue(hub) -> None:
    bad_from(0)
    assert oa.raise_backend_unusable("openrouter", 404, now=after(3)) == "opened"
    assert oa.resolve_backend_usable("openrouter") == "closed"
    oa._seen.clear()  # the hourly throttle has run out by then
    bad_from(5)
    assert oa.raise_backend_unusable("openrouter", 404, now=after(8)) == "opened"


def test_a_failed_close_is_tried_again(hub) -> None:
    bad_from(0)
    oa.raise_backend_unusable("openrouter", 404, now=after(3))
    hub.patch_status = 422
    assert oa.resolve_backend_usable("openrouter") == "failed"
    hub.patch_status = 200
    assert oa.resolve_backend_usable("openrouter") == "closed"
    assert hub.issues[0]["state"] == "closed"


def test_a_cut_short_issue_list_is_not_taken_for_a_finished_close(hub, monkeypatch) -> None:
    monkeypatch.setattr(oa, "_MAX_PAGES", 1)
    bad_from(0)
    # A full last page: more may follow, and the alert must still open.
    hub.issues += [{"number": n, "body": "a factory fault"} for n in range(1000, 1100)]
    assert oa.raise_backend_unusable("openrouter", 404, now=after(3)) == "opened"
    alert = hub.issues.pop()
    hub.issues.insert(0, alert)  # newest first, as GitHub lists them
    assert oa.resolve_backend_usable("openrouter") == "failed"
    assert alert["state"] == "closed"  # what the list held is closed
    # The alert is still recorded, so a list that ends finishes it.
    del hub.issues[1:]
    assert oa.resolve_backend_usable("openrouter") == "closed"
    assert oa.resolve_backend_usable("openrouter") == "healthy"


def test_a_good_answer_while_the_issue_opens_leaves_none_open(hub) -> None:
    bad_from(0)

    def post_after_a_good_answer(url, **kw):
        # Another pod's good answer lists no issue: it is not there yet. Its
        # clear may land before or after this post; here it is still to come.
        with patch("adapters.install_store.clear_backend_alert"):
            assert oa.resolve_backend_usable("openrouter") == "closed"
        return hub.post(url, **kw)

    with patch.object(oa.httpx, "post", side_effect=post_after_a_good_answer):
        assert oa.raise_backend_unusable("openrouter", 404, now=after(3)) == "recovered"
    assert [i["state"] for i in hub.issues] == ["closed"]


def test_a_streak_cleared_while_the_issue_opens_leaves_none_open(hub) -> None:
    bad_from(0)

    def post_after_a_finished_recovery(url, **kw):
        assert oa.resolve_backend_usable("openrouter") == "closed"
        return hub.post(url, **kw)

    with patch.object(oa.httpx, "post", side_effect=post_after_a_finished_recovery):
        assert oa.raise_backend_unusable("openrouter", 404, now=after(3)) == "recovered"
    assert [i["state"] for i in hub.issues] == ["closed"]


def test_a_store_outage_never_raises(hub) -> None:
    down = OSError("store down")
    with patch("adapters.install_store.note_backend_failure_streak", side_effect=down), \
         patch("adapters.install_store.end_backend_failure_streak", side_effect=down):
        assert oa.raise_backend_unusable("openrouter", 404, now=DAY) == "failed"
        assert oa.resolve_backend_usable("openrouter") == "failed"


def test_good_answers_reach_the_store_once_per_window_or_after_a_bad_one(hub) -> None:
    with patch.object(oa, "_start") as start:
        oa.note_backend_answered("openrouter")
        oa.note_backend_answered("openrouter")
        assert start.call_count == 1
        oa.raise_backend_unusable("openrouter", 404, now=DAY)
        oa.note_backend_answered("openrouter")
        assert start.call_count == 2


@pytest.mark.parametrize("status,ends", [(200, True), (404, False), (429, False), (503, False)])
def test_only_a_2xx_ends_the_streak(status, ends) -> None:
    config = lc._BACKEND_CONFIGS[lc.Backend.OPENROUTER]
    answer = httpx.Response(status, json={})
    with patch.object(lc.provider_wire, "call", return_value=answer), \
         patch.object(lc, "note_backend_answered") as good:
        assert lc._call_backend(config, []) is answer
    assert [c.args for c in good.call_args_list] == ([("openrouter",)] if ends else [])
