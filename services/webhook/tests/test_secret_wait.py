"""Elder's approval waits for the judge's verdict on a secret finding.

Guard and Elder are separate jobs that meet only on GitHub, so both run here
against one stand-in for it (`_Hub`) and the orders are tested, not assumed.
Names and values are invented.
"""
from __future__ import annotations

import itertools
from types import SimpleNamespace

import adapters.install_store as store
import async_dispatch
import httpx
import pytest
import rerun
from llm_client import Backend, FindingJudgement, LlmReviewResponse
from personas import review_publish
from personas.code_reviewer import carry_verdict, sast, secret_wait
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.repo_config import RepoConfig
from personas.code_reviewer.sast import EXPOSED_SECRET, Candidate, judge_candidates
from personas.code_reviewer.secret_wait import (
    AWAITING_NOTE,
    UNREAD_NOTE,
    HeadState,
    guard_external_id,
    marked_summary,
    with_retries,
)
from personas.guard import dispatch as guard_dispatch

_HEAD = "abcd1234" * 5
_PAUSES = secret_wait._PAUSES_SECONDS  # the shipped ones; the suite sets none
_VALUE = "planted-value-0000"
_CAVE = "http://judge.test"
_DIFF = f"""diff --git a/app.env b/app.env
--- a/app.env
+++ b/app.env
@@ -0,0 +1,2 @@
+TOKEN={_VALUE}
+x = query(user_input)
"""
_SECRET = Candidate(EXPOSED_SECRET, "app.env", 1, "TOKEN=<masked>")
_OTHER = Candidate("sql-injection", "app.env", 2, "query(user_input)")
_ID = guard_external_id("acme", "widgets", 7, _HEAD)


def _http_error(status):
    request = httpx.Request("GET", "https://api.github.test/")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))


# --- the rule ---------------------------------------------------------------


def _check(knows, started, *, external_id=_ID):
    return {"external_id": external_id, "output": {"summary": marked_summary("table", knows, started)}}


_W1, _J2, _W3, _J4 = (_check(k, s) for k, s in (("waits", "1"), ("judged", "2"), ("waits", "3"), ("judged", "4")))
_NOTHING = _check("", "9")


@pytest.mark.parametrize(("runs", "waits"), [
    ([], False),
    ([_NOTHING], False),
    ([_W1], True),
    ([_W1, _NOTHING], True),
    ([_W1, _J2], False),
    ([_W1, _J2, _NOTHING], False),
    ([_J2, _W3], True),
    ([_W1, _J2, _W3, _J4], False),
])
def test_the_newest_run_that_knows_decides_in_any_order(runs, waits):
    for order in itertools.permutations(runs):
        assert HeadState.read(order, _ID).waits is waits


def test_a_check_from_before_this_rule_holds_nothing_back():
    old = {"external_id": _ID, "output": {"summary": "Grug Guard could not watch the pass this time."}}
    assert HeadState.read([old, {"external_id": _ID}, {"external_id": _ID, "output": None}], _ID).waits is False


def test_another_pull_request_on_the_same_commit_has_its_own_state():
    theirs = guard_external_id("acme", "widgets", 8, _HEAD)
    runs = [_W1, _check("judged", "2", external_id=theirs)]
    assert HeadState.read(runs, _ID).waits is True
    assert HeadState.read(runs, theirs).waits is False


def test_a_mark_counts_only_where_guard_writes_it():
    quoted = {"external_id": _ID, "output": {"summary": "row: " + marked_summary("", "judged", "2")}}
    assert HeadState.read([_W1, quoted], _ID).waits is True


@pytest.mark.parametrize(("runs", "ended"), [
    ([], ""), ([_W1], ""), ([_J2, _J4], ""), ([_J2, _W3], ""),
    ([_W1, _J2], "1"), ([_W1, _J2, _J4], "1"), ([_W1, _J2, _W3, _J4], "3"),
])
def test_a_verdict_ends_the_last_wait_before_it(runs, ended):
    for order in itertools.permutations(runs):
        assert HeadState.read(order, _ID).ended_wait == ended


