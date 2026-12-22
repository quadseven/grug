"""Consumer tests and webhook latency benchmark for `KIND_ACTION` jobs.

Covers:
- `rerun.enqueue_action` SQS message shape, `action-pr` FIFO group, and
  missing-queue-URL error handling.
- `rerun.handle_rerun_jobs` routing `KIND_ACTION` to `action_job.run_action_job`
  for `fix`, `docstrings`, and `tests`.
- Reaction settlement (`+1` on `dispatched`/`no_op`, `-1` on `skip`/failure)
  and non-raising terminal error handling (so SQS never redrives a partially
  committed mutation).
- Before/after webhook latency benchmark proving `POST /webhook/github`
  acknowledges `/grug fix`, `/grug docstrings`, and `/grug tests` without
  waiting for LLM generation or git commits.
"""
from __future__ import annotations

import gc
import hashlib
import hmac
import json
import time

import action_job
import autofix
import docstring_action
import pytest
import rerun
import rerun_queue as rq
import test_action
from fastapi.testclient import TestClient

_HEAD = "a" * 40
_WEBHOOK_SECRET = "test-action-webhook-secret"


def _sign(body: bytes) -> str:
    sig = hmac.new(_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={sig}"


def _sqs_event(encoded: rq.EncodedJob) -> dict:
    return {
        "Records": [{
            "body": encoded.body,
            "messageId": "msg-action-1",
            "attributes": {
                "ApproximateReceiveCount": "1",
                "ApproximateFirstReceiveTimestamp": str(int(time.time() * 1000)),
            },
        }],
    }


# --- Producer: rerun.enqueue_action ------------------------------------------


def test_enqueue_action_sends_action_job_with_action_pr_group(monkeypatch):
    sent: list[dict] = []

    class _FakeSqs:
        def send_message(self, **kwargs):
            sent.append(kwargs)

    monkeypatch.setattr(rerun, "_sqs", _FakeSqs())
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "https://sqs.example/grug-rerun-jobs.fifo")

    rerun.enqueue_action(
        verb="fix", install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=55, head_sha=_HEAD,
    )
    assert len(sent) == 1
    msg = sent[0]
    assert msg["QueueUrl"] == "https://sqs.example/grug-rerun-jobs.fifo"
    assert msg["MessageGroupId"] == rq.action_group_id(11, "myorg/myrepo", 7)
    assert msg["MessageDeduplicationId"] == "11:myorg/myrepo:7:action:55"
    body = json.loads(msg["MessageBody"])
    assert body == {
        "schema_version": rq.SCHEMA_VERSION,
        "kind": rq.KIND_ACTION,
        "verb": "fix",
        "install_id": 11,
        "repo": "myorg/myrepo",
        "pr_number": 7,
        "comment_id": 55,
        "head_sha": _HEAD,
    }


def test_enqueue_action_raises_when_queue_url_unset(monkeypatch):
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "")
    with pytest.raises(RuntimeError, match="GRUG_RERUN_QUEUE_URL"):
        rerun.enqueue_action(
            verb="fix", install_id=11, repo="myorg/myrepo", pr_number=7,
            comment_id=55, head_sha=_HEAD,
        )


# --- Consumer: rerun.handle_rerun_jobs -> action_job -------------------------


