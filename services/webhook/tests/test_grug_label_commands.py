from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from dispatcher import _ensure_command_labels_for_pr, dispatch


def _payload(label: str = "grug:improve") -> dict:
    return {
        "action": "labeled",
        "label": {"name": label},
        "pull_request": {
            "number": 42,
            "body": "plan body",
            "head": {"sha": "a" * 40},
            "user": {"login": "sample-author"},
        },
        "repository": {
            "id": 777,
            "name": "sample-repo",
            "full_name": "sample-owner/sample-repo",
            "owner": {"login": "sample-owner"},
        },
        "installation": {"id": 999},
        "sender": {"login": "sample-maintainer", "type": "User"},
    }


def _http_response(status_code: int, body: dict | None = None):
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = body or {}
    return response


def _allowed_command_gates(monkeypatch):
    monkeypatch.setattr("dispatcher.is_install_allowlisted", lambda *_: True)
    monkeypatch.setattr("dispatcher.is_persona_enabled", lambda *_: True)
    monkeypatch.setattr("dispatcher._actor_has_write", lambda *args, **kwargs: True)
    monkeypatch.setattr("dispatcher._sender_is_allowed_app_bot", lambda *_: False)
    monkeypatch.setattr("dispatcher._defer_if_budget_spent", lambda **_: None)
    monkeypatch.setattr(
        "github_app_auth.with_install_token_retry",
        lambda _install_id, fn, **_kwargs: fn("test-token"),
    )
    monkeypatch.setattr(
        "httpx.get",
        lambda *_args, **_kwargs: _http_response(
            200, {"head": {"sha": "b" * 40}, "body": "plan body"}
        ),
    )
    monkeypatch.setattr("httpx.delete", lambda *_args, **_kwargs: _http_response(200))


def test_improve_label_uses_comment_command_gates_without_comment_reaction(monkeypatch):
    _allowed_command_gates(monkeypatch)
    calls = []

    def run_command(*args, **kwargs):
        calls.append(("queued", args, kwargs))
        return {"status": "dispatched", "verb": "improve"}

    def remove_label(*args, **kwargs):
        calls.append(("removed", args, kwargs))
        return _http_response(200)

    monkeypatch.setattr("interactive.run_command", run_command)
    monkeypatch.setattr("httpx.delete", remove_label)

    result = dispatch("pull_request", _payload(), delivery_id="delivery-one")

    assert result == {"status": "dispatched", "verb": "improve", "trigger": "label"}
    assert [call[0] for call in calls] == ["queued", "removed"]
    assert calls[0][1][0:2] == ("improve", "")
    assert calls[0][2]["acknowledge"] is False
    assert calls[0][2]["comment_id"] > 0
    assert calls[1][1][0].endswith("/labels/grug%3Aimprove")


def test_recheck_label_runs_the_shared_chief_recheck(monkeypatch):
    _allowed_command_gates(monkeypatch)
    evaluation = SimpleNamespace(passed=True)
    recheck = MagicMock(return_value=(evaluation, {"result": "pass"}))
    monkeypatch.setattr("dispatcher.run_chief_recheck", recheck)
    monkeypatch.setattr("personas.tpm.persona.is_trusted_operator", lambda _pr: False)
    removed = []
    monkeypatch.setattr("httpx.delete", lambda *args, **kwargs: removed.append(args[0])
                       or _http_response(200))

    result = dispatch("pull_request", _payload("grug:recheck"), delivery_id="delivery-two")

    assert result == {
        "status": "dispatched", "persona": "tpm", "trigger": "label", "result": "pass",
    }
    recheck.assert_called_once()
    assert removed and removed[0].endswith("/issues/42/labels/grug%3Arecheck")


def test_unwritable_label_actor_only_causes_label_removal(monkeypatch):
    _allowed_command_gates(monkeypatch)
    monkeypatch.setattr("dispatcher._actor_has_write", lambda *args, **kwargs: False)
    monkeypatch.setattr("httpx.post", MagicMock())
    delete = MagicMock(return_value=_http_response(200))
    monkeypatch.setattr("httpx.delete", delete)
    run_command = MagicMock()
    monkeypatch.setattr("interactive.run_command", run_command)
    chief = MagicMock()
    monkeypatch.setattr("dispatcher.run_chief_recheck", chief)

    result = dispatch("pull_request", _payload(), delivery_id="delivery-denied")

    assert result["status"] == "no_op"
    assert result["reason"] == "sender lacks write perm"
    run_command.assert_not_called()
    chief.assert_not_called()
    delete.assert_called_once()
    httpx.post.assert_not_called()


def test_each_readded_label_delivery_queues_again_then_removes_label(monkeypatch):
    _allowed_command_gates(monkeypatch)
    events = []
    command_ids = []

    def run_command(*args, **kwargs):
        events.append("queued")
        command_ids.append(kwargs["comment_id"])
        return {"status": "dispatched", "verb": "improve"}

    def remove_label(*args, **kwargs):
        events.append("removed")
        return _http_response(200)

    monkeypatch.setattr("interactive.run_command", run_command)
    monkeypatch.setattr("httpx.delete", remove_label)

    first = dispatch("pull_request", _payload(), delivery_id="delivery-a")
    second = dispatch("pull_request", _payload(), delivery_id="delivery-b")

    assert first["status"] == second["status"] == "dispatched"
    assert events == ["queued", "removed", "queued", "removed"]
    assert len(set(command_ids)) == 2