def test_the_line_is_fixed_and_names_nothing():
    assert AWAITING_NOTE == (
        "A security finding awaits its judge; this review gives no approval yet. "
        "Re-run Guard's check, or push, to ask the judge again."
    )
    assert marked_summary("x", "waits", "1") == f"<!-- grug:judge waits 1 -->\n{AWAITING_NOTE}\n\nx"
    assert marked_summary("x", "", "1") == "x"


@pytest.mark.parametrize("failure", [_http_error(500), _http_error(503), httpx.ConnectError("lost")])
def test_a_short_spell_is_read_through(monkeypatch, failure):
    slept: list[float] = []
    monkeypatch.setattr(secret_wait, "_PAUSES_SECONDS", _PAUSES)
    monkeypatch.setattr(secret_wait.time, "sleep", slept.append)
    answers = [failure, failure, "runs"]

    def read():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert with_retries(read) == "runs"
    assert slept == [1.0, 3.0]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_refusal_is_final(status):
    calls = []

    def read():
        calls.append(status)
        raise _http_error(status)

    with pytest.raises(httpx.HTTPStatusError):
        with_retries(read)
    assert len(calls) == 1


# --- where a secret finding may go ------------------------------------------


@pytest.mark.parametrize(("cave", "secret", "kept", "statuses", "unjudged"), [
    (True, None, ["sql-injection"], [False, True], [1]),
    (True, False, ["sql-injection"], [True, True], []),
    (True, True, [EXPOSED_SECRET, "sql-injection"], [True, True], []),
    (False, None, ["sql-injection"], [False, True], [1]),
], ids=["silent", "not a secret", "secret", "no in-cluster judge"])
def test_a_secret_is_judged_in_the_cluster_or_waits(monkeypatch, cave, secret, kept, statuses, unjudged):
    """The calls are checked at the end: an error inside a judge counts as
    silence. `secret` is the in-cluster judge's verdict, None for silence."""
    if cave:
        monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _CAVE)
    else:
        monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    calls = []

    def judge(reprs, evidence, installation_id, *, config=None, redact=False):
        rules = [r["rule_name"] for r in reprs]
        calls.append((rules, config.url if config else "outside", redact))
        if EXPOSED_SECRET not in rules:
            return tuple(FindingJudgement(i, True, "real", 0.9) for i in range(len(reprs)))
        return () if secret is None else (FindingJudgement(0, secret, "r", 0.9),)

    monkeypatch.setattr(sast, "judge_findings", judge)
    seen_statuses, seen_unjudged = [], []
    findings = judge_candidates(
        (_SECRET, _OTHER), parse_diff(_DIFF), 1,
        judge_status=seen_statuses.append, secrets_unjudged=seen_unjudged.append,
    )
    in_cluster = [([EXPOSED_SECRET], f"{_CAVE}/v1/chat/completions", False)] if cave else []
    assert calls == [*in_cluster, (["sql-injection"], "outside", True)]
    assert [f.rule_name for f in findings] == kept
    assert (seen_statuses, seen_unjudged) == (statuses, unjudged)


def _secrets(count):
    return tuple(Candidate(EXPOSED_SECRET, "app.env", 1, f"T{i}=<masked>") for i in range(count))


def test_many_secrets_are_judged_in_calls_the_judge_takes(monkeypatch):
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _CAVE)
    sizes, unjudged = [], []

    def judge(reprs, *a, **k):
        sizes.append(len(reprs))
        # The second call answers for all but its last finding.
        answered = len(reprs) - 1 if len(sizes) == 2 else len(reprs)
        return tuple(FindingJudgement(i, i == 0, "r", 0.9) for i in range(answered))

    monkeypatch.setattr(sast, "judge_findings", judge)
    kept = judge_candidates(_secrets(60), parse_diff(_DIFF), 1, secrets_unjudged=unjudged.append)
    assert sizes == [25, 25, 10]
    assert len(kept) == 3
    assert unjudged == [1]


