"""grug#1275: a Grug restart neither loses nor doubles an Elder review.

Box 4: replaying an interrupted review is idempotent. A consumer killed
after Elder published (a rollout's SIGTERM, a crash before the claim
settled or the message was deleted) hands the same SQS message back, and
the redelivery must not post a second review body or a second check
conclusion on the head.

Box 5: the whole recovery flow, end to end through the real modules: an
Elder check left `in_progress` past the review deadline is found by the
reconciler, re-queued on the durable lane, consumed, and concluded with no
`/grug improve` comment.

GitHub, SQS and the claim store are in-memory fakes; the modules under
test (`rerun`, `check_run_reconciler`, `elder_review`'s claim lease) run
for real.
"""
from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import check_run_reconciler as reconciler
import dispatcher
import pytest
import rerun
import rerun_queue
from personas import registry
from personas.code_reviewer.degraded_gate import lead_with_degraded_line
from personas.registry import PersonaSpec

OWNER, REPO, PR = "myorg", "myrepo", 7
HEAD = "head-sha-1"
ELDER = "Grug - Elder"
REVIEW_TAG = "<!-- grug:review persona=elder -->"


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class FakeClock:
    """One clock for GitHub timestamps and SQS receive times."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)

    def tick(self, seconds: float = 1.0) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now


class FakeGitHub:
    """The slice of GitHub a review touches: check runs and review bodies."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.check_runs: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.comments: list[str] = []
        self.title = "Improve review depth"
        self.body = "Closes #6."

    def pr(self) -> dict[str, Any]:
        return {
            "number": PR,
            "title": self.title,
            "body": self.body,
            "state": "open",
            "draft": False,
            "user": {"login": "author"},
            "head": {"sha": HEAD},
            "base": {"sha": "base-sha", "repo": {"id": 222}},
        }

    # check-runs -----------------------------------------------------------
    def post_check_run(self, _token, _owner, _repo, result, external_id=None):
        stamp = _iso(self.clock.tick())
        run = {
            "id": len(self.check_runs) + 1,
            "app": {"slug": "grug-tribe"},
            "name": result.name,
            "head_sha": result.head_sha,
            "status": result.status,
            "conclusion": result.conclusion,
            "external_id": external_id or "",
            "output": {"title": result.title, "summary": result.summary},
            "started_at": stamp,
            "completed_at": stamp if result.status == "completed" else None,
        }
        self.check_runs.append(run)
        return run

    def patch_check_run(self, _token, _owner, _repo, run_id, result):
        run = next(r for r in self.check_runs if r["id"] == run_id)
        run.update(
            status=result.status,
            conclusion=result.conclusion,
            output={"title": result.title, "summary": result.summary},
            completed_at=_iso(self.clock.tick()),
        )

    def list_check_runs_for_ref(self, _token, _owner, _repo, ref):
        """`filter=latest`: the newest run per name on the ref."""
        latest: dict[str, dict[str, Any]] = {}
        for run in self.check_runs:
            if run["head_sha"] == ref:
                latest[run["name"]] = run
        return list(latest.values())

    def elder_conclusions(self) -> list[dict[str, Any]]:
        """Completed Elder runs a review (not the sweep) concluded."""
        return [
            r for r in self.check_runs
            if r["name"] == ELDER and r["status"] == "completed"
            and r["output"]["title"] != "Grug lost track of this review"
        ]

    # reviews --------------------------------------------------------------
    def post_review(
        self, state: str = "COMMENTED", *, login: str = "grug-tribe[bot]",
    ) -> dict[str, Any]:
        review = {
            "id": 900 + len(self.reviews),
            "user": {"login": login},
            "commit_id": HEAD,
            "state": state,
            "body": f"**Grug Elder** gaze upon your PR\n\n{REVIEW_TAG}",
            "submitted_at": _iso(self.clock.tick()),
            "html_url": f"https://github.example/pr/{PR}#review",
        }
        self.reviews.append(review)
        return review

    def list_reviews(self, _token, _owner, _repo, *, pull_number):
        assert pull_number == PR
        return list(self.reviews)