def test_labeled_event_with_other_label_is_ignored():
    result = dispatch("pull_request", _payload("bug"), delivery_id="delivery-other")
    assert result["status"] == "no_op"


def test_invalid_repo_coordinates_are_not_used_for_a_command_or_api_call(monkeypatch):
    payload = _payload()
    payload["repository"]["owner"]["login"] = "sample-owner/../../other"
    is_allowlisted = MagicMock(return_value=True)
    delete = MagicMock()
    command = MagicMock()
    monkeypatch.setattr("dispatcher.is_install_allowlisted", is_allowlisted)
    monkeypatch.setattr("httpx.delete", delete)
    monkeypatch.setattr("interactive.run_command", command)

    result = dispatch("pull_request", payload, delivery_id="delivery-invalid-repo")

    assert result == {"status": "skip", "reason": "invalid repository coordinates"}
    is_allowlisted.assert_not_called()
    delete.assert_not_called()
    command.assert_not_called()


def test_label_setup_does_not_hide_programming_errors(monkeypatch):
    def fail_with_bug(*_args, **_kwargs):
        raise TypeError("bad programmer argument")

    monkeypatch.setattr("github_app_auth.with_install_token_retry", fail_with_bug)

    with pytest.raises(TypeError, match="bad programmer argument"):
        _ensure_command_labels_for_pr(999, "sample-owner", "sample-repo")


def test_trigger_labels_are_created_for_a_repo_on_first_use(monkeypatch):
    """ensure_command_labels posts directly without pre-check GETs (at most 2 HTTP calls)."""
    from grug_command_labels import ensure_command_labels

    repo = "label-setup-sample"
    monkeypatch.setattr("grug_command_labels._READY", set())
    gets = []
    posts = []
    monkeypatch.setattr(
        "grug_command_labels.httpx.get",
        lambda url, **kwargs: gets.append(url) or _http_response(404),
    )
    monkeypatch.setattr(
        "grug_command_labels.httpx.post",
        lambda url, **kwargs: posts.append(kwargs["json"]) or _http_response(201),
    )

    assert ensure_command_labels("test-token", "sample-owner", repo)
    assert [label["name"] for label in posts] == ["grug:improve", "grug:recheck"]
    assert len(gets) == 0
    # Second call hits the _READY cache with zero additional HTTP requests.
    assert ensure_command_labels("test-token", "sample-owner", repo)
    assert len(posts) == 2


def test_trigger_labels_treat_422_as_already_present_with_at_most_two_requests(monkeypatch):
    """HTTP 422 from POST /labels means the label already exists and counts as success."""
    from grug_command_labels import ensure_command_labels

    monkeypatch.setattr("grug_command_labels._READY", set())
    gets = []
    posts = []
    monkeypatch.setattr(
        "grug_command_labels.httpx.get",
        lambda url, **kwargs: gets.append(url) or _http_response(200),
    )
    monkeypatch.setattr(
        "grug_command_labels.httpx.post",
        lambda url, **kwargs: posts.append(kwargs["json"]["name"]) or _http_response(422),
    )

    assert ensure_command_labels("test-token", "sample-owner", "existing-labels-repo")
    assert len(gets) == 0
    assert posts == ["grug:improve", "grug:recheck"]


def test_trigger_labels_do_not_cache_on_unexpected_status(monkeypatch):
    """A non-201/422 response returns False and does not populate _READY."""
    import grug_command_labels
    from grug_command_labels import ensure_command_labels

    monkeypatch.setattr("grug_command_labels._READY", set())
    monkeypatch.setattr(
        "grug_command_labels.httpx.post",
        lambda url, **kwargs: _http_response(403),
    )

    assert ensure_command_labels("test-token", "sample-owner", "forbidden-repo") is False
    assert ("sample-owner", "forbidden-repo") not in grug_command_labels._READY


def test_the_ready_cache_is_bounded(monkeypatch):
    from grug_command_labels import ensure_command_labels

    monkeypatch.setattr("grug_command_labels._READY_MAX", 2)
    monkeypatch.setattr("grug_command_labels._READY", set())
    monkeypatch.setattr(
        "grug_command_labels.httpx.post", lambda url, **kwargs: _http_response(422),
    )
    for n in range(5):
        assert ensure_command_labels("test-token", "sample-owner", f"repo-{n}")
    import grug_command_labels

    assert len(grug_command_labels._READY) <= 2
    assert ("sample-owner", "repo-4") in grug_command_labels._READY


def test_trigger_labels_ready_cache_is_thread_safe(monkeypatch):
    """Concurrent worker threads safely check, evict, and update _READY under lock."""
    from concurrent.futures import ThreadPoolExecutor

    import grug_command_labels
    from grug_command_labels import ensure_command_labels

    monkeypatch.setattr("grug_command_labels._READY_MAX", 8)
    monkeypatch.setattr("grug_command_labels._READY", set())
    monkeypatch.setattr(
        "grug_command_labels.httpx.post", lambda url, **kwargs: _http_response(201),
    )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda i: ensure_command_labels("test-token", "sample-owner", f"repo-{i}"),
                range(64),
            ),
        )

    assert all(results)
    assert len(grug_command_labels._READY) <= 8