def test_all_calls_for_secrets_share_one_limit(monkeypatch):
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _CAVE)
    now = [1000.0]
    monkeypatch.setattr(sast.time, "monotonic", lambda: now[0])
    waits = []

    def post(_url, *, timeout, **_kw):
        waits.append(timeout)
        now[0] += timeout
        raise httpx.ReadTimeout("silent")

    monkeypatch.setattr(httpx, "post", post)
    unjudged = []
    judge_candidates(_secrets(100), parse_diff(_DIFF), 1, secrets_unjudged=unjudged.append)
    assert unjudged == [100]
    assert sum(waits) == pytest.approx(sast._SECRET_JUDGE_SECONDS, abs=1)
    # Beside the calls for the other findings, inside the queue's lease.
    assert sast._SECRET_JUDGE_SECONDS + 2 * 180 < 900


# --- both jobs on one GitHub ------------------------------------------------


class _Hub:
    """GitHub's checks and reviews, the judge, and the queue between the jobs."""

    def __init__(self, monkeypatch):
        self.checks, self.reviews, self.queue, self.contexts = [], [], [], []
        self.answer = None  # the judge's word on a secret; None is silence
        self.candidates = (_SECRET,)
        self.reads_fail = self.posts_fail = 0
        self.before_approval = self.after_approval = lambda: None
        self.clock = itertools.count(1)
        self.record = None
        m = monkeypatch.setattr
        monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _CAVE)
        for module in (guard_dispatch, cr_dispatch, review_publish, carry_verdict):
            m(module, "with_install_token_retry", lambda i, fn: fn("tok"))
        m(secret_wait, "list_named_check_runs", self._guard_runs)
        m(sast, "judge_findings", self._judge)
        # Guard
        m(guard_dispatch, "run_start", lambda: f"2026-01-01T00:00:{next(self.clock):02d}")
        m(guard_dispatch, "fetch_pr_diff", lambda *a, **k: _DIFF)
        m(guard_dispatch, "fetch_file_contents", lambda *a, **k: {})
        m(guard_dispatch, "prior_finding_keys", lambda *a, **k: (frozenset(), False))
        m(guard_dispatch, "post_review", lambda *a, **k: {"id": 0})
        m(guard_dispatch, "record_check_verdict", lambda **k: None)
        m(guard_dispatch, "post_check_run", self._post_guard_check)
        m(guard_dispatch, "is_persona_enabled", lambda *a: True)
        m(guard_dispatch, "is_elder_paused", lambda **k: False)
        m(guard_dispatch, "scan_secrets", lambda h: self._of(True))
        m(guard_dispatch, "scan_candidates", lambda *a, **k: self._of(False))
        m(guard_dispatch, "scan_dependencies", lambda h: ())
        m(guard_dispatch, "scan_iac", lambda h: ())
        m(rerun, "enqueue_rerun", lambda **k: self.queue.append(k))
        # Elder
        self.model_runs = 0
        m(cr_dispatch, "review_diff", self._review)
        m(cr_dispatch, "fetch_file_contents", lambda *a, **k: {})
        m(cr_dispatch, "_fetch_full_pr_diff", lambda *a, **k: _DIFF)
        m(cr_dispatch, "fetch_pr_diff", lambda *a, **k: _DIFF)
        m(cr_dispatch, "_fetch_review_diff", lambda run, living, full: (_DIFF, living, ""))
        m(cr_dispatch, "post_check_run", lambda *a, **k: {"id": 1})
        m(cr_dispatch, "list_check_runs_for_ref", lambda *a, **k: [])
        m(cr_dispatch, "post_review", self._post_review)
        m(cr_dispatch, "list_reviews", lambda *a, **k: [dict(r) for r in self.reviews])
        m(cr_dispatch, "dismiss_review", self._dismiss)
        m(cr_dispatch, "_async_deep_decision", lambda **k: None)
        m(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
        m(cr_dispatch, "_review_snapshot_freshness_failure", lambda **k: None)
        m(cr_dispatch, "_load_pr_repo_config", lambda *a, **k: RepoConfig())
        m(cr_dispatch, "steering_base_ref", lambda *a, **k: "main")
        m(cr_dispatch, "_fetch_current_review_snapshot", lambda *a, **k: ("", _HEAD, "open", False))
        # What Elder remembers of a passed head
        m(carry_verdict, "get_app_id", lambda: "1")
        m(carry_verdict, "list_reviews", lambda *a, **k: [dict(r) for r in self.reviews])
        m(carry_verdict, "list_check_runs_for_ref", lambda *a, **k: [{
            "name": "Grug - Elder", "status": "completed", "conclusion": "success", "app": {"id": 1},
        }])
        m(carry_verdict.carry_forward, "list_threads", lambda *a, **k: [])
        m(store, "get_elder_carry_record", lambda **k: self.record)
        m(store, "get_elder_last_reviewed", lambda **k: None)
        m(store, "put_elder_last_reviewed", lambda **k: setattr(self, "record", k))

    def _of(self, secret):
        return tuple(c for c in self.candidates if (c.vuln_class == EXPOSED_SECRET) is secret)

    def _judge(self, reprs, evidence, installation_id, *, config=None, redact=False):
        self.contexts.append(dict(evidence.pr_context or {}))
        answer = True if reprs[0]["rule_name"] != EXPOSED_SECRET else self.answer
        return () if answer is None else tuple(FindingJudgement(i, answer, "r", 0.9) for i in range(len(reprs)))

    def _guard_runs(self, *a, **k):
        if self.reads_fail:
            self.reads_fail -= 1
            raise httpx.ConnectError("down")
        return list(self.checks)

    def _post_guard_check(self, _tok, _owner, _repo, result, external_id=None):
        if self.posts_fail:
            self.posts_fail -= 1
            raise httpx.ConnectError("down")
        self.checks.append({
            "external_id": external_id, "conclusion": result.conclusion,
            "output": {"title": result.title, "summary": result.summary},
        })
        return {"id": len(self.checks)}

    def _review(self, *a, **k):
        self.model_runs += 1
        return LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE, model_name="m")

    def _post_review(self, *a, result, **k):
        if result.event == "APPROVE":
            self.before_approval()
        self.reviews.append({
            "id": len(self.reviews) + 1, "commit_id": _HEAD, "user": {"login": "grug-tribe[bot]"},
            "body": result.body, "state": {"APPROVE": "APPROVED", "COMMENT": "COMMENTED"}[result.event],
        })
        if result.event == "APPROVE":
            self.after_approval()
        return {"id": len(self.reviews)}

    def _dismiss(self, *a, review_id, message, **k):
        self.reviews[review_id - 1].update(state="DISMISSED", message=message)

    def payload(self, action="opened", **pull_request):
        return {
            "action": action, "installation": {"id": 11},
            "repository": {
                "id": 22, "name": "widgets", "owner": {"login": "acme"}, "default_branch": "main",
            },
            "pull_request": {
                "number": 7, "title": "Tidy", "body": "Tidy it.", "head": {"sha": _HEAD},
                "base": {"sha": "b" * 40, "ref": "main"}, "user": {"login": "alice"}, **pull_request,
            },
        }

    def guard(self, answer=None, **pull_request):
        """One Guard run whose judge says `answer`; returns its check."""
        self.answer = answer
        guard_dispatch.dispatch_guard_review(self.payload(**pull_request), blocking=True)
        return self.checks[-1]

    def elder(self, action="opened"):
        cr_dispatch.dispatch_code_review(self.payload(action), blocking=True)

    def asked(self):
        """The reviews Guard queued run now, one per job key."""
        jobs = {job["dedup_key"]: job for job in self.queue}
        self.queue.clear()
        for job in jobs.values():
            assert (job["repo"], job["pr_number"], job["persona"]) == ("acme/widgets", 7, "elder")
            self.elder("rerun")
        return len(jobs)

    @property
    def approved(self):
        return any(r["state"] == "APPROVED" for r in self.reviews)