class FakeClaims:
    """The snapshot-claim store: acquired, completed, released."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {}
        self.fail_next_complete: BaseException | None = None

    @staticmethod
    def _key(kw: dict[str, Any]) -> str:
        return f"{kw['repo']}#{kw['pr_number']}:{kw['persona']}:{kw['head_sha']}"

    def acquire(self, **kw):
        key = self._key(kw)
        held = self.state.get(key)
        if held == "completed":
            return "completed"
        if held is not None:
            return "busy"
        self.state[key] = kw["owner_token"]
        return "acquired"

    def complete(self, **kw):
        if self.fail_next_complete is not None:
            error, self.fail_next_complete = self.fail_next_complete, None
            raise error
        key = self._key(kw)
        if self.state.get(key) != kw["owner_token"]:
            return False
        self.state[key] = "completed"
        return True

    def release(self, **kw):
        key = self._key(kw)
        if self.state.get(key) != kw["owner_token"]:
            return False
        del self.state[key]
        return True


class ConsumerKilled(BaseException):
    """The pod dying mid-job. BaseException, like the SystemExit a SIGTERM
    handler raises, so no `except Exception` in the handler swallows it."""


class FakeQueue:
    """FIFO SQS as the consumer sees it: a message stays until deleted, and
    every receive bumps ApproximateReceiveCount."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.messages: list[dict[str, Any]] = []

    def send_message(self, **kw):
        self.messages.append({
            "MessageId": f"m{len(self.messages) + 1}",
            "Body": kw["MessageBody"],
            "receives": 0,
            "first_received_ms": 0,
        })
        return {"MessageId": self.messages[-1]["MessageId"]}

    def deliver(self, message: dict[str, Any]) -> str | dict[str, int]:
        """Hand `message` to the real handler. A clean return deletes it; a
        kill leaves it for redelivery (the visibility timeout)."""
        message["receives"] += 1
        if not message["first_received_ms"]:
            message["first_received_ms"] = int(self.clock.tick().timestamp() * 1000)
        else:
            self.clock.tick(30)
        record = {
            "eventSource": "aws:sqs",
            "messageId": message["MessageId"],
            "body": message["Body"],
            "attributes": {
                "ApproximateReceiveCount": str(message["receives"]),
                "ApproximateFirstReceiveTimestamp": str(message["first_received_ms"]),
            },
        }
        summary = rerun.handle_rerun_jobs({"Records": [record]})
        self.messages.remove(message)
        return summary


@pytest.fixture
def world(monkeypatch):
    clock = FakeClock()
    gh = FakeGitHub(clock)
    claims = FakeClaims()
    queue = FakeQueue(clock)

    monkeypatch.setattr(rerun, "with_install_token_retry", lambda _iid, fn: fn("tok"))
    monkeypatch.setattr(rerun, "_fetch_current_pr", lambda *_a, **_k: gh.pr())
    monkeypatch.setattr(rerun, "_fetch_pr_if_changed", lambda *_a, **_k: (gh.pr(), ""))
    monkeypatch.setattr(rerun, "_gh_get", lambda _tok, _url: gh.pr())
    monkeypatch.setattr(rerun, "list_check_runs_for_ref", gh.list_check_runs_for_ref)
    monkeypatch.setattr(rerun, "post_check_run", gh.post_check_run)
    monkeypatch.setattr(rerun, "list_reviews", gh.list_reviews, raising=False)
    monkeypatch.setattr(rerun, "get_repo_config", lambda _iid, _rid: {
        "code_reviewer_blocking": True,
    })
    monkeypatch.setattr(
        rerun, "_board_in_progress_note",
        lambda *_a, **_k: contextlib.nullcontext(None),
    )
    monkeypatch.setattr(
        rerun, "start_staleness_watch",
        lambda *_a, **_k: SimpleNamespace(cancel=None),
    )
    monkeypatch.setattr(rerun, "stop_staleness_watch", lambda _watch: None)
    monkeypatch.setattr(
        rerun, "count_review_calls", lambda *_a, **_k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(rerun, "_mark_reviewing_label", lambda **_k: None)
    monkeypatch.setattr(rerun, "_clear_reviewing_label", lambda **_k: None)
    monkeypatch.setattr(rerun, "_sqs", queue)
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "https://sqs.example/rerun.fifo")
    monkeypatch.setattr("adapters.install_store.acquire_review_claim", claims.acquire)
    monkeypatch.setattr("adapters.install_store.complete_review_claim", claims.complete)
    monkeypatch.setattr("adapters.install_store.release_review_claim", claims.release)
    monkeypatch.setattr("adapters.install_store.renew_review_claim", lambda **_k: True)
    return SimpleNamespace(clock=clock, gh=gh, claims=claims, queue=queue)


