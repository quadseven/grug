"""#528: interactive command actions - idempotency, routing, default-safe.

grug#1270: an Elder re-run is labelled `grug:reviewing` while it runs, and
is KEPT (deferred to the GitHub budget's reset) instead of dropped when the
budget is spent.

grug#1430: a command posted while a review is in flight is QUEUED behind it
(not refused), each command job carries its own comment identity, and a
failed enqueue is answered on the PR.
"""

from __future__ import annotations

import httpx
import interactive
import pytest
import review_label


def _tok(fn):
    return fn("tok")


_HEAD = "a" * 40


def _elder_state(monkeypatch, state: str = "absent") -> None:
    """Stub the Elder check state - the ground truth for "is a review
    running on this head?". "absent" is a head nobody reviewed yet."""
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: state)


def test_idempotent_per_comment(monkeypatch):
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=99, token_fn=_tok, enqueue=lambda **k: None,
        claim=lambda key: False,  # already handled
    )
    assert res["status"] == "no_op" and "already" in res["reason"]


class _FakeHttp:
    def __init__(self): self.calls = []
    def post(self, url, **kw): self.calls.append(("post", url, kw.get("json"))); return _R()
    def get(self, url, **kw): self.calls.append(("get", url)); return _R(text="diff --git ...")
    HTTPStatusError = Exception
    RequestError = Exception
    TimeoutException = Exception


class _R:
    def __init__(self, text=""): self.text = text
    def raise_for_status(self): pass


def test_improve_enqueues_code_reviewer_and_replies(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha=_HEAD,
    )
    assert res["persona"] == "code_reviewer" and res["status"] == "dispatched"
    assert enq[0]["persona"] == "code_reviewer" and enq[0]["repo"] == "o/r"
    assert any(c[0] == "post" for c in fake.calls)  # posted a reply


def test_test_gaps_enqueues_smasher(monkeypatch):
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    enq = []
    res = interactive.run_command(
        "test-gaps", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k),
    )
    assert enq[0]["persona"] == "smasher" and res["status"] == "dispatched"