@pytest.fixture
def enqueue_rerun():
    """The real sender, taken before the hub stands in for the queue."""
    return rerun.enqueue_rerun


@pytest.fixture
def hub(monkeypatch):
    return _Hub(monkeypatch)


def test_guard_says_so_and_withdraws_the_approval_when_the_judge_is_silent(hub):
    hub.elder()
    assert hub.approved
    check = hub.guard()
    assert not hub.approved
    assert hub.reviews[0]["message"] == AWAITING_NOTE
    assert check["conclusion"] == "neutral"
    summary = check["output"]["summary"]
    assert AWAITING_NOTE in summary and "not blocked" not in summary
    for word in (_VALUE, "app.env", EXPOSED_SECRET):
        assert word not in summary + check["output"]["title"]


def test_guard_first_elder_comments_with_the_line(hub):
    hub.guard()
    hub.elder()
    (review,) = hub.reviews
    assert review["state"] == "COMMENTED"
    assert AWAITING_NOTE in review["body"]


@pytest.mark.parametrize("moment", ["before_approval", "after_approval"])
def test_guard_around_elders_post_leaves_no_approval(hub, moment, caplog):
    setattr(hub, moment, hub.guard)
    with caplog.at_level("INFO"):
        hub.elder()
    assert not hub.approved
    rows = [r for r in caplog.records if r.getMessage() == "elder_approval_withdrawn_red_ci"]
    assert [r.reason for r in rows] == ["secret_awaits_judge"]


