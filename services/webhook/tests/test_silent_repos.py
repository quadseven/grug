"""The alarm for repos the App can no longer see (#2362)."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml

import silent_repos as sr
from tests.test_operator_alert import DAY, FakeStreaks, after, hub  # noqa: F401 - pytest fixture

ON = {"tpm_enabled": True, "code_reviewer_enabled": True}
OFF = {"tpm_enabled": False, "code_reviewer_enabled": False}


@pytest.fixture
def world(hub, monkeypatch):  # noqa: F811 - the imported fixture
    """Installation 1 stores repos 10 and 20; `listed` is what GitHub names."""
    monkeypatch.delenv(sr.OFF_ON_PURPOSE_ENV, raising=False)
    streaks = FakeStreaks()
    hub.stored = {1: {10: ON, 20: ON}}
    hub.listed = {1: [10, 20]}

    def page_all(token, url, **kw):
        assert url.endswith("/installation/repositories") and kw["max_pages"] is None
        found = hub.listed[int(token)]
        if isinstance(found, Exception):
            raise found
        return [{"id": i} for i in found]

    # The alert module imports these at call time, `silent_repos` at import:
    # both must reach the same rows.
    with patch.object(sr, "with_install_token_retry", side_effect=lambda i, fn: fn(str(i))), \
         patch.object(sr.github_rest, "paginate_all", side_effect=page_all), \
         patch.object(sr, "get_repo_configs", side_effect=lambda i: hub.stored[i]), \
         patch.object(sr, "note_backend_failure_streak", side_effect=streaks.note), \
         patch.object(sr, "end_backend_failure_streak", side_effect=streaks.end):
        yield hub


def run(*hours: float, installs=(1,)):
    for hour in hours:
        result = sr.report_silent_repos(list(installs), now=after(hour))
    return result


def open_issues(world):
    return [i for i in world.issues if i.get("state", "open") == "open"]


def test_a_repo_off_the_list_for_a_day_is_named_by_id(world) -> None:
    world.listed[1] = [10]
    assert run(0, 12, 23.9) == (0, 0)
    assert world.posts == []
    assert run(24) == (1, 0)
    assert len(world.posts) == 1
    assert "| 20 | 2026-12-02 05:00:00Z |" in world.posts[0]["body"]
    assert "| 10 |" not in world.posts[0]["body"]


def test_a_long_outage_keeps_one_issue(world) -> None:
    world.listed[1] = [10]
    run(0, 12, 24, 48, 72, 240)
    assert len(world.posts) == 1
    assert "last checked" in open_issues(world)[0]["body"]


def test_two_misses_a_day_apart_are_no_outage(world) -> None:
    world.listed[1] = [10]
    assert run(0, 24) == (0, 0)


def test_a_repo_that_came_back_starts_a_new_day(world) -> None:
    world.listed[1] = [10]
    run(0, 12)
    world.listed[1] = [10, 20]
    run(13)
    world.listed[1] = [10]
    assert run(14, 26, 37) == (0, 0)
    assert run(38) == (1, 0)


def test_the_issue_closes_when_every_repo_is_back(world) -> None:
    world.listed[1] = [99]
    assert run(0, 12, 24) == (2, 0)
    world.listed[1] = [10]
    assert run(25) == (1, 0)
    assert len(open_issues(world)) == 1
    world.listed[1] = [10, 20]
    assert run(26) == (0, 0)
    assert open_issues(world) == []


def test_an_outage_that_ends_with_the_next_run_leaves_no_issue_open(world) -> None:
    world.listed[1] = [10]
    run(0, 12, 24)
    world.listed[1] = [10, 20]
    run(24.25)
    assert [i["state"] for i in world.issues] == ["closed"]


def test_a_repo_taken_off_on_purpose_leaves_the_alarm(world, monkeypatch) -> None:
    world.listed[1] = [10]
    run(0, 12, 24)
    monkeypatch.setenv(sr.OFF_ON_PURPOSE_ENV, " 20, oops,")
    assert run(25) == (0, 0)
    assert open_issues(world) == []


def test_every_entry_of_the_deployed_list_is_read_as_an_id(monkeypatch) -> None:
    """An entry that is no number is skipped without a word (#2448)."""
    manifest = yaml.safe_load(
        (Path(__file__).parents[3] / "k8s/poller-cronjob.yaml").read_text(encoding="utf-8")
    )
    pod = manifest["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
    entries = env[sr.OFF_ON_PURPOSE_ENV].split(",")
    monkeypatch.setenv(sr.OFF_ON_PURPOSE_ENV, env[sr.OFF_ON_PURPOSE_ENV])
    assert 1083327832 in sr.repos_off_on_purpose()
    assert len(sr.repos_off_on_purpose()) == len(entries)


def test_a_repo_with_both_reviewers_off_is_not_expected_to_speak(world) -> None:
    world.stored[1][20] = OFF
    world.listed[1] = [10]
    assert run(0, 12, 24) == (0, 0)


@pytest.mark.parametrize("unread", [httpx.ConnectTimeout("slow"), []])
def test_an_unread_list_neither_raises_nor_closes(world, unread) -> None:
    world.listed[1] = [10]
    run(0, 12, 24)
    world.listed[1] = unread
    assert run(25) == (0, 1)
    assert len(open_issues(world)) == 1


def test_an_unread_installation_does_not_mute_another(world) -> None:
    world.stored[2] = {30: ON}
    world.listed = {1: httpx.ConnectTimeout("slow"), 2: [40]}
    assert run(0, 12, 24, installs=(1, 2)) == (1, 1)
    assert "| 30 |" in world.posts[0]["body"]


def test_the_day_in_the_title_is_the_day_the_alert_began(world) -> None:
    world.listed[1] = [10]
    run(0, 12, 24, 72)
    day = (DAY + timedelta(hours=24)).strftime("%Y-%m-%d")
    assert world.posts[0]["title"].endswith(f"(since {day})")