@pytest.mark.parametrize(
    ("verb", "module", "attr"),
    [
        ("fix", autofix, "run_fix"),
        ("docstrings", docstring_action, "run_docstrings"),
        ("tests", test_action, "run_tests"),
    ],
)
def test_handle_rerun_jobs_executes_action_and_settles_positive_reaction(
    monkeypatch, verb, module, attr,
):
    """`rerun.handle_rerun_jobs` routes `KIND_ACTION` to `run_fix`,
    `run_docstrings`, or `run_tests` with `with_install_token_retry` and
    settles the command reaction to `+1` on success."""
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda _id: True)
    seen: dict = {}
    settled: list[dict] = []

    def fake_token_retry(install_id, fn):
        seen["token_install_id"] = install_id
        return fn("tok-123")

    monkeypatch.setattr(action_job, "with_install_token_retry", fake_token_retry)
    monkeypatch.setattr(
        action_job,
        "_settle_command_reaction",
        lambda job, **kw: settled.append({"job": job, **kw}),
    )

    def fake_action(**kwargs):
        seen.update(kwargs)
        # Exercise token_fn to confirm it delegates to with_install_token_retry.
        assert kwargs["token_fn"](lambda t: f"got:{t}") == "got:tok-123"
        return {"status": "dispatched", "verb": verb}

    monkeypatch.setattr(module, attr, fake_action)

    encoded = rq.encode_action(
        verb=verb, install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=99, head_sha=_HEAD,
    )
    summary = rerun.handle_rerun_jobs(_sqs_event(encoded))
    assert summary == {"records": 1, "dispatched": 1, "skipped": 0}
    assert seen["install_id"] == 11
    assert seen["owner"] == "myorg"
    assert seen["repo"] == "myrepo"
    assert seen["pr_number"] == 7
    assert seen["head_sha"] == _HEAD
    assert seen["token_install_id"] == 11
    assert len(settled) == 1
    assert settled[0]["done"] is True
    assert settled[0]["install_id"] == 11
    assert settled[0]["owner"] == "myorg"
    assert settled[0]["repo_name"] == "myrepo"


@pytest.mark.parametrize(
    ("action_status", "expected_done"),
    [
        ("dispatched", True),
        ("no_op", True),
        ("skip", False),
    ],
)
def test_action_job_reaction_settlement_reflects_outcome(
    monkeypatch, action_status, expected_done,
):
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda _id: True)
    settled: list[bool] = []
    monkeypatch.setattr(
        action_job,
        "_settle_command_reaction",
        lambda _job, **kw: settled.append(bool(kw["done"])),
    )
    monkeypatch.setattr(
        autofix, "run_fix",
        lambda **_k: {"status": action_status, "verb": "fix"},
    )
    encoded = rq.encode_action(
        verb="fix", install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=99, head_sha=_HEAD,
    )
    rerun.handle_rerun_jobs(_sqs_event(encoded))
    assert settled == [expected_done]


@pytest.mark.parametrize(
    ("verb", "module", "attr", "expected_snippet"),
    [
        ("fix", autofix, "run_fix", "Grug could not apply the suggestions"),
        ("docstrings", docstring_action, "run_docstrings", "Grug could not generate docstrings"),
        ("tests", test_action, "run_tests", "Grug could not generate unit tests"),
    ],
)
def test_handle_rerun_jobs_action_failure_posts_reply_settles_negative_and_never_raises(
    monkeypatch, verb, module, attr, expected_snippet,
):
    """On exception (even after a partial commit attempt), `action_job` must
    post the existing error reply on the PR, settle the reaction to `-1`, and
    return a terminal status without raising so SQS does not redrive."""
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda _id: True)
    posted: list[tuple[str, dict]] = []
    settled: list[dict] = []

    monkeypatch.setattr(
        action_job, "with_install_token_retry",
        lambda _install_id, fn: fn("tok"),
    )
    monkeypatch.setattr(
        action_job, "_gh_post",
        lambda _tok, url, body: posted.append((url, body)) or {},
    )
    monkeypatch.setattr(
        action_job, "_settle_command_reaction",
        lambda job, **kw: settled.append({"job": job, **kw}),
    )

    def boom(**_k):
        raise RuntimeError("git commit crashed mid-flight")

    monkeypatch.setattr(module, attr, boom)

    encoded = rq.encode_action(
        verb=verb, install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=42, head_sha=_HEAD,
    )
    # Must NOT raise: a raise would cause SQS to redrive and duplicate commits.
    summary = rerun.handle_rerun_jobs(_sqs_event(encoded))
    assert summary == {"records": 1, "dispatched": 0, "skipped": 0}
    assert len(posted) == 1
    assert "/repos/myorg/myrepo/issues/7/comments" in posted[0][0]
    assert expected_snippet in posted[0][1]["body"]
    assert f"/grug {verb}" in posted[0][1]["body"]
    assert len(settled) == 1
    assert settled[0]["done"] is False


