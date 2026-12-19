"""A queued agent pass publishes an isolated Git change and records its CI result."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "services" / "_shared"))
sys.path.insert(0, str(_ROOT / "services" / "webhook"))

import action_job
import agent_autofix
import autofix_stack
import dispatcher
import review_session as rs
from bot_identity import bot_login
from personas.code_reviewer import hunt_link
from personas.code_reviewer.persona import Finding

_REPO = "example-owner/sample-project"
_HEAD = "0123456789abcdef0123456789abcdef01234567"
_STACK_HEAD = "abcdef0123456789abcdef0123456789abcdef01"
_BRANCH = "grug/autofix/pr-12-01234567-91"
_SOURCE = "def check():\n    return 'unsafe'\n"
_FILES = ("src/elder.py", "src/guard.py", "src/uncertain.py", "src/resolved.py")
_PR = {
    "state": "open",
    "head": {"sha": _HEAD, "ref": "feature", "repo": {"full_name": _REPO, "id": 13}},
}


def _session():
    session = rs.new_session(_REPO, 12, at="2026-01-01T00:00:00Z")
    for persona, paths in [("elder", _FILES[::2] + (_FILES[3],)), ("guard", (_FILES[1],))]:
        run = rs.ReviewRun(persona, persona, _HEAD, "opened", session.created_at)
        session = rs.start_run(session, run)
        observations = hunt_link.observe(
            [Finding(path, 2, "high", "example-rule", "Check the return value", None) for path in paths],
            dict.fromkeys(paths, _SOURCE), {}, persona=persona,
        )
        session = rs.complete_run(
            session, run.run_id, findings=observations, anchors={}, at=session.created_at,
        )
    resolved = next(f for f in session.findings if f.path == _FILES[3])
    return rs.apply_event(
        session, resolved.finding_id, "resolved", at=session.created_at, sha=_HEAD,
    )


def _generate(finding, _source):
    if finding.path == _FILES[2]:
        return {"decision": "skip", "reason_code": "ambiguous", "confidence": 0.4}
    return {
        "decision": "fix", "confidence": 0.96,
        "old": "    return 'unsafe'\n", "new": "    return 'safe'\n",
    }


class _GitHub:
    def __init__(self, conclusion):
        self.writes = {}
        self.blobs = []
        self.stack = None
        self.conclusion = conclusion

    def _respond(self, request):
        tail = request.url.path.removeprefix(f"/repos/{_REPO}")
        if request.method == "GET":
            return httpx.Response(200, json=self._read(tail))
        assert request.headers["authorization"] == (
            "Bearer review" if request.method == "PATCH" else "Bearer commit"
        )
        payload = json.loads(request.content)
        self.writes[request.method, tail] = payload
        return httpx.Response(200, json=self._write(tail, payload))

    def _read(self, tail):
        tree = [{"path": path, "mode": "100644", "type": "blob"} for path in _FILES]
        return {
            "/pulls": [self.stack] if self.stack else [],
            f"/git/commits/{_HEAD}": {"tree": {"sha": "base-tree"}},
            "/git/trees/base-tree": {"tree": tree},
            f"/commits/{_STACK_HEAD}/check-runs": {"check_runs": [{
                "head_sha": _STACK_HEAD, "app": {"slug": "github-actions"},
                "status": "completed", "conclusion": self.conclusion,
            }]},
        }[tail]

    def _write(self, tail, payload):
        if tail == "/git/blobs":
            self.blobs.append(base64.b64decode(payload["content"]).decode())
            return {"sha": f"blob-{len(self.blobs)}"}
        if tail == "/pulls":
            self.stack = {
                "number": 51, "body": payload["body"],
                "user": {"login": bot_login()}, "head": {"sha": _STACK_HEAD},
                "html_url": f"https://github.com/{_REPO}/pull/51",
            }
            return self.stack
        return {"/git/trees": {"sha": "fixed-tree"}, "/git/commits": {"sha": _STACK_HEAD},
                "/git/refs": {}, "/pulls/51": {}}[tail]


@pytest.fixture
def installation(monkeypatch):
    def token(_installation, callback, purpose="review"):
        return callback(getattr(purpose, "value", purpose))

    replies = []
    monkeypatch.setattr("github_app_auth.with_install_token_retry", token)
    monkeypatch.setattr(action_job, "with_install_token_retry", token)
    monkeypatch.setattr(action_job, "_settle_command_reaction", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dispatcher, "is_install_allowlisted", lambda _: True)
    monkeypatch.setattr(agent_autofix, "_default_get_session", lambda *_: _session())
    monkeypatch.setattr(agent_autofix, "_default_fetch_pr", lambda *_: _PR)
    monkeypatch.setattr(agent_autofix, "get_repo_config", lambda *_: {"autofix_enabled": True})
    monkeypatch.setattr(agent_autofix, "_default_fetch_file", lambda *_: _SOURCE)
    monkeypatch.setattr(agent_autofix, "_default_post_reply", lambda *args: replies.append(args[-1]))
    monkeypatch.setattr(agent_autofix, "_generate_agent_fix", _generate)
    return replies


@pytest.mark.parametrize(("conclusion", "result"), [("failure", "FAILED"), ("success", "PASSED")])
def test_autofix_builds_and_verifies_stacked_pr(monkeypatch, installation, conclusion, result):
    github = _GitHub(conclusion)
    with httpx.Client(transport=httpx.MockTransport(github._respond)) as client:
        def request(token, method, url, json=None):
            return client.request(method, url, json=json, headers={"Authorization": f"Bearer {token}"})

        monkeypatch.setattr(autofix_stack, "_github_request", request)
        status = action_job.run_action_job({
            "verb": "autofix", "comment_id": 91, "install_id": 7, "repo": _REPO,
            "pr_number": 12, "head_sha": _HEAD,
        })
        verification = dispatcher.dispatch("check_suite", {
            "action": "completed", "installation": {"id": 7}, "repository": {"full_name": _REPO},
            "check_suite": {"head_branch": _BRANCH, "head_sha": _STACK_HEAD},
        })

    assert status == "dispatched"
    assert verification == {"status": "recorded", "result": result, "pr_number": 51}
    assert github.blobs == [_SOURCE.replace("unsafe", "safe")] * 2
    assert github.writes["POST", "/git/commits"]["parents"] == [_HEAD]
    assert github.writes["POST", "/git/refs"]["ref"] == f"refs/heads/{_BRANCH}"
    created = github.writes["POST", "/pulls"]
    assert (created["base"], created["head"], created["draft"]) == ("feature", _BRANCH, True)
    updated = github.writes["PATCH", "/pulls/51"]["body"]
    assert f"Verification result: {result}" in updated
    assert "Grug could not make a confident change" in updated
    assert all(f"`{path}:2`" in updated for path in _FILES[:3])
    assert _FILES[3] not in updated
    assert "/pull/51" in installation[0]


def test_stale_check_suite_cannot_overwrite_verification():
    def unused(*_args):
        pytest.fail("stale check suite must not read or write verification")

    result = autofix_stack.update_autofix_verification(
        owner="example-owner", repo="sample-project", head_branch=_BRANCH,
        head_sha=_HEAD, token_fn=unused, list_check_runs=unused, update_pr_body=unused,
        find_stacked_pr=lambda *_: {"number": 51, "head": {"sha": _STACK_HEAD}},
    )
    assert result["status"] == "no_op"


def test_queued_autofix_stops_when_repo_disables_it(monkeypatch, installation):
    monkeypatch.setattr(agent_autofix, "get_repo_config", lambda *_: {})

    def unexpected(*_args):
        pytest.fail("autofix is off before model work or branch creation")

    monkeypatch.setattr(agent_autofix, "_generate_agent_fix", unexpected)
    monkeypatch.setattr(agent_autofix, "stacked_pr_apply", unexpected)
    status = action_job.run_action_job({
        "verb": "autofix", "comment_id": 91, "install_id": 7, "repo": _REPO,
        "pr_number": 12, "head_sha": _HEAD,
    })

    assert status == "skip"
    assert "autofix is turned off" in installation[0]



def test_old_guard_review_threads_recover_only_open_bot_findings(monkeypatch):
    root = {
        "author": {"login": bot_login()},
        "pullRequestReview": {"body": "Guard review\n\n<!-- grug:review persona=guard -->"},
        "body": "Check the return value.\n\n<!-- grug-rule:example-rule -->",
        "fullDatabaseId": "3000000001",
        "path": "src/guard.py",
        "originalLine": 2,
        "diffHunk": "@@ -1,2 +1,2 @@\n def check():\n+    return 'unsafe'",
    }
    resolved = {**root, "fullDatabaseId": "3000000002"}
    other = {**root, "author": {"login": "another-reviewer"}, "fullDatabaseId": "3000000003"}
    threads = [
        {"isResolved": closed, "comments": {"nodes": [comment]}}
        for closed, comment in [(False, root), (True, resolved), (False, other)]
    ]
    monkeypatch.setattr(agent_autofix, "_fetch_threads", lambda *_args, **_kwargs: threads)

    findings, skipped = agent_autofix._filter_threads(
        [], token_fn=lambda callback: callback("review"), owner="example-owner",
        repo="sample-project", pr_number=12, include_legacy_guard=True,
    )
    assert len(findings) == 1 and not skipped
    assert findings[0].inline_comment_ids == (3000000001,)
    assert findings[0].evidence == "    return 'unsafe'"



def test_legacy_guard_lookup_failure_reaches_worker_failure_reply(monkeypatch, installation):
    def unavailable(*_args, **_kwargs):
        raise httpx.ConnectError("temporary connection failure")

    failures = []
    monkeypatch.setattr(agent_autofix, "_default_get_session", lambda *_: None)
    monkeypatch.setattr(agent_autofix, "_fetch_threads", unavailable)
    monkeypatch.setattr(action_job, "_post_error_reply", lambda *args: failures.append(args))
    status = action_job.run_action_job({
        "verb": "autofix", "comment_id": 91, "install_id": 7, "repo": _REPO,
        "pr_number": 12, "head_sha": _HEAD,
    })

    assert status == "autofix_failed"
    assert failures == [(7, "example-owner", "sample-project", 12, "autofix")]
    assert not installation