@pytest.mark.parametrize("elder_first", [True, False])
@pytest.mark.parametrize("verdict", [True, False])
def test_the_review_asked_after_the_verdict_ends_in_an_approval(hub, elder_first, verdict):
    """Elder passed this very head before, and its approval was withdrawn or
    held: the asked review has to run and give it."""
    for job in (hub.elder, hub.guard) if elder_first else (hub.guard, hub.elder):
        job()
    assert not hub.approved
    assert hub.record["head_sha"] == _HEAD and hub.record["patch_id"], "Elder remembers a pass"
    hub.guard(answer=verdict)
    runs = hub.model_runs
    assert hub.asked() == 1
    assert hub.model_runs == runs + 1
    assert hub.approved
    # Asked again with the approval standing, Elder answers without a model.
    hub.elder("rerun")
    assert hub.model_runs == runs + 1
    # A further Guard run asks once more, which costs no model either.
    hub.guard(answer=verdict)
    hub.asked()
    assert hub.model_runs == runs + 1 and hub.approved


def test_a_lost_request_for_a_review_is_made_again_by_the_next_guard_run(hub, monkeypatch):
    def fail(**k):
        raise RuntimeError("the queue is down")

    hub.elder()
    hub.guard()
    with monkeypatch.context() as queue_down:
        queue_down.setattr(rerun, "enqueue_rerun", fail)
        hub.guard(answer=False)
    assert hub.queue == [] and not hub.approved
    hub.guard(answer=False)
    assert hub.asked() == 1
    assert hub.approved


def test_a_head_that_never_waited_asks_for_no_review(hub):
    hub.guard(answer=False)
    hub.guard(answer=False)
    assert hub.queue == []


def test_a_silent_run_that_posts_late_does_not_cover_the_verdict(hub, monkeypatch):
    """Run A starts first and posts last."""
    hub.elder()
    starts = iter(["2026-01-01T00:00:02", "2026-01-01T00:00:01"])
    monkeypatch.setattr(guard_dispatch, "run_start", lambda: next(starts))
    hub.guard(answer=False)
    hub.guard()
    hub.asked()
    assert hub.approved