def test_ask_empty_question_posts_usage(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    asks = []
    res = interactive.run_command(
        "ask", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: None, enqueue_ask=lambda **k: asks.append(k),
    )
    assert res["status"] == "no_op" and "empty" in res["reason"]
    assert asks == []  # no enqueue for an empty question
    assert any("Usage" in str(c[2]) for c in fake.calls if c[0] == "post")


def test_ask_enqueues_async_not_inline(monkeypatch):
    """#528 LORE: the LLM Q&A must NOT run inline in the webhook path - ask
    ENQUEUES to the consumer with the question + comment_id for dedup."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    asks = []
    res = interactive.run_command(
        "ask", "how many secrets?", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=77, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: None, enqueue_ask=lambda **k: asks.append(k),
    )
    assert res["status"] == "dispatched"
    assert asks[0]["question"] == "how many secrets?" and asks[0]["comment_id"] == 77
    # no inline reply posted (the consumer posts the answer async)
    assert not any(c[0] == "post" for c in fake.calls)


def test_enqueue_failure_not_claimed(monkeypatch):
    """#528 LORE: claim happens AFTER enqueue, so an enqueue crash leaves the
    comment un-claimed (a retry can re-attempt) instead of silently lost."""
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    _elder_state(monkeypatch)
    claimed = []
    def _boom(**k): raise RuntimeError("queue down")
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: claimed.append(k) or True,
        enqueue=_boom, head_sha=_HEAD,
    )
    assert res["status"] == "skip" and res["reason"] == "enqueue_failed"
    assert claimed == []  # NOT claimed on enqueue failure


# --- grug#1188: /grug resume and /grug review --------------------------------


def _wake(monkeypatch, verb, *, paused, resume_raises=False, claim_ok=True, enqueue=None):
    enq = []
    state = {"paused": paused, "resumed": 0}
    _elder_state(monkeypatch)

    def resume(**_k):
        if resume_raises:
            raise RuntimeError("db down")
        state["resumed"] += 1
        was = state["paused"]
        state["paused"] = False
        return was

    res = interactive.run_command(
        verb, "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=5, token_fn=_tok, claim=lambda k: claim_ok,
        enqueue=enqueue or (lambda **k: enq.append(k)),
        resume=resume, is_paused=lambda **_k: state["paused"],
        head_sha=_HEAD,
    )
    return res, enq, state


def test_resume_lifts_the_pause_and_enqueues_elder(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res, enq, state = _wake(monkeypatch, "resume", paused=True)
    assert res["status"] == "dispatched" and res["persona"] == "code_reviewer"
    assert res["paused"] == "false"
    assert enq == [{"install_id": 1, "repo": "o/r", "pr_number": 2, "persona": "code_reviewer", "comment_id": 5}]
    assert state == {"paused": False, "resumed": 1}
    replies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert len(replies) == 1 and "awake" in replies[0]


def test_resume_when_not_paused_still_reviews(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res, enq, _ = _wake(monkeypatch, "resume", paused=False)
    assert res["status"] == "dispatched" and len(enq) == 1
    replies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert "was not resting" in replies[0]


def test_review_enqueues_once_and_keeps_the_pause(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res, enq, state = _wake(monkeypatch, "review", paused=True)
    assert res["status"] == "dispatched" and res["paused"] == "true"
    assert len(enq) == 1 and enq[0]["persona"] == "code_reviewer"
    assert state["paused"] is True and state["resumed"] == 0
    replies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert "/grug resume" in replies[0]


@pytest.mark.parametrize("defer_until", [0.0, 1791218759.0], ids=["now", "budget-spent"])
@pytest.mark.parametrize("verb, forced", [("review", True), ("resume", False), ("improve", False)])
def test_only_review_queues_a_forced_job(monkeypatch, verb, forced, defer_until):
    """#2268: `/grug review` is the force request, queued now or kept for
    the budget's reset."""
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    monkeypatch.setattr(interactive, "_already_reviewed_answer", lambda **k: None)
    _elder_state(monkeypatch)
    enq = []
    interactive.run_command(
        verb, "", install_id=1, owner="o", repo="r", pr_number=2, comment_id=5,
        token_fn=_tok, claim=lambda k: True, enqueue=lambda **k: enq.append(k),
        resume=lambda **k: False, is_paused=lambda **k: False, head_sha=_HEAD,
        defer_until=defer_until, commented_at=1_700.0,
    )
    (job,) = enq
    assert job.get("forced", False) is forced and job["comment_id"] == 5
    assert job.get("queued_at") == (1_700.0 if forced else None)


@pytest.mark.parametrize("verb, named", [
    ("review", "/grug review"), ("resume", "/grug improve"), ("improve", "/grug improve")])
def test_a_refused_deferral_names_the_command_to_repeat(monkeypatch, verb, named):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)

    def _boom(**_k):
        raise RuntimeError("queue down")

    interactive.run_command(
        verb, "", install_id=1, owner="o", repo="r", pr_number=2, comment_id=5,
        token_fn=_tok, claim=lambda k: True, enqueue=_boom, head_sha=_HEAD,
        defer_until=1791218759.0,
    )
    (body,) = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert f"`{named}` again" in body


def test_resume_store_failure_still_reviews_and_says_so(monkeypatch, caplog):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res, enq, _ = _wake(monkeypatch, "resume", paused=True, resume_raises=True)
    assert res["status"] == "dispatched" and len(enq) == 1
    assert res["paused"] == "unknown"
    assert "interactive_resume_failed" in caplog.text
    replies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert "could not lift" in replies[0]


def test_wake_enqueue_failure_is_not_claimed_and_keeps_the_pause(monkeypatch):
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())

    def _boom(**_k):
        raise RuntimeError("queue down")

    res, _, state = _wake(monkeypatch, "resume", paused=True, enqueue=_boom)
    assert res["status"] == "skip" and res["reason"] == "enqueue_failed"
    assert state == {"paused": True, "resumed": 0}


