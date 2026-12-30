"""A review that hangs, from the queue message to the restart (#1939).

The consumer's own `main()` takes a review message, and the real review path
runs down to the model call. That call never comes back and does not look at
the cancellation. Only the edges are faked: the queue, the clock, GitHub's
answers, the claim store, the diff and the model.
"""

from __future__ import annotations

import logging
import threading
import types
from dataclasses import replace

import httpx
import pytest

import consumer
import github_app_auth
import rerun
import rerun_queue
from adapters import install_store
from personas.code_reviewer import dispatch

_REPO = "example-org/example-repo"
_LIMIT_S = 100.0
_START = 1000.0


class _HungReview:
    """One review message, a model that never answers, and a clock that the
    watchdog's own loop moves on."""

    def __init__(self) -> None:
        self.now = _START
        # One entry per look of the watchdog: just under and just at 90%, one
        # look more to show the line comes once, the limit, then past the grace.
        self.steps = iter([89.0, 90.0, 95.0, _LIMIT_S, _LIMIT_S + 181.0])
        self.model_asked = threading.Event()
        self.unblock = threading.Event()
        self.sent = False
        self.cancel_seen_at_limit = False
        self.cancel: threading.Event | None = None
        self.closed: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.returned: list[tuple[str, int]] = []
        self.released: list[int] = []

    def receive(self, **_):
        if self.sent:
            consumer._stop.wait(0.01)
            return {}
        self.sent = True
        body = rerun_queue.encode_review(
            install_id=11, repo=_REPO, pr_number=7, requested_head_sha="head-7",
            requested_snapshot_id="snapshot-7", settle_seconds=0,
        ).body
        return {"Messages": [{
            "MessageId": "message-7", "ReceiptHandle": "receipt-7", "Body": body,
            "Attributes": {"ApproximateReceiveCount": "1"},
        }]}

    def review_diff(self, _evidence, *, cancel_event, **_):
        self.cancel = cancel_event
        self.model_asked.set()
        self.unblock.wait(20)
        raise RuntimeError("the test let the hung call go")

    def look(self) -> None:
        """Runs at the end of each look of the watchdog."""
        assert self.model_asked.wait(10), "the review never reached the model"
        if self.now == _START + _LIMIT_S:
            assert self.cancel is not None
            self.cancel_seen_at_limit = self.cancel.wait(5)
        self.now = _START + next(self.steps)

    def github_get(self, url, **_):
        request = httpx.Request("GET", url)
        if url.endswith("/check-runs"):
            return httpx.Response(200, request=request, json={"check_runs": [{
                "id": 70, "name": "Grug - Elder", "status": "in_progress",
                "conclusion": None, "head_sha": "head-7",
                "external_id": f"grug-cr-pending:{_REPO}#7:head-7",
                "app": {"slug": "grug-tribe"},
            }]})
        return httpx.Response(404, request=request)

    def github_patch(self, url, *, json, **_):
        self.closed.append((url, json))
        return httpx.Response(200, request=httpx.Request("PATCH", url), json={})