def _publishing_dispatch(gh: FakeGitHub, *, kill_after_review_body: bool = False):
    """A stand-in for `dispatch_code_review` that publishes like the real
    one: a review body and a concluded `Grug - Elder` check on the head.
    `kill_after_review_body` kills the consumer between the two."""
    calls: list[dict[str, Any]] = []

    def dispatch(payload, *, blocking, **_kw):
        calls.append(payload)
        head = payload["pull_request"]["head"]["sha"]
        gh.post_review("CHANGES_REQUESTED")
        if kill_after_review_body and len(calls) == 1:
            raise ConsumerKilled("SIGTERM between review body and check")
        gh.post_check_run(
            "tok", OWNER, REPO,
            rerun.CheckRunResult(
                name=ELDER, head_sha=head, status="completed",
                conclusion="failure", title="Elder found 1 issue",
                summary="1 blocking finding.",
            ),
            external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{head}",
        )
        return {"persona": "code_reviewer", "result": "fail"}

    return dispatch, calls


def _enqueue_review(world) -> dict[str, Any]:
    rerun.enqueue_review(
        install_id=11, repo=f"{OWNER}/{REPO}", pr_number=PR,
        requested_base_sha="base-sha", requested_head_sha=HEAD,
        requested_title=world.gh.title, requested_body=world.gh.body,
        settle_seconds=0,
    )
    return world.queue.messages[-1]


def test_review_killed_after_its_body_concludes_once_on_redelivery(world, monkeypatch):
    """The characterization: the review body lands, the consumer dies before
    the check concludes, and the same message is redelivered. The head ends
    with ONE review body and ONE Elder conclusion, taken from that body."""
    dispatch, calls = _publishing_dispatch(world.gh, kill_after_review_body=True)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    message = _enqueue_review(world)

    with pytest.raises(ConsumerKilled):
        world.queue.deliver(message)
    # The killed handler never reached its own release; the shutdown sweep
    # (or the lease running out) hands the claim back.
    world.claims.state.clear()
    world.queue.deliver(message)

    assert len(calls) == 1
    assert len(world.gh.reviews) == 1
    conclusions = world.gh.elder_conclusions()
    assert len(conclusions) == 1
    assert conclusions[0]["conclusion"] == "failure"
    latest = world.gh.list_check_runs_for_ref("tok", OWNER, REPO, HEAD)
    assert [r["status"] for r in latest if r["name"] == ELDER] == ["completed"]
    assert world.queue.messages == []