def test_wake_already_handled_comment_is_a_no_op(monkeypatch):
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    res, _, state = _wake(monkeypatch, "resume", paused=True, claim_ok=False)
    assert res["status"] == "no_op" and "already" in res["reason"]
    assert state["resumed"] == 0


def test_learnings_list_posts_rows(monkeypatch):
    """`/grug learnings list` posts the remembered markings as a reply."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)

    def fake_list(repo):
        return [
            {"text": "no secrets in fixtures", "scope_path": "", "author": "a",
             "source_pr": 3, "usage_count": 2},
            {"text": "always add a test", "scope_path": "tests/*", "author": "b",
             "source_pr": 5, "usage_count": 0},
        ]

    calls = []
    monkeypatch.setattr(interactive, "_wake_learnings_list", lambda repo: fake_list(repo))

    res = interactive.run_command(
        "learnings", "list", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
    )
    assert res["status"] == "dispatched" and res["sub"] == "list"
    body = str([c[2] for c in fake.calls if c[0] == "post"][0])
    assert "no secrets in fixtures" in body and "tests/*" in body
    assert "used 2" in body and "used 0" in body


def test_learnings_delete_removes_and_replies(monkeypatch):
    """`/grug learnings delete <digest>` calls delete_learning and reports."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)

    deleted = []
    def fake_delete(repo, digest):
        deleted.append(digest); return True

    monkeypatch.setattr(interactive, "_wake_learnings_delete", lambda repo, d: fake_delete(repo, d))

    res = interactive.run_command(
        "learnings", "delete abc123", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
    )
    assert res["status"] == "dispatched" and res["sub"] == "delete"
    assert deleted == ["abc123"]
    body = str([c[2] for c in fake.calls if c[0] == "post"][0])
    assert "Forgot marking" in body