@pytest.mark.parametrize("broken", ["fetch_pr_diff", "scan_secrets"])
def test_a_later_run_that_judged_nothing_keeps_the_wait(hub, monkeypatch, broken):
    hub.guard()

    def fail(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(guard_dispatch, broken, fail)
    hub.guard()
    assert len(hub.checks) == 2 and hub.queue == []
    hub.elder()
    assert not hub.approved


def test_a_scanner_that_breaks_later_loses_no_secret(hub, monkeypatch):
    def fail(h):
        raise RuntimeError("broken")

    monkeypatch.setattr(guard_dispatch, "scan_iac", fail)
    hub.guard(answer=False)
    hub.elder()
    assert not hub.approved


def test_the_wait_shows_beside_another_confirmed_finding(hub):
    hub.candidates = (_SECRET, _OTHER)
    check = hub.guard()
    assert "sql-injection" in check["output"]["summary"]
    assert AWAITING_NOTE in check["output"]["summary"]
    assert check["conclusion"] == "failure"


def test_an_answer_that_skips_a_secret_never_reads_as_clean(hub, monkeypatch):
    hub.candidates = _secrets(2)
    monkeypatch.setattr(sast, "judge_findings", lambda *a, **k: (FindingJudgement(0, False, "r", 0.9),))
    check = hub.guard()
    assert check["conclusion"] == "neutral"
    assert "no evil" not in check["output"]["title"]
    assert AWAITING_NOTE in check["output"]["summary"]


def test_more_secrets_than_one_call_takes_can_be_cleared(hub, monkeypatch):
    hub.candidates = _secrets(guard_dispatch._JUDGE_MAX_FINDINGS + 1)
    judged = []
    judge = sast.judge_findings
    monkeypatch.setattr(sast, "judge_findings", lambda reprs, *a, **k: judged.extend(reprs) or judge(reprs, *a, **k))
    hub.guard(answer=False)
    hub.elder()
    assert len(judged) == len(hub.candidates)
    assert hub.approved


def test_the_run_counts_itself_before_its_check_is_listed(hub, monkeypatch):
    """GitHub may list a posted check a moment later."""
    hub.elder()
    monkeypatch.setattr(secret_wait, "list_named_check_runs", lambda *a, **k: hub.checks[:-1])
    hub.guard()
    assert not hub.approved
    hub.guard(answer=False)
    assert len(hub.queue) == 1


def test_unreadable_runs_leave_each_guard_run_to_its_own_word(hub):
    hub.elder()
    hub.reads_fail = 3
    hub.guard()
    assert not hub.approved
    hub.reads_fail = 3
    hub.guard(answer=False)
    assert hub.asked() == 1
    assert hub.approved


def test_elder_gives_no_approval_when_the_checks_cannot_be_read(hub):
    hub.reads_fail = 3
    hub.elder()
    (review,) = hub.reviews
    assert review["state"] == "COMMENTED" and UNREAD_NOTE in review["body"]


def test_an_unreadable_second_read_withdraws_the_approval(hub, caplog):
    hub.after_approval = lambda: setattr(hub, "reads_fail", 3)
    with caplog.at_level("INFO"):
        hub.elder()
    assert [r["message"] for r in hub.reviews] == [UNREAD_NOTE]
    (row,) = [r for r in caplog.records if r.getMessage() == "elder_approval_withdrawn_red_ci"]
    assert row.reason == "checks_unread"


def test_one_failed_read_costs_no_approval(hub):
    hub.reads_fail = 2
    hub.after_approval = lambda: setattr(hub, "reads_fail", 2)
    hub.elder()
    assert hub.approved
    assert UNREAD_NOTE not in hub.reviews[0]["body"]


def test_a_waiting_check_that_does_not_land_fails_the_job(hub):
    hub.elder()
    hub.posts_fail = 2
    hub.guard()
    assert len(hub.checks) == 1
    hub.checks.clear()
    hub.posts_fail = 3
    with pytest.raises(RuntimeError, match="did not land"):
        hub.guard()
    assert not hub.approved


def test_a_verdict_that_does_not_land_fails_the_job_where_the_head_waited(hub):
    hub.elder()
    hub.guard()
    hub.posts_fail = 3
    with pytest.raises(RuntimeError, match="did not land"):
        hub.guard(answer=False)
    assert hub.queue == [] and not hub.approved
    # The queue runs the job again.
    hub.guard(answer=False)
    hub.asked()
    assert hub.approved


def test_a_verdict_that_does_not_land_is_a_logged_loss_where_nothing_waited(hub):
    hub.answer, hub.posts_fail = False, 3
    guard_dispatch.dispatch_guard_review(hub.payload(), blocking=True)
    assert hub.checks == [] and hub.queue == []


def test_a_failed_in_process_job_queues_one_more_and_no_further(enqueue_rerun, hub, monkeypatch):
    monkeypatch.setattr(store, "claim_delivery", lambda *a: True)
    hub.posts_fail = 3
    payload = async_dispatch._slim_payload(hub.payload())
    async_dispatch.run_guard_job({"delivery_id": "d", "payload": payload})
    (job,) = hub.queue
    assert (job["persona"], job["pr_number"]) == ("guard", 7)
    hub.queue.clear()

    # The queued job fails the same way: its message is retried by the queue,
    # a bounded number of times, and nothing new is queued.
    pr = hub.payload()["pull_request"]
    pr = {**pr, "state": "open", "draft": False, "base": {**pr["base"], "repo": {"id": 22}}}
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda i: True)
    monkeypatch.setattr(rerun, "_repo_on_installation", lambda *a: True)
    monkeypatch.setattr(rerun, "_fetch_current_pr", lambda *a: pr)
    monkeypatch.setattr(rerun, "get_repo_config", lambda *a: {})
    sent: list[dict] = []
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "https://sqs.example/rerun.fifo")
    monkeypatch.setattr(rerun, "_sqs", SimpleNamespace(send_message=lambda **k: sent.append(k)))
    enqueue_rerun(**job)
    message = {"Records": [{"eventSource": "aws:sqs", "body": sent[0]["MessageBody"]}]}
    hub.posts_fail = 3
    with pytest.raises(RuntimeError, match="did not land"):
        rerun.handle_rerun_jobs(message)
    assert hub.queue == [] and hub.checks == []
    # The next try lands, and the head waits.
    rerun.handle_rerun_jobs(message)
    hub.elder()
    assert len(hub.checks) == 1 and not hub.approved