def test_a_killed_review_runs_again_after_one_busy_delivery(world, monkeypatch):
    """#2232: a hard kill leaves the claim behind. The next delivery finds it
    busy and hides until the claim has ended; the third delivery reviews. The
    review runs once at a time and the head gets one verdict. One pull request
    lost its verdict when four of five deliveries burnt on busy claims."""
    publish, published = _publishing_dispatch(world.gh)
    attempts = []

    def dispatch(payload, **kw):
        attempts.append(world.clock.now)
        if len(attempts) == 1:
            raise ConsumerKilled("OOM kill before anything was published")
        return publish(payload, **kw)

    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    claim_life = timedelta(seconds=1200)  # the claim life the ticket sets
    taken_at = {}

    def acquire(**kw):
        key = world.claims._key(kw)
        if world.clock.now - taken_at.get(key, world.clock.now) >= claim_life:
            world.claims.state.pop(key, None)
        status = FakeClaims.acquire(world.claims, **kw)
        if status == "acquired":
            taken_at[key] = world.clock.now
        return status

    def remaining(**kw):
        end = taken_at[world.claims._key(kw)] + claim_life
        return int((end - world.clock.now).total_seconds())

    monkeypatch.setattr("adapters.install_store.acquire_review_claim", acquire)
    monkeypatch.setattr(rerun, "review_claim_remaining_seconds", remaining)
    # A killed process releases nothing: drop the releases its unwinding makes.
    monkeypatch.setattr("adapters.install_store.release_review_claim", lambda **_: False)
    message = _enqueue_review(world)

    with pytest.raises(ConsumerKilled):
        world.queue.deliver(message)
    world.clock.tick(600)  # the visibility timeout returns the message
    with pytest.raises(rerun_queue.ReviewClaimBusy) as busy:
        world.queue.deliver(message)
    assert len(attempts) == 1
    world.clock.tick(busy.value.delay_seconds)
    assert world.queue.deliver(message)["dispatched"] == 1

    assert message["receives"] == 3
    assert len(attempts) == 2 and len(published) == 1
    assert len(world.gh.elder_conclusions()) == 1