def test_action_job_unknown_verb_returns_skipped_without_raising(monkeypatch):
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda _id: True)
    settled: list[bool] = []
    monkeypatch.setattr(
        action_job, "_settle_command_reaction",
        lambda _job, **kw: settled.append(bool(kw["done"])),
    )
    encoded = rq.encode_action(
        verb="unknown-verb", install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=42, head_sha=_HEAD,
    )
    summary = rerun.handle_rerun_jobs(_sqs_event(encoded))
    assert summary == {"records": 1, "dispatched": 0, "skipped": 1}
    assert settled == [False]


def test_action_job_non_allowlisted_install_is_skipped(monkeypatch):
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda _id: False)
    monkeypatch.setattr(
        autofix, "run_fix",
        lambda **_k: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    encoded = rq.encode_action(
        verb="fix", install_id=11, repo="myorg/myrepo", pr_number=7,
        comment_id=42, head_sha=_HEAD,
    )
    summary = rerun.handle_rerun_jobs(_sqs_event(encoded))
    assert summary == {"records": 1, "dispatched": 0, "skipped": 1}


# --- Before/After Webhook Latency Benchmark ----------------------------------


@pytest.mark.parametrize(
    ("verb", "module", "attr"),
    [
        ("fix", autofix, "run_fix"),
        ("docstrings", docstring_action, "run_docstrings"),
        ("tests", test_action, "run_tests"),
    ],
)
def test_webhook_ack_latency_benchmark_before_vs_after(
    monkeypatch, verb, module, attr,
):
    """Benchmark comparing inline mutating action execution (before) against
    the queued `POST /webhook/github` handler (after).

    Verifies that `receive_github_webhook` returns HTTP 200 with one enqueued
    `KIND_ACTION` job and one `grugcmd:{comment_id}` claim without waiting on
    the simulated LLM/commit duration.
    """
    import dispatcher
    import interactive
    import main as webhook_main

    simulated_llm_and_commit_s = 0.15

    def slow_mutating_work(**_kwargs):
        time.sleep(simulated_llm_and_commit_s)
        return {"status": "dispatched", "verb": verb}

    # "Before" baseline: inline execution blocks the caller for the full LLM + commit time.
    t0_before = time.perf_counter()
    slow_mutating_work()
    before_elapsed = time.perf_counter() - t0_before
    assert before_elapsed >= simulated_llm_and_commit_s * 0.9

    # "After": POST /webhook/github dispatches to interactive.run_command -> enqueue_action.
    monkeypatch.setattr(webhook_main, "get_webhook_secret", lambda: _WEBHOOK_SECRET)
    monkeypatch.setattr(module, attr, slow_mutating_work)

    enqueued: list[dict] = []
    claimed: list[str] = []

    class _FakeSqs:
        def send_message(self, **kwargs):
            enqueued.append(kwargs)

    monkeypatch.setattr(rerun, "_sqs", _FakeSqs())
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "https://sqs.example/grug-rerun-jobs.fifo")
    monkeypatch.setattr(
        interactive, "_react", lambda *_a, **_k: True,
    )
    monkeypatch.setattr(
        dispatcher, "dispatch",
        lambda _event, payload, *, delivery_id="": interactive.run_command(
            verb,
            "",
            install_id=int(payload["installation"]["id"]),
            owner="myorg",
            repo="myrepo",
            pr_number=int(payload["issue"]["number"]),
            comment_id=int(payload["comment"]["id"]),
            token_fn=lambda fn: fn("tok"),
            claim=lambda key: claimed.append(key) or True,
            head_sha=_HEAD,
            acknowledge=True,
        ),
    )

    payload = {
        "action": "created",
        "installation": {"id": 11},
        "repository": {"full_name": "myorg/myrepo"},
        "issue": {"number": 7, "pull_request": {"url": "https://api.github.com/repos/myorg/myrepo/pulls/7"}},
        "comment": {"id": 777, "body": f"/grug {verb}"},
    }
    raw_body = json.dumps(payload).encode("utf-8")

    client = TestClient(webhook_main.app)
    # Time the handler, not Python's collector: with the whole suite loaded, one
    # full collection takes longer than the budget, and an unrelated new test
    # module can move an automatic one into this window (#2307).
    gc.disable()
    try:
        t0_after = time.perf_counter()
        resp = client.post(
            "/webhook/github",
            content=raw_body,
            headers={
                "X-GitHub-Event": "issue_comment",
                "X-GitHub-Delivery": f"bench-{verb}-1",
                "X-Hub-Signature-256": _sign(raw_body),
            },
        )
        after_elapsed = time.perf_counter() - t0_after
    finally:
        gc.enable()

    assert resp.status_code == 200
    assert resp.json() == {
        "delivery_id": f"bench-{verb}-1",
        "status": "dispatched",
        "verb": verb,
    }
    assert len(enqueued) == 1
    assert json.loads(enqueued[0]["MessageBody"])["kind"] == rq.KIND_ACTION
    assert claimed == ["grugcmd:777"]
    # Queued webhook ACK must be dramatically faster than the inline LLM/commit duration.
    assert after_elapsed < before_elapsed * 0.5