@pytest.mark.parametrize("switch", ["is_persona_enabled", "is_elder_paused"])
def test_elder_is_not_asked_where_it_is_off_or_paused(hub, monkeypatch, switch):
    hub.guard()
    monkeypatch.setattr(guard_dispatch, switch, lambda *a, **k: switch == "is_elder_paused")
    hub.guard(answer=False)
    assert hub.queue == []


# --- engine:private and the payloads that carry it --------------------------


@pytest.mark.parametrize(("labels", "private"), [([{"name": "engine:private"}], True), ([], False)])
def test_guard_reads_the_engine_private_label(hub, labels, private):
    hub.candidates = (_OTHER,)
    hub.guard(labels=labels)
    assert [c.get("engine_private") for c in hub.contexts] == [private]
    assert all("body" not in c for c in hub.contexts)


def test_an_engine_private_pr_uses_the_in_cluster_judge_for_every_class(hub, monkeypatch):
    import llm_client

    hub.candidates = (_OTHER,)
    monkeypatch.setattr(sast, "judge_findings", llm_client.judge_findings)
    urls = []

    def post(url, **_kw):
        urls.append(url)
        raise httpx.ReadTimeout("silent")

    monkeypatch.setattr(httpx, "post", post)
    hub.guard(labels=[{"name": "engine:private"}])
    assert urls and all(url.startswith(_CAVE) for url in urls)


_LABELS = [{"name": "Engine:Private", "color": "ff0000"}, {"name": "hold"}]


def test_a_queued_review_carries_the_engine_private_label():
    payload = rerun._review_payload(
        install_id=1, owner="acme", repo_name="widgets", pr_number=7,
        pr={"head": {"sha": _HEAD}, "base": {"repo": {"id": 22}}, "labels": _LABELS},
    )
    assert payload["pull_request"]["labels"] == [{"name": "engine:private"}]


def test_guard_runs_whole_on_the_payload_of_the_in_process_path(hub, monkeypatch):
    monkeypatch.setattr(store, "claim_delivery", lambda *a: True)
    monkeypatch.setattr(store, "claim_review", lambda **k: True)
    slim = async_dispatch._slim_payload(hub.payload(labels=_LABELS))
    hub.elder()
    result = async_dispatch.run_guard_job({"delivery_id": "d", "payload": slim})
    assert result["result"] != "unhandled_error"
    assert not hub.approved
    assert [c.get("engine_private") for c in hub.contexts] == [True]


def test_only_the_apps_own_guard_runs_are_listed(monkeypatch):
    import github_checks_client as client

    asked = []

    def get(_url, *, params, **_kw):
        asked.append(params)
        page = [{"id": i} for i in range(100 if params["page"] == 1 else 3)]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"check_runs": page})

    monkeypatch.setattr(client.httpx, "get", get)
    runs = client.list_named_check_runs("tok", "acme", "widgets", _HEAD, name="Grug - Guard", app_id="1")
    assert len(runs) == 103
    assert {(p["app_id"], p["check_name"], p["filter"]) for p in asked} == {("1", "Grug - Guard", "all")}