@pytest.fixture
def hung(monkeypatch):
    scenario = _HungReview()
    monkeypatch.setattr(consumer, "_stop", threading.Event())
    spec = replace(consumer._specs()[0], workers=1)
    workers = consumer._consumer_threads([spec])
    monkeypatch.setattr(consumer, "_specs", lambda: [spec])
    monkeypatch.setattr(consumer, "_consumer_threads", lambda _: workers)
    monkeypatch.setenv(spec.url_env, "https://queue.example.com/reviews")
    monkeypatch.setenv("GRUG_REVIEW_JOB_TIMEOUT_S", str(_LIMIT_S))
    monkeypatch.setattr(consumer, "time", types.SimpleNamespace(monotonic=lambda: scenario.now))
    for name in ("_warm_trace_writer", "_startup_check", "_telemetry_loop", "_label_sweep_loop"):
        monkeypatch.setattr(consumer, name, lambda: None)
    monkeypatch.setattr(consumer, "_queue_arn", lambda _: "arn")
    monkeypatch.setattr(consumer, "_is_final_attempt", lambda *_: False)
    monkeypatch.setattr(consumer._sqs, "receive_message", scenario.receive)
    monkeypatch.setattr(
        consumer._sqs, "delete_message", lambda **kw: scenario.deleted.append(kw["ReceiptHandle"]),
    )
    monkeypatch.setattr(
        consumer._sqs_cleanup, "change_message_visibility",
        lambda **kw: scenario.returned.append((kw["ReceiptHandle"], kw["VisibilityTimeout"])),
    )
    monkeypatch.setattr(consumer.signal, "signal", lambda *_: None)
    wait = consumer._stop.wait
    monkeypatch.setattr(consumer._stop, "wait", lambda timeout: wait(0 if timeout == 5.0 else timeout))
    monkeypatch.setattr(consumer, "_flush_traces", scenario.look)

    def exit_process(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr(consumer, "_hard_exit", exit_process)

    def fetch_pr(_install, _owner, _repo, number):
        return {
            "number": number, "state": "open", "head": {"sha": f"head-{number}"},
            "base": {"sha": "base", "repo": {"id": 22}},
        }

    monkeypatch.setattr(rerun, "_fetch_current_pr", fetch_pr)
    monkeypatch.setattr(rerun, "_fetch_pr_if_changed", lambda *a: (fetch_pr(*a[:4]), ""))
    monkeypatch.setattr(rerun, "get_repo_config", lambda *_: {})
    monkeypatch.setattr(rerun, "elder_blocking_for", lambda *_: True)
    monkeypatch.setattr(github_app_auth, "_app_id", lambda: "1")
    monkeypatch.setattr(github_app_auth, "get_install_token", lambda *a, **kw: "test")
    monkeypatch.setattr(install_store, "acquire_review_claim", lambda **_: "acquired")
    monkeypatch.setattr(
        install_store, "release_review_claim",
        lambda **kw: scenario.released.append(kw["pr_number"]) or True,
    )
    monkeypatch.setattr(dispatch.carry_forward, "list_threads", lambda *a, **kw: [])
    monkeypatch.setattr(
        dispatch, "_fetch_current_review_snapshot", lambda *a: ("", f"head-{a[3]}", "open", False),
    )
    monkeypatch.setattr(dispatch, "fetch_pr_diff", lambda *a, **kw: (
        "diff --git a/src/code.py b/src/code.py\n--- a/src/code.py\n"
        "+++ b/src/code.py\n@@ -1 +1 @@\n-old\n+new\n"
    ))
    monkeypatch.setattr(dispatch, "review_diff", scenario.review_diff)
    monkeypatch.setattr(httpx, "get", scenario.github_get)
    monkeypatch.setattr(httpx, "patch", scenario.github_patch)
    monkeypatch.setattr(
        httpx, "post", lambda url, **_: httpx.Response(404, request=httpx.Request("POST", url)),
    )
    yield scenario
    consumer._stop.set()
    scenario.unblock.set()
    for worker in workers:
        worker.join(timeout=5)


_STEPS = (
    "consumer_review_deadline_near",
    "consumer_review_deadline_exceeded",
    "consumer_stuck_worker_restarting",
)


class _Said(logging.Handler):
    """The watchdog's lines. `main()` replaces the root handlers, so this one
    sits on the consumer's own logger."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() in _STEPS:
            self.lines.append(record)


@pytest.fixture
def said():
    root, handler = logging.getLogger(), _Said()
    saved = list(root.handlers), root.level
    consumer.log.addHandler(handler)
    yield handler.lines
    consumer.log.removeHandler(handler)
    root.handlers, root.level = saved


def test_a_hung_review_is_named_cancelled_closed_and_handed_back(hung, said):
    with pytest.raises(SystemExit) as stopped:
        consumer.main()

    assert [line.getMessage() for line in said] == list(_STEPS)
    near = said[0]
    assert (near.repo, near.pr, near.age_s, near.deadline_s) == (_REPO, 7, 90.0, _LIMIT_S)

    assert hung.cancel_seen_at_limit
    assert stopped.value.code == 1
    [(url, check)] = hung.closed
    assert url.endswith(f"/repos/{_REPO}/check-runs/70")
    assert (check["status"], check["conclusion"]) == ("completed", "failure")
    assert check["output"]["title"] == "Elder review timed out"
    assert hung.deleted == []
    assert hung.released == [7]
    # Leased when the review began, then given back for another worker.
    assert hung.returned == [
        ("receipt-7", consumer._REVIEW_VISIBILITY_TIMEOUT_S),
        ("receipt-7", consumer._STUCK_JOB_REDELIVERY_BACKOFF_S),
    ]