def test_learnings_delete_unknown_reports_none(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    monkeypatch.setattr(interactive, "_wake_learnings_delete", lambda repo, d: False)

    res = interactive.run_command(
        "learnings", "delete nope", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
    )
    assert res["status"] == "dispatched" and res["sub"] == "delete"
    body = str([c[2] for c in fake.calls if c[0] == "post"][0])
    assert "No such marking" in body


def test_learnings_empty_sub_posts_usage(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res = interactive.run_command(
        "learnings", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
    )
    assert res["status"] == "no_op" and "unknown" in res["reason"]
    assert any("Usage" in str(c[2]) for c in fake.calls if c[0] == "post")


def test_learnings_delete_missing_arg_posts_usage(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    res = interactive.run_command(
        "learnings", "delete", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
    )
    assert res["status"] == "no_op" and "missing" in res["reason"]
    assert any("Usage" in str(c[2]) for c in fake.calls if c[0] == "post")


# --- grug#1270: label the PR, never overlap, never drop -------------------


def test_improve_labels_the_pr_while_elder_re_reviews(
    monkeypatch, _mock_review_label_http,
):
    """The visible sign that Elder is re-reviewing this PR."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res["status"] == "dispatched" and enq
    attaches = [
        c for c in _mock_review_label_http.calls
        if c[0] == "post" and c[1].endswith("/issues/2/labels")
    ]
    assert len(attaches) == 1
    assert attaches[0][2] == {"labels": ["grug:reviewing"]}




def test_improve_still_runs_when_the_elder_check_concluded(monkeypatch):
    """A FINISHED review is exactly what `/grug improve` is for - only an
    in-flight one blocks the command."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "concluded")
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res["status"] == "dispatched" and len(enq) == 1




def test_improve_is_kept_not_dropped_when_the_github_budget_is_spent(monkeypatch):
    """grug#1270: a command the exhausted hourly budget refused goes back on
    the queue with a `not_before`, and says so. Dropping it silently is what
    made the 2026-10-18 burst look like it worked."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), defer_until=1791218759.0,
    )
    assert res["status"] == "deferred" and res["reason"] == "github_rate_limited"
    assert enq[0]["not_before"] == 1791218759.0
    assert enq[0]["persona"] == "code_reviewer"
    bodies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert any("budget" in str(b) for b in bodies)


def test_deferred_improve_is_answered_when_the_queue_refuses_it(monkeypatch):
    """A command that could not even be queued is ANSWERED, not dropped in
    silence: the reader is told to comment again. The claim was already
    taken (it comes first, so a redelivery cannot queue the same command
    twice), so the trace is the only way back to it."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    claimed = []

    def _boom(**_k):
        raise RuntimeError("queue down")

    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: claimed.append(k) or True,
        enqueue=_boom, defer_until=1791218759.0,
    )
    assert res["status"] == "skip" and res["reason"] == "defer_enqueue_failed"
    assert claimed == ["grugcmd:1"]
    bodies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert any("comment" in str(b).lower() for b in bodies)


def test_a_redelivered_deferred_command_is_queued_only_once(monkeypatch):
    """grug#1270: a deferred job that sits on the queue WILL run later, so a
    redelivered comment must not queue the same command a second time - two
    Elder reviews of one head is the overlap this ticket exists to stop."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: False,
        enqueue=lambda **k: enq.append(k), defer_until=1791218759.0,
    )
    assert res["status"] == "no_op" and res["reason"] == "comment already handled"
    assert enq == []


def test_the_reviewing_label_is_not_marked_for_an_already_handled_comment(
    monkeypatch, _mock_review_label_http,
):
    """A comment that was already handled must not leave a
    `grug:reviewing` label behind for a review this delivery did not
    start - the sign would outlive its review (grug#1270)."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: False,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res["status"] == "no_op" and res["reason"] == "comment already handled"
    assert enq
    assert not [
        c for c in _mock_review_label_http.calls
        if c[0] == "post" and c[1].endswith("/issues/2/labels")
    ]






def test_improve_without_a_head_is_not_queued(monkeypatch):
    """An empty head is not "Elder is not reviewing": it is a head nobody
    knows, so a review must not be queued on nothing (grug#1270)."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="",
    )
    assert res["status"] == "no_op" and res["reason"] == "already_reviewing"
    assert enq == []


# --- grug#1430: comment-triggered runs are queued, never dropped -------------


def test_improve_while_elder_runs_is_queued_behind_the_review(monkeypatch):
    """A review in flight no longer refuses the command: the job is queued
    with its own identity and the reply says it waits behind the review."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch, "running")
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=41, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="abc12345" + "0" * 32,
    )
    assert res["status"] == "queued" and res["reason"] == "queued_behind_review"
    assert enq == [{"install_id": 1, "repo": "o/r", "pr_number": 2,
                    "persona": "code_reviewer", "comment_id": 41}]
    reactions = [c[2]["content"] for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert len(reactions) == 1
    assert reactions[0] == "eyes"
    # No reply comment posted
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert reply_comments == []


def test_resume_while_elder_runs_is_queued_and_lifts_the_pause(monkeypatch):
    """/grug resume queues behind a review in flight too, and the pause is
    still lifted once the job is queued."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch, "running")
    enq, resumed = [], []
    res = interactive.run_command(
        "resume", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=42, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="abc12345" + "0" * 32,
        resume=lambda **k: resumed.append(k) or True,
        is_paused=lambda **k: False,
    )
    assert res["status"] == "queued" and res["paused"] == "false"
    assert enq and enq[0]["comment_id"] == 42
    assert resumed
    bodies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert "queued" in bodies[0]


def test_an_unreadable_check_state_still_queues_the_command(monkeypatch):
    """An unreadable check-run listing is not a reason to drop the command:
    it is queued, and the consumer decides at run time whether a review is
    in flight. The reply does not claim a review that may not be running."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch, "unknown")
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=43, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res["status"] == "queued" and len(enq) == 1
    reactions = [c[2]["content"] for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert len(reactions) == 1
    assert reactions[0] == "eyes"
    # No reply comment posted
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert reply_comments == []


def test_every_command_job_carries_its_own_comment_identity(monkeypatch):
    """Two different comments enqueue two jobs that differ by comment id, so
    the queue's dedup id differs and neither is collapsed."""
    monkeypatch.setattr(interactive, "httpx", _FakeHttp())
    _elder_state(monkeypatch, "concluded")
    enq = []
    for cid in (7, 8):
        interactive.run_command(
            "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
            comment_id=cid, token_fn=_tok, claim=lambda k: True,
            enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
        )
    assert [e["comment_id"] for e in enq] == [7, 8]


def test_a_queued_command_is_not_claimed_twice(monkeypatch):
    """A redelivered comment that was already queued answers nothing more."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch, "running")
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=44, token_fn=_tok, claim=lambda k: False,
        enqueue=lambda **k: None, head_sha="a" * 40,
    )
    assert res["status"] == "no_op" and res["reason"] == "comment already handled"
    assert not [c for c in fake.calls if c[0] == "post"]


def test_improve_enqueue_failure_is_answered(monkeypatch):
    """An enqueue that fails is answered with "comment again" instead of
    returning silently, and the comment stays unclaimed."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    claimed = []

    def _boom(**_k):
        raise RuntimeError("queue down")

    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=45, token_fn=_tok, claim=lambda k: claimed.append(k) or True,
        enqueue=_boom, head_sha=_HEAD,
    )
    assert res["status"] == "skip" and res["reason"] == "enqueue_failed"
    assert claimed == []
    bodies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert bodies == ["Grug could not queue this command. Comment `/grug improve` again."]


def test_review_and_test_gaps_enqueue_failures_are_answered(monkeypatch):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)

    def _boom(**_k):
        raise RuntimeError("queue down")

    for verb in ("review", "test-gaps"):
        res = interactive.run_command(
            verb, "", install_id=1, owner="o", repo="r", pr_number=2,
            comment_id=46, token_fn=_tok, claim=lambda k: True,
            enqueue=_boom, head_sha=_HEAD,
            resume=lambda **k: False, is_paused=lambda **k: False,
        )
        assert res["reason"] == "enqueue_failed"
    bodies = [c[2]["body"] for c in fake.calls if c[0] == "post"]
    assert any("/grug review` again" in b for b in bodies)
    assert any("/grug test-gaps` again" in b for b in bodies)


def test_a_headless_command_answer_failure_leaves_it_unclaimed(monkeypatch):
    """With no head there is nothing to queue against; the command is
    answered, and a reply that did not land leaves it unclaimed."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    claimed = []

    def _boom(*_a, **_k):
        raise fake.HTTPStatusError("github is down")

    monkeypatch.setattr(interactive, "_post_reply", _boom)
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: claimed.append(k) or True,
        enqueue=lambda **k: None, head_sha="",
    )
    assert res["status"] == "skip" and res["reason"] == "reply_failed"
    assert claimed == []


# --- grug#1433: acknowledge accepted commands with a reaction -------------


def test_improve_accepted_posts_reaction_not_comment(monkeypatch, _mock_review_label_http):
    """An accepted /grug improve adds a reaction to the command comment and
    the grug:reviewing label, and posts no reply comment."""
    fake = _FakeHttp()
    monkeypatch.setattr(interactive, "httpx", fake)
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "concluded")
    enq = []
    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=101, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res["status"] == "dispatched"
    assert enq[0]["persona"] == "code_reviewer"
    # Reaction posted to the command comment
    reactions = [c for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert len(reactions) == 1
    assert reactions[0][2] == {"content": "eyes"}
    assert reactions[0][1] == "https://api.github.com/repos/o/r/issues/comments/101/reactions"
    # No reply comment posted
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert reply_comments == []
    # grug:reviewing label added
    attaches = [
        c for c in _mock_review_label_http.calls
        if c[0] == "post" and c[1].endswith("/issues/2/labels")
    ]
    assert len(attaches) == 1
    assert attaches[0][2] == {"labels": ["grug:reviewing"]}


def test_test_gaps_accepted_posts_reaction_not_comment(monkeypatch):
    """An accepted /grug test-gaps adds a reaction to the command comment and
    posts no reply comment."""
    fake = _FakeHttp()
    monkeypatch.setattr(interactive, "httpx", fake)
    enq = []
    res = interactive.run_command(
        "test-gaps", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=102, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k),
    )
    assert res["status"] == "dispatched"
    assert enq[0]["persona"] == "smasher"
    # grug#1620: the job carries the command comment, so the consumer can
    # swap these eyes for the outcome.
    assert enq[0]["comment_id"] == 102
    reactions = [c for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert len(reactions) == 1
    assert reactions[0][2] == {"content": "eyes"}
    assert reactions[0][1] == "https://api.github.com/repos/o/r/issues/comments/102/reactions"
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert reply_comments == []


def _accept_with_reaction_raising(monkeypatch, error):
    """Run an accepted command whose acknowledgement reaction raises."""
    fake = _FakeHttp()
    fake.HTTPStatusError = httpx.HTTPStatusError
    fake.RequestError = httpx.RequestError
    monkeypatch.setattr(interactive, "httpx", fake)

    def _refuse(*_a):
        raise error

    monkeypatch.setattr(interactive, "_post_reaction", _refuse)
    return interactive.run_command(
        "test-gaps", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=105, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: None,
    )


def test_refused_ack_reaction_does_not_fail_the_accepted_command(monkeypatch):
    """A reaction GitHub refuses leaves the queued command dispatched."""
    res = _accept_with_reaction_raising(monkeypatch, httpx.ConnectError("down"))
    assert res["status"] == "dispatched"


def test_ack_reaction_bug_is_not_masked_as_a_github_refusal(monkeypatch):
    """A fault that is not a GitHub failure surfaces instead of being logged
    as a cosmetic refusal."""
    with pytest.raises(TypeError):
        _accept_with_reaction_raising(monkeypatch, TypeError("bad call"))


def test_improve_enqueue_failure_still_posts_reply_comment(monkeypatch):
    """A command that fails to enqueue still posts one reply comment naming why."""
    fake = _FakeHttp()
    monkeypatch.setattr(interactive, "httpx", fake)
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "concluded")
    claimed = []

    def _boom(**_k):
        raise RuntimeError("queue down")

    res = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=103, token_fn=_tok, claim=lambda k: claimed.append(k) or True,
        enqueue=_boom, head_sha="a" * 40,
    )
    assert res["status"] == "skip" and res["reason"] == "enqueue_failed"
    assert claimed == []
    # Reply comment posted with the failure reason
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert len(reply_comments) == 1
    assert "Grug could not queue this command" in reply_comments[0][2]["body"]
    assert "Comment `/grug improve` again" in reply_comments[0][2]["body"]
    # No reaction posted
    reactions = [c for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert reactions == []


def test_duplicate_command_no_second_reaction_no_comment(monkeypatch):
    """A duplicate delivery of the same command adds no second reaction and no comment."""
    fake = _FakeHttp()
    monkeypatch.setattr(interactive, "httpx", fake)
    monkeypatch.setattr(review_label, "elder_check_state", lambda **k: "concluded")
    enq = []
    # First delivery
    res1 = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=104, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res1["status"] == "dispatched"
    # Second delivery (same comment_id) - claim returns False
    res2 = interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=104, token_fn=_tok, claim=lambda k: False,
        enqueue=lambda **k: enq.append(k), head_sha="a" * 40,
    )
    assert res2["status"] == "no_op" and res2["reason"] == "comment already handled"
    # Only one reaction total (from first delivery)
    reactions = [c for c in fake.calls if c[0] == "post" and "/reactions" in c[1]]
    assert len(reactions) == 1
    # No reply comments at all
    reply_comments = [c for c in fake.calls if c[0] == "post" and "/comments" in c[1] and "/reactions" not in c[1]]
    assert reply_comments == []


# --- /grug fix (epic #1311, v1 autofix) -------------------------------------


@pytest.mark.parametrize("verb", ["fix", "docstrings", "tests"])
def test_mutating_command_enqueues_claims_and_reacts_eyes(monkeypatch, verb):
    """Mutating slash commands enqueue on the rerun queue first, claim
    `grugcmd:{comment_id}` after enqueue succeeds, add an `eyes` reaction
    when `acknowledge=True`, and return `dispatched` without running inline."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    events: list[tuple[str, object]] = []

    def fake_enqueue_action(**kwargs):
        events.append(("enqueue", kwargs))

    def fake_claim(key):
        events.append(("claim", key))
        return True

    res = interactive.run_command(
        verb, "", install_id=3, owner="o", repo="r", pr_number=9,
        comment_id=11, token_fn=_tok, enqueue_action=fake_enqueue_action,
        claim=fake_claim, head_sha="a" * 40, acknowledge=True,
    )
    assert res == {"status": "dispatched", "verb": verb}
    assert events == [
        ("enqueue", {
            "verb": verb, "install_id": 3, "repo": "o/r", "pr_number": 9,
            "comment_id": 11, "head_sha": "a" * 40,
        }),
        ("claim", "grugcmd:11"),
    ]
    reaction_posts = [
        c for c in fake.calls
        if c[0] == "post" and "/issues/comments/11/reactions" in c[1]
    ]
    assert len(reaction_posts) == 1
    assert reaction_posts[0][2] == {"content": "eyes"}


@pytest.mark.parametrize("verb", ["fix", "docstrings", "tests"])
def test_mutating_command_skips_eyes_when_acknowledge_false(monkeypatch, verb):
    """Label-triggered or non-acknowledged invocations do not post an eyes
    reaction."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    enqueued = []
    res = interactive.run_command(
        verb, "", install_id=3, owner="o", repo="r", pr_number=9,
        comment_id=11, token_fn=_tok,
        enqueue_action=lambda **kw: enqueued.append(kw),
        claim=lambda key: True, head_sha="a" * 40, acknowledge=False,
    )
    assert res == {"status": "dispatched", "verb": verb}
    assert len(enqueued) == 1
    assert fake.calls == []


@pytest.mark.parametrize("verb", ["fix", "docstrings", "tests"])
def test_mutating_command_already_claimed_returns_no_op_without_eyes(monkeypatch, verb):
    """A redelivered mutating command whose claim fails returns no_op and
    does not post a reaction."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    claimed = []
    res = interactive.run_command(
        verb, "", install_id=3, owner="o", repo="r", pr_number=9,
        comment_id=11, token_fn=_tok,
        enqueue_action=lambda **kw: None,
        claim=lambda key: claimed.append(key) or False,
        head_sha="a" * 40,
    )
    assert res == {
        "status": "no_op", "reason": "comment already handled", "verb": verb,
    }
    assert claimed == ["grugcmd:11"]
    assert fake.calls == []


def test_fix_is_not_an_elder_rerun_verb():
    """fix must not be in ELDER_RERUN_VERBS - it is not budget-deferred."""
    from grug_commands import ELDER_RERUN_VERBS
    assert "fix" not in ELDER_RERUN_VERBS


@pytest.mark.parametrize("verb", ["fix", "docstrings", "tests"])
def test_mutating_command_enqueue_failure_unclaimed_and_answers_retry(monkeypatch, verb):
    """When SQS enqueue fails, the webhook leaves `grugcmd:{comment_id}`
    unclaimed, posts the `_answer_enqueue_failed` retry reply, returns skip,
    and never falls back to synchronous inline execution."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    import autofix
    import docstring_action
    import test_action

    def must_not_run(**_k):
        raise AssertionError("mutating action must never run inline")

    monkeypatch.setattr(autofix, "run_fix", must_not_run)
    monkeypatch.setattr(docstring_action, "run_docstrings", must_not_run)
    monkeypatch.setattr(test_action, "run_tests", must_not_run)

    claimed = []

    def boom(**_k):
        raise RuntimeError("sqs unavailable")

    res = interactive.run_command(
        verb, "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=5, token_fn=_tok, enqueue_action=boom,
        claim=lambda k: claimed.append(k) or True, head_sha="a" * 40,
    )
    assert res == {"status": "skip", "reason": "enqueue_failed", "verb": verb}
    assert claimed == []
    replies = [c for c in fake.calls if c[0] == "post" and "/issues/2/comments" in c[1]]
    assert len(replies) == 1
    assert f"/grug {verb}" in replies[0][2]["body"]


@pytest.mark.parametrize("verb", ["fix", "docstrings", "tests"])
def test_mutating_commands_never_execute_inline(monkeypatch, verb):
    """Regression guard: `run_command` must never invoke `autofix.run_fix`,
    `docstring_action.run_docstrings`, or `test_action.run_tests` inline."""
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    import autofix
    import docstring_action
    import test_action

    def fail_inline(**_k):
        raise AssertionError(f"{verb} executed inline on webhook thread")

    monkeypatch.setattr(autofix, "run_fix", fail_inline)
    monkeypatch.setattr(docstring_action, "run_docstrings", fail_inline)
    monkeypatch.setattr(test_action, "run_tests", fail_inline)

    enqueued = []
    res = interactive.run_command(
        verb, "", install_id=3, owner="o", repo="r", pr_number=9,
        comment_id=11, token_fn=_tok,
        enqueue_action=lambda **kw: enqueued.append(kw),
        claim=lambda key: True, head_sha="a" * 40,
    )
    assert res == {"status": "dispatched", "verb": verb}
    assert len(enqueued) == 1
    assert enqueued[0]["verb"] == verb



# --- #2268: an idle-head `/grug improve` on an unchanged head ---------------

@pytest.fixture
def _preenqueue(monkeypatch):
    """Stand in for rerun's pre-enqueue check, which reads GitHub. Each test
    sets `fn` to the answer it needs; `calls` records every call."""
    import sys
    import types

    seam = {"fn": lambda **k: None, "calls": []}

    def _check(**k):
        seam["calls"].append(k)
        return seam["fn"](**k)

    fake = types.ModuleType("rerun")
    fake.already_reviewed_before_enqueue = _check
    fake.enqueue_rerun = lambda **k: None
    monkeypatch.setitem(sys.modules, "rerun", fake)
    return seam


def _improve(enq):
    return interactive.run_command(
        "improve", "", install_id=1, owner="o", repo="r", pr_number=2,
        comment_id=1, token_fn=_tok, claim=lambda k: True,
        enqueue=lambda **k: enq.append(k), head_sha=_HEAD,
    )


def test_improve_on_an_unchanged_head_is_answered_without_a_queue_job(monkeypatch, _preenqueue):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    _preenqueue["fn"] = lambda **k: {"persona": "code_reviewer", "result": "pass", "already_reviewed": True}
    enq = []
    res = _improve(enq)
    assert enq == []
    assert res["status"] == "no_op" and res["reason"] == "already_reviewed"
    assert any("+1" in str(c) for c in fake.calls)


def test_improve_on_a_changed_head_still_queues(monkeypatch, _preenqueue):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)
    enq = []
    res = _improve(enq)
    assert len(enq) == 1 and enq[0]["persona"] == "code_reviewer"
    assert res["status"] == "dispatched"
    assert _preenqueue["calls"][0]["head_sha"] == _HEAD


def test_a_raising_preenqueue_check_queues_the_command(monkeypatch, _preenqueue):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch)

    def _boom(**k):
        raise RuntimeError("github read failed")

    _preenqueue["fn"] = _boom
    enq = []
    res = _improve(enq)
    assert len(enq) == 1 and res["status"] == "dispatched"


def test_a_head_with_an_elder_review_in_flight_is_not_pre_checked(monkeypatch, _preenqueue):
    fake = _FakeHttp(); monkeypatch.setattr(interactive, "httpx", fake)
    _elder_state(monkeypatch, "running")
    enq = []
    _improve(enq)
    assert _preenqueue["calls"] == []
    assert len(enq) == 1