def test_review_killed_before_its_claim_settles_is_not_reposted(world, monkeypatch):
    """Dispatch published both the body and the check, then the consumer
    died before marking the snapshot reviewed (the claim went back to the
    store). The redelivery settles the claim and publishes nothing."""
    dispatch, calls = _publishing_dispatch(world.gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    message = _enqueue_review(world)
    world.claims.fail_next_complete = ConsumerKilled("SIGTERM before settle")

    with pytest.raises(ConsumerKilled):
        world.queue.deliver(message)
    # The killed handler never reached its own release; the shutdown sweep
    # hands the claim back so the redelivery is not bounced off "busy".
    world.claims.state.clear()
    summary = world.queue.deliver(message)

    assert len(calls) == 1
    assert len(world.gh.reviews) == 1
    assert len(world.gh.elder_conclusions()) == 1
    assert summary["skipped"] == 1
    assert "completed" in world.claims.state.values()


def test_rerun_job_killed_after_publishing_is_not_reposted(world, monkeypatch):
    """The `/grug improve` lane (kind=rerun) has no snapshot claim: a
    consumer killed after Elder published, before the message was deleted,
    must not post a second body or conclusion on the redelivery."""
    dispatch, calls = _publishing_dispatch(world.gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    killed = {"done": False}

    def clear_label(**_kw):
        if not killed["done"]:
            killed["done"] = True
            raise ConsumerKilled("SIGTERM after publish")

    monkeypatch.setattr(rerun, "_clear_reviewing_label", clear_label)
    rerun.enqueue_rerun(
        install_id=11, repo=f"{OWNER}/{REPO}", pr_number=PR, persona="elder",
    )
    message = world.queue.messages[-1]

    with pytest.raises(ConsumerKilled):
        world.queue.deliver(message)
    world.queue.deliver(message)

    assert len(calls) == 1
    assert len(world.gh.reviews) == 1
    assert len(world.gh.elder_conclusions()) == 1


def test_redelivery_after_a_retried_degradation_still_reviews(world, monkeypatch):
    """A degraded check the queue retries on purpose (every model call
    failed) is not a verdict: the redelivery runs the review again."""
    calls: list[int] = []

    def dispatch(payload, *, blocking, **_kw):
        calls.append(1)
        head = payload["pull_request"]["head"]["sha"]
        if len(calls) == 1:
            world.gh.post_check_run(
                "tok", OWNER, REPO,
                rerun.CheckRunResult(
                    name=ELDER, head_sha=head, status="completed",
                    conclusion="failure", title="WARN Elder review skipped",
                    summary=lead_with_degraded_line("No model answered.", "all_failed"),
                ),
                external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{head}",
            )
            return {
                "persona": "code_reviewer", "result": "skipped",
                "degraded_reason": "all_failed",
            }
        return _publishing_dispatch(world.gh)[0](payload, blocking=blocking)

    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    message = _enqueue_review(world)

    with pytest.raises(RuntimeError, match="all_failed"):
        world.queue.deliver(message)
    world.queue.deliver(message)

    assert len(calls) == 2
    assert len(world.gh.reviews) == 1


def _partial_then_full(gh: FakeGitHub):
    """Elder runs out of time on the first pass and leaves the check pending
    for the queue's re-run; every later pass reviews the whole change."""
    calls: list[int] = []

    def dispatch(payload, *, blocking, **_kw):
        calls.append(1)
        if len(calls) > 1:
            return _publishing_dispatch(gh)[0](payload, blocking=blocking)
        head = payload["pull_request"]["head"]["sha"]
        gh.post_check_run(
            "tok", OWNER, REPO,
            rerun.CheckRunResult(
                name=ELDER, head_sha=head, status="in_progress", conclusion=None,
                title="Elder review degraded - re-run scheduled",
                summary=rerun.RERUN_SCHEDULED_MARKER,
            ),
            external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{head}",
        )
        return {
            "persona": "code_reviewer", "result": "skipped",
            "degraded_reason": "partial_review", "rerun_scheduled": "true",
        }

    return dispatch, calls


@pytest.mark.parametrize("closed_by", ["sweep", "command"])
def test_a_scheduled_rerun_closed_as_lost_is_still_reviewed(world, monkeypatch, closed_by):
    """The order of events of a commit that was never reviewed whole: a
    partial pass posts the pending re-run check, the re-run waits in the
    queue, the check is closed as lost, and then the re-run is delivered. The
    closed check still carries Elder's own external id, so the re-run read it
    as its verdict, ended, and stored the commit as reviewed: every later
    delivery was then skipped as a duplicate."""
    gh = world.gh
    dispatch, calls = _partial_then_full(gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    monkeypatch.setattr(reconciler, "patch_check_run", gh.patch_check_run)
    monkeypatch.setattr(rerun, "patch_check_run", gh.patch_check_run)
    message = _enqueue_review(world)

    with pytest.raises(RuntimeError, match="partial_review"):
        world.queue.deliver(message)
    pending = gh.check_runs[-1]
    assert pending["status"] == "in_progress"
    if closed_by == "sweep":
        reconciler._close_stuck_run("tok", OWNER, REPO, pending, requeued=True)
    else:
        rerun._supersede_abandoned_run(
            pending, install_id=11, owner=OWNER, repo_name=REPO,
            pr_number=PR, head_sha=HEAD, age_s=9_000,
        )
    assert pending["status"] == "completed"

    world.queue.deliver(message)

    assert len(calls) == 2
    assert gh.check_runs[-1]["output"]["title"] == "Elder found 1 issue"
    # Reviewed whole now, so the same snapshot is a repeat from here on.
    world.queue.deliver(_enqueue_review(world))
    assert len(calls) == 2


@pytest.mark.parametrize("review_posted", [False, True])
def test_a_rerun_is_not_settled_by_another_jobs_partial_review(
    world, monkeypatch, review_posted,
):
    """The recovery job covered only part of the change and said so. That is
    not a review of the commit, so the waiting re-run still does its work."""
    gh = world.gh
    dispatch, calls = _partial_then_full(gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    message = _enqueue_review(world)
    with pytest.raises(RuntimeError, match="partial_review"):
        world.queue.deliver(message)
    if review_posted:
        gh.post_review("COMMENTED")
    gh.post_check_run(
        "tok", OWNER, REPO,
        rerun.CheckRunResult(
            name=ELDER, head_sha=HEAD, status="completed", conclusion="failure",
            title="WARN Elder review coverage partial",
            summary=lead_with_degraded_line("1 of 7 parts read.", "partial_review"),
        ),
        external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{HEAD}",
    )

    world.queue.deliver(message)

    assert len(calls) == 2
    assert gh.check_runs[-1]["output"]["title"] == "Elder found 1 issue"


def test_a_new_message_for_the_same_head_reviews_again(world, monkeypatch):
    """The guard is per message, not per head: an intent edit on an
    already-reviewed head enqueues a new snapshot, and that one is
    reviewed even on a redelivery."""
    dispatch, calls = _publishing_dispatch(world.gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    world.queue.deliver(_enqueue_review(world))

    world.gh.body = "Closes #6. Also keep the old fallback."
    second = _enqueue_review(world)
    second["receives"] = 1  # its first delivery was lost before any publish
    second["first_received_ms"] = int(world.clock.tick().timestamp() * 1000)
    world.queue.deliver(second)

    assert len(calls) == 2


def test_a_review_carrying_the_tag_from_another_account_does_not_count(world, monkeypatch):
    """The persona tag is plain text. A reviewer who pastes it into their
    own review on the head, and a look-alike check from another App, must
    not stand in for Elder: the redelivery still runs the review."""
    dispatch, calls = _publishing_dispatch(world.gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    message = _enqueue_review(world)
    message["receives"] = 1  # an earlier delivery died before publishing
    message["first_received_ms"] = int(world.clock.tick().timestamp() * 1000)
    world.gh.post_review("APPROVED", login="another-reviewer")
    world.gh.post_check_run(
        "tok", OWNER, REPO,
        rerun.CheckRunResult(
            name=ELDER, head_sha=HEAD, status="completed",
            conclusion="success", title="Looks fine", summary="",
        ),
        external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{HEAD}",
    )
    world.gh.check_runs[-1]["app"] = {"slug": "another-app"}

    world.queue.deliver(message)

    assert len(calls) == 1
    grug_reviews = [
        r for r in world.gh.reviews if r["user"]["login"] == "grug-tribe[bot]"
    ]
    assert len(grug_reviews) == 1


def _spec(key: str, check_run_name: str) -> PersonaSpec:
    return PersonaSpec(
        key=key, canonical=key, check_run_name=check_run_name,
        enabled_flag=f"{key}_enabled", enabled_default=True,
        blocking_flag=None, blocking_default=False,
        dispatch_style="inline", missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module=f"personas.{key}.webhook_dispatch",
        posts_pr_check_run=True,
    )


@pytest.mark.parametrize("late_action", ["opened", "synchronize"])
def test_missed_elder_delivery_and_late_webhook_review_once(world, monkeypatch, late_action):
    gh = world.gh
    elder = next(spec for spec in registry.REGISTRY if spec.key == "code_reviewer")
    review, calls = _publishing_dispatch(gh)
    monkeypatch.setattr(registry, "REGISTRY", (elder,))
    monkeypatch.setattr(reconciler, "is_persona_enabled", lambda *_: True)
    monkeypatch.setattr(reconciler, "is_elder_paused", lambda **_: False)
    monkeypatch.setattr(reconciler, "_list_open_pull_requests", lambda *_: [gh.pr()])
    monkeypatch.setattr(reconciler, "list_check_runs_for_ref", gh.list_check_runs_for_ref)
    monkeypatch.setattr(dispatcher, "is_persona_enabled", lambda *_: True)
    monkeypatch.setattr(dispatcher, "is_install_allowlisted", lambda *_: True)
    monkeypatch.setattr(dispatcher, "get_repo_config", lambda *_: {})
    monkeypatch.setattr(rerun, "dispatch_code_review", review)
    monkeypatch.setenv("GRUG_ELDER_DURABLE_QUEUE", "1")
    monkeypatch.setenv("GRUG_ELDER_SETTLE_SECONDS", "0")

    assert reconciler.reconcile_repo("tok", 11, OWNER, REPO, 222) == (1, 0)
    assert len(world.queue.messages) == 1
    world.queue.deliver(world.queue.messages[0])
    assert len(gh.elder_conclusions()) == 1

    dispatcher.dispatch("pull_request", {
        "action": late_action,
        "installation": {"id": 11},
        "repository": {"id": 222, "name": REPO, "owner": {"login": OWNER}},
        "pull_request": gh.pr(),
    }, delivery_id="00000000-0000-4000-8000-000000000001")
    # The fake queue delivers both messages even after FIFO dedup expires.
    world.queue.deliver(world.queue.messages[0])
    assert len(calls) == len(gh.reviews) == len(gh.elder_conclusions()) == 1


def test_rollout_mid_review_still_concludes_elder_with_no_manual_command(world, monkeypatch):
    """Box 5, end to end. A review starts (Elder `in_progress` on the head)
    and the consumers roll, so nothing ever concludes it. Past the review
    deadline the reconciler finds it, sweeps it and re-queues it once; a
    consumer picks the job up and Elder concludes on the head. No comment
    is posted, and a second reconciler pass leaves the head alone."""
    gh = world.gh
    gh.post_check_run(
        "tok", OWNER, REPO,
        rerun.CheckRunResult(
            name=ELDER, head_sha=HEAD, status="in_progress", conclusion=None,
            title="Elder is reading the markings", summary="",
        ),
        external_id=f"grug-cr-pending:{OWNER}/{REPO}#{PR}:{HEAD}",
    )
    orphaned = gh.check_runs[-1]
    orphaned["started_at"] = _iso(
        datetime.now(timezone.utc)
        - timedelta(minutes=reconciler.ELDER_STUCK_MINUTES + 5),
    )
    dispatch, calls = _publishing_dispatch(gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    inline_dispatch = MagicMock()

    def reconcile_pass():
        with patch.object(
            reconciler, "_list_open_pull_requests", return_value=[gh.pr()],
        ), patch.object(
            reconciler, "expected_personas",
            return_value=[_spec("code_reviewer", ELDER)],
        ), patch.object(
            reconciler, "list_check_runs_for_ref", gh.list_check_runs_for_ref,
        ), patch.object(
            reconciler, "patch_check_run", gh.patch_check_run,
        ), patch("dispatcher.dispatch", inline_dispatch):
            return reconciler.reconcile_repo("tok", 11, OWNER, REPO, 222)

    assert reconcile_pass() == (1, 1)
    assert orphaned["status"] == "completed"
    assert len(world.queue.messages) == 1
    job = json.loads(world.queue.messages[0]["Body"])
    assert (job["persona"], job["pr_number"]) == ("elder", PR)
    assert "comment_id" not in job

    world.queue.deliver(world.queue.messages[0])

    assert len(calls) == 1
    latest = [
        r for r in gh.list_check_runs_for_ref("tok", OWNER, REPO, HEAD)
        if r["name"] == ELDER
    ]
    assert len(latest) == 1
    assert latest[0]["status"] == "completed"
    assert latest[0]["external_id"] == f"grug-cr:{OWNER}/{REPO}#{PR}:{HEAD}"
    assert latest[0]["conclusion"] == "failure"
    assert gh.comments == []
    inline_dispatch.assert_not_called()

    assert reconcile_pass() == (0, 0)
    assert world.queue.messages == []


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("source", ["timeout", "unmarked", "other_app", "other_pr", "stale"])
def test_redelivery_carries_deep_timeout(world, monkeypatch, command, source):
    dispatch, calls = _publishing_dispatch(world.gh)
    monkeypatch.setattr(rerun, "dispatch_code_review", dispatch)
    if command:
        rerun.enqueue_rerun(
            install_id=11, repo=f"{OWNER}/{REPO}", pr_number=PR, persona="elder",
        )
        message = world.queue.messages[-1]
    else:
        message = _enqueue_review(world)
    message.update(receives=1, first_received_ms=int(world.clock.now.timestamp() * 1000))
    summary = rerun.RERUN_SCHEDULED_MARKER
    if source != "unmarked":
        summary += "\n<!-- grug:deep-read-timeout -->"
    run = world.gh.post_check_run(
        "tok", OWNER, REPO,
        rerun.CheckRunResult(name=ELDER, head_sha=HEAD, status="in_progress",
                             conclusion=None, title="Retry pending", summary=summary),
        external_id=f"grug-cr:{OWNER}/{REPO}#{PR}:{HEAD}",
    )
    if source == "other_app":
        run["app"]["slug"] = "another-app"
    elif source == "other_pr":
        run["external_id"] = f"grug-cr:{OWNER}/{REPO}#{PR + 1}:{HEAD}"
    elif source == "stale":
        run["started_at"] = _iso(world.clock.now - timedelta(minutes=5))
    world.queue.deliver(message)
    assert len(calls) == 1
    assert calls[0].get("prior_deep_timeout", False) is (source == "timeout")