def test_run_tests_defaults_to_commit_token_apply_while_keeping_reads_on_review_token(
    monkeypatch,
):
    """When `apply_commit` is omitted, `test_action.run_tests` must default to
    `autofix.commit_apply(install_id)` (`TokenPurpose.COMMIT`) for the branch
    write while keeping PR head, diff, file reads, and reply posts on the
    caller's review `token_fn` (docs/app-permissions.md commit purpose)."""
    import github_app_auth as gh

    diff = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n"
        "--- a/pkg/mod.py\n"
        "+++ b/pkg/mod.py\n"
        "@@ -1,2 +1,5 @@\n"
        " def old():\n"
        "     return 1\n"
        "+\n"
        "+def fresh(value):\n"
        "+    return value\n"
    )
    source = "def old():\n    return 1\n\ndef fresh(value):\n    return value\n"

    review_tokens: list[str] = []
    commit_token_requests: list[tuple[int, str]] = []
    commit_tokens_used: list[str] = []
    replies: list[str] = []

    def review_token_fn(fn):
        return fn("review-tok")

    def fake_with_install_token_retry(install_id, fn, purpose=gh.TokenPurpose.REVIEW):
        commit_token_requests.append((install_id, gh.TokenPurpose(purpose).value))
        return fn("commit-tok")

    def fake_do_commit(token, owner, repo, head_sha, changes, message, pr_number, _req):
        commit_tokens_used.append(token)
        assert (owner, repo, head_sha, pr_number) == ("o", "r", _HEAD, 7)
        assert "pkg/tests/test_mod.py" in changes
        return "new-head-sha"

    monkeypatch.setattr(gh, "with_install_token_retry", fake_with_install_token_retry)
    monkeypatch.setattr(autofix, "_do_commit", fake_do_commit)

    def fetch_pr_head(tok_fn, *_args):
        review_tokens.append(tok_fn(lambda t: t))
        return {"repo": {"full_name": "o/r"}}

    def fetch_diff(tok_fn, *_args):
        review_tokens.append(tok_fn(lambda t: t))
        return diff

    def fetch_file(tok_fn, _owner, _repo, path, _sha):
        review_tokens.append(tok_fn(lambda t: t))
        return source if path == "pkg/mod.py" else None

    def post_reply(body):
        review_tokens.append(review_token_fn(lambda t: t))
        replies.append(body)

    result = test_action.run_tests(
        install_id=42,
        owner="o",
        repo="r",
        pr_number=7,
        head_sha=_HEAD,
        token_fn=review_token_fn,
        fetch_pr_head=fetch_pr_head,
        fetch_diff=fetch_diff,
        fetch_file=fetch_file,
        generate=lambda *_: "def test_fresh():\n    assert fresh(2) == 2\n",
        post_reply=post_reply,
    )

    assert result["status"] == "dispatched"
    assert result["changed"] == ["pkg/tests/test_mod.py"]
    assert commit_token_requests == [(42, "commit")]
    assert commit_tokens_used == ["commit-tok"]
    assert review_tokens == ["review-tok"] * 5
    assert len(replies) == 1
    assert "`pkg/tests/test_mod.py`" in replies[0]

