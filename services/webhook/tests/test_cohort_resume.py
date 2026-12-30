"""A re-run of a private review on the same head carries on where the last
pass stopped (#2342).

Seams: `review_diff` with the model provider replaced at `httpx.post` and an
in-memory store in place of Postgres, then the rendered check summary and the
queue's lifecycle decision. The Postgres store has its own tests against a real
database in `services/api/tests/test_pg_stores.py`.
"""
from __future__ import annotations

import json
import sys
import time

import httpx
import pytest

import llm_client as lc
import model_availability as availability
from adapters import pg_cohort_store
from adapters.pg_cohort_store import CohortStoreUnavailable
from best_practices import Practice, practices_block
from cohort_resume import CohortResume, _dump, _restore
from llm_client import Backend, Hunk, LlmReviewResponse, cohort_resume_scope, review_diff
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.degraded_gate import RERUN_SCHEDULED_MARKER
from personas.code_reviewer.judge import RefuteOutcome
from review_evidence import assemble_evidence
from review_lifecycle import ReviewResult, rerun_pending

FILES = ("alpha/a.py", "beta/b.py", "gamma/c.py")
CONTEXT = {
    "repo": "o/r", "pr_number": 7, "repo_private": True, "title": "t", "body": "b",
    "head_sha": "h" * 40, "base_sha": "b" * 40, "pr_base_sha": "b" * 40,
}


class Store:
    """The store's contract: rows by key, last write wins."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def load(self, keys):
        return {key: json.loads(json.dumps(self.rows[key])) for key in keys if key in self.rows}

    def save(self, key, data) -> None:
        self.rows[key] = data


class Model:
    """The self-hosted model. A prompt whose diff holds a path in `down`
    fails; any other gets one finding per path, or none for `clean` paths."""

    def __init__(self, down=(), clean=(), severity="low") -> None:
        self.down, self.clean, self.severity = set(down), set(clean), severity
        self.asked: list[str] = []

    def __call__(self, _url, **kwargs):
        prompt = kwargs["json"]["messages"][1]["content"]
        paths = [path for path in FILES if f"### {path}\n" in prompt]
        self.asked.extend(paths)
        if self.down.intersection(paths):
            return httpx.Response(500, text="down")
        findings = [
            {"path": path, "line": 1, "rule": "lost-error", "severity": self.severity,
             "message": f"The error in {path} is lost."}
            for path in paths if path not in self.clean
        ]
        return httpx.Response(200, json={
            "model": "served-model",
            "choices": [{"message": {"role": "assistant", "content": json.dumps({"findings": findings})}}],
            "usage": {"prompt_tokens": 9_000, "completion_tokens": 400},
        })


@pytest.fixture(autouse=True)
def _self_hosted(monkeypatch):
    for name in (
        "_repo_learnings_block", "_repo_guidelines_block", "_team_practices_block", "_few_shot_block",
    ):
        monkeypatch.setattr(lc, name, lambda *_a, **_kw: "")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test:8080")
    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", "model-a")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_FILES", "1")


@pytest.fixture
def run(monkeypatch):
    """One pass: `run(store, model, **context)` -> (response, resume).
    `bodies` gives a file its own hunk, `evidence` the whole-file, cross-file,
    CI and docs sections."""
    def _run(store, model, *, body="+value = call()", scope="", job="", bodies=None, evidence=None, **context):
        monkeypatch.setattr(httpx, "post", model)
        resume = CohortResume(load=store.load, save=store.save, scope=scope, job=job)
        hunks = [Hunk(path=path, body=f"@@ -1 +1 @@\n{(bodies or {}).get(path, body)}") for path in FILES]
        with cohort_resume_scope(resume):
            out = review_diff(
                assemble_evidence(hunks, pr_context={**CONTEXT, **context}, **(evidence or {})),
                installation_id=2,
            )
        return out, resume
    return _run


def test_a_second_pass_asks_only_for_the_cohorts_the_first_did_not_complete(run) -> None:
    store = Store()
    first, _ = run(store, Model(down={"beta/b.py"}))
    assert first.error.startswith("partial review:")

    second_model = Model()
    second, _ = run(store, second_model)

    assert second_model.asked == ["beta/b.py"]
    assert second.kind == "reviewed" and second.error == ""
    assert second.coverage.complete and second.coverage.reused_cohorts == 2
    assert {finding.path for finding in second.findings} == set(FILES)


def test_a_finding_survives_the_store_whole(run) -> None:
    """Expected: the finding the first pass returned, as the judge and the
    verdict read every field of it."""
    store = Store()
    first, _ = run(store, Model(severity="high"))
    second, _ = run(store, Model())
    assert first.findings and second.findings == first.findings
    assert (second.backend_used, second.models_used) == (first.backend_used, first.models_used)


def test_a_kept_part_still_says_that_it_was_asked_twice() -> None:
    kept = LlmReviewResponse(
        kind="reviewed", backend_used=Backend.CAVE, model_name="m", second_look=True,
    )
    row = json.loads(json.dumps(_dump(kept)))
    assert _restore(row).second_look
    del row["second_look"]  # stored before the field existed
    assert not _restore(row).second_look


def test_a_review_with_every_cohort_kept_asks_no_model(run) -> None:
    store = Store()
    run(store, Model())
    model = Model()
    out, resume = run(store, model)
    assert model.asked == [] and out.coverage.reused_cohorts == len(FILES)
    assert resume.stalled


@pytest.mark.parametrize("change", [
    {"repo": "o/other"}, {"pr_number": 8}, {"installation_id": 3}, {"scope": "forced:1.0"},
    {"title": "another title"}, {"body": "another description"},
    {"linked_issue_context": "### LINKED ISSUE\nanother box"},
    {"evidence": {"cross_file_contents": {"lib/caller.py": "1: call()"}}},
    {"evidence": {"repo_docs_context": "another rule"}},
    {"evidence": {"runtime_context": "12 errors"}},
], ids=lambda change: next(iter(change.get("evidence") or change)))
def test_any_difference_that_can_decide_the_answer_is_a_miss(run, change) -> None:
    """The ticket's list (#2344): whose pull request it is and every section
    of the prompt that is evidence, plus a forced review's own scope (#2268).
    Expected: every file is asked."""
    store = Store()
    run(store, Model())
    model = Model()
    out, _ = run(store, model, **change)
    assert sorted(model.asked) == sorted(FILES) and out.coverage.reused_cohorts == 0


def test_an_unchanged_ticket_counts_no_part_as_read_with_an_earlier_text(run, caplog) -> None:
    store, same = Store(), {"job": "m1", "linked_issue_context": _TICKET}
    run(store, Model(), **same)
    with caplog.at_level("INFO"):
        run(store, Model(), **same)
    resumed = [r for r in caplog.records if r.message == "elder_cohorts_resumed"]
    assert [(r.reused, r.reused_by_job) for r in resumed] == [(3, 0)]


def test_the_shas_alone_do_not_cost_a_part(run) -> None:
    """A sha names the content; the content itself is in the key (#2344)."""
    store = Store()
    run(store, Model())
    model = Model()
    out, _ = run(store, model, head_sha="c" * 40, base_sha="d" * 40, pr_base_sha="d" * 40)
    assert model.asked == [] and out.coverage.reused_cohorts == len(FILES)


_TICKET = "### LINKED ISSUE\n#5 criterion 1 [open]: It adds."
_NEIGHBOUR = {"cross_file_contents": {"lib/caller.py": "1: call()"}}


@pytest.mark.parametrize("later", [
    {"linked_issue_context": f"{_TICKET}\n#5 criterion 2 [open]: It runs live."},
    {"linked_issue_context": _TICKET.replace("[open]", "[ticked]")},
    {"linked_issue_context": ""},
    {"evidence": {}},
], ids=["a new box", "a ticked box", "the ticket was not read", "the neighbour was not read"])
def test_the_next_pass_of_a_job_keeps_what_the_first_one_finished(run, later, caplog) -> None:
    """A review that ends in one pass reads the ticket and the neighbour files
    once, so a review of several passes does as well."""
    store, first = Store(), {"job": "m1", "linked_issue_context": _TICKET, "evidence": _NEIGHBOUR}
    run(store, Model(down={"beta/b.py"}), **first)
    model = Model()
    caplog.clear()
    with caplog.at_level("INFO"):
        out, _ = run(store, model, **{**first, **later})
    assert model.asked == ["beta/b.py"]
    resumed = [r for r in caplog.records if r.message == "elder_cohorts_resumed"]
    assert [(r.reused, r.reused_by_job) for r in resumed] == [(2, 2)]
    assert out.coverage.complete and out.coverage.reused_cohorts == 2


@pytest.mark.parametrize("change", [
    {"head_sha": "c" * 40}, {"body": "another description"}, {"title": "another title"},
    {"scope": "forced:1.0"}, {"head_sha": ""}, {"job": "m2"}, {"job": ""},
], ids=["push", "description", "title", "forced", "no head", "a command", "no job"])
def test_a_new_box_is_read_by_every_new_review(run, change) -> None:
    store = Store()
    run(store, Model(), job="m1", linked_issue_context=_TICKET)
    model = Model()
    ticket = f"{_TICKET}\n#5 criterion 2 [open]: It runs live."
    run(store, model, **{"job": "m1", "linked_issue_context": ticket, **change})
    assert sorted(model.asked) == sorted(FILES)


@pytest.mark.parametrize("later", [
    {"linked_issue_context": f"{_TICKET}\n#6 criterion 1 [open]: Another ticket."},
    {"evidence": {"cross_file_contents": {"lib/caller.py": "1: call()", "lib/other.py": "1: call()"}}},
], ids=["another ticket", "another neighbour"])
def test_a_part_that_was_shown_less_is_reviewed_again(run, later) -> None:
    store, first = Store(), {"job": "m1", "linked_issue_context": _TICKET, "evidence": _NEIGHBOUR}
    run(store, Model(), **first)
    model = Model()
    run(store, model, **{**first, **later})
    assert sorted(model.asked) == sorted(FILES)


def test_a_part_kept_before_it_said_what_it_was_shown_is_reviewed_again(run) -> None:
    store = Store()
    run(store, Model(), job="m1", linked_issue_context=_TICKET)
    for row in store.rows.values():
        row.pop("shown", None)
    model = Model()
    run(store, model, job="m1", linked_issue_context=_TICKET.replace("[open]", "[ticked]"))
    assert sorted(model.asked) == sorted(FILES)


def test_a_push_costs_only_the_part_it_touches(run) -> None:
    store = Store()
    run(store, Model())
    model = Model()
    out, _ = run(store, model, head_sha="c" * 40, bodies={"beta/b.py": "+value = fixed()"})
    assert model.asked == ["beta/b.py"] and out.coverage.reused_cohorts == 2


def test_a_whole_file_change_costs_only_the_part_that_shows_it(run) -> None:
    store = Store()
    run(store, Model(), evidence={"file_contents": {"beta/b.py": "value = call()\n", "gamma/c.py": "x = 1\n"}})
    model = Model()
    run(store, model, evidence={"file_contents": {"beta/b.py": "value = call()\ny = 2\n", "gamma/c.py": "x = 1\n"}})
    assert model.asked == ["beta/b.py"]


def test_another_changed_file_costs_every_part(run, monkeypatch) -> None:
    """The review map tells each part which files the pull request changes, and
    the part is asked to reason about them."""
    store = Store()
    run(store, Model())
    files = (*FILES, "delta/d.py")
    monkeypatch.setattr(sys.modules[__name__], "FILES", files)
    model = Model()
    run(store, model)
    assert sorted(model.asked) == sorted(files)


def test_a_changed_diff_a_changed_rule_or_another_model_is_a_miss(run, monkeypatch) -> None:
    store = Store()
    run(store, Model())
    model = Model()
    run(store, model, body="+value = other()")
    assert sorted(model.asked) == sorted(FILES)

    monkeypatch.setattr(lc, "_team_practices_block", lambda *_a: "A new team rule.")
    model = Model()
    run(store, model)
    assert sorted(model.asked) == sorted(FILES)

    monkeypatch.setenv("GRUG_CAVE_REVIEW_MODEL", "model-b")
    model = Model()
    run(store, model)
    assert sorted(model.asked) == sorted(FILES)


@pytest.mark.parametrize(("later", "asked"), [
    ([("null-deref", "b", 12, [9, 7]), ("doc-drift", "a", 13, [8])], ()),
    ([("null-deref", "b", 12, [9, 7]), ("injection", "c", 13, [9])], FILES),
], ids=["counts, order and examples moved", "another kind of finding"])
def test_only_another_kind_of_finding_in_the_practices_costs_a_part(run, monkeypatch, later, asked) -> None:
    """The practices are counted again with every verdict in the repository.
    What they ask for is the kinds of findings; the counts, the order and the
    newest example of a kind do not cost a finished part."""
    def practices(rows):
        block = practices_block([Practice(*row, last_pr=max(row[3])) for row in rows])
        monkeypatch.setattr(lc, "_team_practices_block", lambda *_a: block)

    practices([("doc-drift", "a", 12, [8, 7]), ("null-deref", "a", 11, [7])])
    store = Store()
    run(store, Model())
    practices(later)
    model = Model()
    run(store, model)
    assert sorted(model.asked) == sorted(asked)


def test_a_store_that_fails_means_a_full_pass(run) -> None:
    class Broken(Store):
        calls = 0

        def load(self, keys):
            self.calls += 1
            raise CohortStoreUnavailable("read")

        def save(self, key, data):
            raise AssertionError("a store that failed is not asked again in this pass")

    store, model = Broken(), Model(down={"beta/b.py"})
    out, resume = run(store, model)
    assert set(model.asked) == set(FILES) and store.calls == 1
    assert out.error.startswith("partial review:")
    assert not resume.progressed and not resume.stalled


def test_a_store_that_cannot_write_does_not_count_as_progress(run) -> None:
    class ReadOnly(Store):
        def save(self, key, data):
            raise CohortStoreUnavailable("write")

    out, resume = run(ReadOnly(), Model())
    assert out.kind == "reviewed" and out.error == ""
    assert not resume.progressed and not resume.stalled


def test_an_unreadable_row_is_reviewed_again(run) -> None:
    store = Store()
    run(store, Model())
    broken = next(iter(store.rows))
    store.rows[broken] = {"findings": "text"}
    model = Model()
    out, _ = run(store, model)
    assert len(model.asked) == 1 and out.error == "" and out.coverage.reused_cohorts == 2


def test_a_pass_that_completes_nothing_new_is_stalled_and_still_partial(run) -> None:
    store, down = Store(), {"beta/b.py"}
    _, first = run(store, Model(down=down))
    out, second = run(store, Model(down=down))
    assert first.progressed and not first.stalled
    assert second.stalled and not second.progressed
    assert out.error.startswith("partial review:") and not out.coverage.complete


def test_the_file_split_keeps_its_finished_chunks(run, monkeypatch) -> None:
    """Two cohorts of two files fail whole and are reviewed file by file. The
    next pass splits only the second one, asks only for the file that failed,
    and the pass after that asks for nothing."""
    files = ("alpha/a.py", "alpha/b.py", "beta/c.py", "beta/d.py")
    monkeypatch.setattr(sys.modules[__name__], "FILES", files)
    monkeypatch.setenv("GRUG_REVIEW_COHORT_FILES", "2")

    class WholeFails(Model):
        def __call__(self, url, **kwargs):
            prompt = kwargs["json"]["messages"][1]["content"]
            paths = tuple(path for path in files if f"### {path}\n" in prompt)
            if len(paths) > 1:
                self.asked.append(paths)
                return httpx.Response(500, text="too large")
            return super().__call__(url, **kwargs)

    store = Store()
    first, _ = run(store, WholeFails(down={"beta/d.py"}))
    assert first.error.startswith("partial review:")
    model = WholeFails()
    second, _ = run(store, model)
    assert set(model.asked) == {("beta/c.py", "beta/d.py"), "beta/d.py"}
    assert second.error == "" and {finding.path for finding in second.findings} == set(files)

    model = WholeFails()
    third, _ = run(store, model)
    assert model.asked == [] and third.error == ""


def test_a_resumed_review_plans_every_cohort(run, monkeypatch) -> None:
    """The cap on cohorts is what one pass can run. Expected: three files, one
    per cohort, all planned, though the cap says two."""
    monkeypatch.setenv("GRUG_REVIEW_MAX_COHORTS", "2")
    out, _ = run(Store(), Model())
    assert out.coverage.total_cohorts == 3 and out.coverage.complete


def test_a_private_cohort_holds_no_time_back_for_the_lane(monkeypatch) -> None:
    """Fifteen cohorts share the 700 second budget: 46.7 seconds each. The
    lane's 60 second reserve cut every one to the 30 second minimum, though a
    private review never asks the lane. The floor is the 60 seconds a cohort
    must have left to start."""
    monkeypatch.setattr(lc, "_subscription_lane_can_answer", lambda: True)
    now = 1_000.0
    monkeypatch.setattr(lc.time, "monotonic", lambda: now)

    def rung(**options) -> float:
        with lc._review_deadline(now + 700), lc._cohort_share(0, 15, **options):
            return lc._RUNG_DEADLINE.get() - now

    assert rung() == 30.0
    assert rung(lane_asked=False) == pytest.approx(700 / 15)
    assert rung(lane_asked=False, floor_seconds=60.0) == 60.0


_REAL_MONOTONIC = time.monotonic


class SlowModel(Model):
    """A model that takes `seconds` for each answer, on a clock of its own. A
    caller that gives it less time waits that long and gets nothing."""

    def __init__(self, monkeypatch, seconds: float) -> None:
        super().__init__()
        # From the real time: a pass reads its own start from the real clock.
        self.now, self.seconds, self.cut = _REAL_MONOTONIC(), seconds, 0
        monkeypatch.setattr(lc.time, "monotonic", lambda: self.now)

    def __call__(self, url, **kwargs):
        timeout = kwargs["timeout"]
        limit = getattr(timeout, "read", timeout)
        if limit < self.seconds:
            self.now += limit
            self.cut += 1
            raise httpx.ReadTimeout("cut")
        self.now += self.seconds
        return super().__call__(url, **kwargs)


def test_a_part_that_is_started_gets_the_time_to_finish(run, monkeypatch) -> None:
    """Three parts of 150 seconds and 400 seconds a pass. Shared evenly, each
    got 133 seconds, so every part was cut and the pass finished none. Now a
    pass starts only what it can finish, and the next one takes the rest."""
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "400")
    store = Store()

    model = SlowModel(monkeypatch, 150)
    first, resume = run(store, model)
    assert resume.progressed and model.cut == 0
    assert first.coverage.completed_cohorts == 2 and not first.coverage.complete

    model = SlowModel(monkeypatch, 150)
    second, _ = run(store, model)
    assert model.cut == 0 and len(model.asked) == 1
    assert second.error == "" and second.coverage.complete


# --- the dispatch: publish, wait or approve ---------------------------------

HEAD, BASE = "h" * 40, "b" * 40
DIFF = "".join(
    f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old = call()\n+value = call()\n"
    for path in FILES
)


@pytest.fixture
def review(monkeypatch):
    """One delivery of a private pull request's review through the dispatch.
    GitHub is replaced at the publish calls and the judge keeps every finding.
    `review(store, model, delivery=N)` -> (result, checks, reviews)."""
    for module in (cr_dispatch, review_publish):
        monkeypatch.setattr(module, "with_install_token_retry", lambda _inst, fn: fn("token"))
    monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *_a: [])
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *_a, **_kw: ())
    monkeypatch.setattr(cr_dispatch, "refute_with_outcome", lambda *_a: RefuteOutcome((), frozenset()))
    monkeypatch.setattr(
        httpx, "get", lambda *_a, **_kw: httpx.Response(200, text=DIFF, request=httpx.Request("GET", "http://t")),
    )

    def _review(store, model, *, delivery=1, **payload):
        checks, reviews = [], []
        monkeypatch.setattr(httpx, "post", model)
        monkeypatch.setattr(pg_cohort_store, "load_cohorts", store.load)
        monkeypatch.setattr(pg_cohort_store, "save_cohort", store.save)
        monkeypatch.setattr(
            cr_dispatch, "post_check_run",
            lambda *_a, result=None, **_kw: checks.append(result or _a[3]) or {"id": 1},
        )
        monkeypatch.setattr(
            cr_dispatch, "post_review", lambda *_a, result, **_kw: reviews.append(result) or {"id": 2},
        )
        result = cr_dispatch.dispatch_code_review({
            "action": "opened", "installation": {"id": 11},
            "repository": {"id": 22, "name": "r", "owner": {"login": "o"}, "private": True},
            "pull_request": {
                "number": 7, "head": {"sha": HEAD}, "base": {"sha": BASE},
                "title": "t", "body": "b", "user": {"login": "alice"},
            },
            **payload,
        }, blocking=True, rerun_pending=rerun_pending(delivery))
        return result, checks, reviews
    return _review


def test_a_partial_pass_waits_for_the_next_which_approves_with_every_cohort(review) -> None:
    store, clean = Store(), FILES
    result, _, reviews = review(store, Model(down={"beta/b.py"}, clean=clean))
    assert result["rerun_scheduled"] == "true" and reviews == []

    model = Model(clean=clean)
    result, checks, reviews = review(store, model, delivery=2)
    assert model.asked == ["beta/b.py"] and result["result"] == "pass"
    assert [posted.event for posted in reviews] == ["APPROVE"]
    assert "3/3 cohorts completed; reused from an earlier pass: 2." in checks[-1].summary


def test_checks_that_finish_between_two_passes_cost_no_part(review, monkeypatch) -> None:
    """The live run of #2344: the CI block grew between two passes on one head
    and every finished part was reviewed again."""
    store = Store()
    review(store, Model(down={"beta/b.py"}, clean=FILES))
    monkeypatch.setattr(cr_dispatch, "list_check_runs_for_ref", lambda *_a: [
        {"name": "tests", "status": "completed", "conclusion": "success"},
        {"name": "lint", "status": "completed", "conclusion": "failure"},
    ])
    model = Model(clean=FILES)
    review(store, model, delivery=2)
    assert model.asked == ["beta/b.py"]


def test_a_pass_the_budget_cut_short_waits_when_it_made_progress(review, monkeypatch) -> None:
    """No model failed, so this is not an outage: it used to publish the
    partial review and end the asked-for re-run there."""
    monkeypatch.setattr(lc, "_remaining_staged_budget_s", lambda *_a: 0.0)
    model = Model(clean=FILES)
    result, _, reviews = review(Store(), model)
    assert model.asked == ["alpha/a.py"]
    assert result["rerun_scheduled"] == "true" and reviews == []


def test_a_pass_that_adds_nothing_publishes_and_ends_the_re_runs(review) -> None:
    store, down = Store(), {"beta/b.py"}
    review(store, Model(down=down, clean=FILES))
    result, checks, reviews = review(store, Model(down=down, clean=FILES), delivery=2)
    assert result["degraded_reason"] == "partial_review" and "rerun_scheduled" not in result
    assert not ReviewResult.from_dispatch(result, rerun_ahead=True).rerun_scheduled
    assert checks[-1].conclusion == "failure"
    assert "APPROVE" not in [posted.event for posted in reviews]


def test_the_last_delivery_publishes_the_partial_review_it_has(review) -> None:
    """The queue's own bound, four deliveries, ends the re-runs even when a
    pass still makes progress."""
    result, checks, reviews = review(Store(), Model(down={"beta/b.py"}, clean=FILES), delivery=4)
    assert result["degraded_reason"] == "partial_review" and "rerun_scheduled" not in result
    assert checks[-1].conclusion == "failure"
    assert "APPROVE" not in [posted.event for posted in reviews]


def test_a_blocking_finding_from_an_earlier_pass_still_blocks(review) -> None:
    store = Store()
    review(store, Model(down={"beta/b.py"}, clean={"gamma/c.py"}, severity="critical"))
    result, checks, reviews = review(store, Model(clean=FILES), delivery=2)
    assert "degraded_reason" not in result and checks[-1].conclusion == "failure"
    assert [posted.event for posted in reviews] == ["REQUEST_CHANGES"]
    assert [comment.path for comment in reviews[0].comments] == ["alpha/a.py"]


def test_a_security_pass_out_of_time_gets_one_more_pass(review, monkeypatch) -> None:
    """The code-only pass runs after every cohort and an unfinished one is
    never approved. The pass that completes the cohorts earns a re-run; one
    that completes none publishes, so an unanswered security pass ends."""
    monkeypatch.setattr(
        cr_dispatch, "_review_additional_lineages",
        lambda _run, _diff, _evidence, _voice, _response, evaluation: (evaluation, "security pass unfinished", ""),
    )
    store = Store()
    result, _, reviews = review(store, Model(clean=FILES))
    assert result["rerun_scheduled"] == "true" and reviews == []
    model = Model(clean=FILES)
    result, _, reviews = review(store, model, delivery=2)
    assert model.asked == [] and "rerun_scheduled" not in result
    assert [posted.event for posted in reviews] == ["COMMENT"]


def _blocks(down=()) -> Model:
    """A model whose findings block, in every file but gamma/c.py."""
    return Model(down=down, severity="critical", clean={"gamma/c.py"})


def _paths(reviews) -> list[str]:
    return [comment.path for posted in reviews for comment in posted.comments]


def test_a_partial_review_that_blocks_posts_its_findings_and_goes_on(review) -> None:
    """The live run of #2345: the first pass posted a blocking finding and the
    job ended there. Expected: the finding is posted and the check goes back to
    pending with the marker the redelivery reads. A degraded review is a
    comment, never a verdict (ADR-0023)."""
    result, checks, reviews = review(Store(), _blocks(down={"beta/b.py"}))
    assert [posted.event for posted in reviews] == ["COMMENT"]
    assert _paths(reviews) == ["alpha/a.py"]
    assert [check.status for check in checks] == ["completed", "in_progress"]
    assert RERUN_SCHEDULED_MARKER in checks[-1].summary
    assert "found nothing blocking" not in checks[-1].summary
    assert (result["result"], result["rerun_scheduled"]) == ("skipped", "true")


def test_the_next_delivery_posts_only_what_the_first_one_did_not(review, monkeypatch) -> None:
    """#2345: the second delivery asks for the part that is left, repeats no
    comment, and gives the verdict of the completed review."""
    store = Store()
    _, _, reviews = review(store, _blocks(down={"beta/b.py"}))
    posted = [
        {"path": comment.path, "line": comment.line, "body": comment.body}
        for comment in reviews[0].comments
    ]
    monkeypatch.setattr(httpx, "get", lambda url, **_kw: httpx.Response(
        200, request=httpx.Request("GET", url),
        **({"json": posted} if url.endswith("/comments") else {"text": DIFF}),
    ))
    model = _blocks()
    result, checks, reviews = review(store, model, delivery=2, action="rerun")
    assert model.asked == ["beta/b.py"]
    assert "rerun_scheduled" not in result
    assert _paths(reviews) == ["beta/b.py"]
    assert [posted.event for posted in reviews] == ["REQUEST_CHANGES"]
    assert [(check.status, check.conclusion) for check in checks] == [("completed", "failure")]


@pytest.mark.parametrize(("delivery", "first"), [(2, {"beta/b.py"}), (4, set(FILES))], ids=["stalled", "last"])
def test_a_partial_review_that_blocks_ends_without_progress_or_deliveries(review, delivery, first) -> None:
    """`first` is what the first pass could not finish: with only beta/b.py
    left, the second pass adds nothing. The fourth delivery is the queue's
    last, so it ends even with progress."""
    store = Store()
    review(store, Model(down=first, severity="critical"))
    result, checks, _ = review(store, Model(down={"beta/b.py"}, severity="critical"), delivery=delivery)
    assert result["degraded_reason"] == "partial_review" and "rerun_scheduled" not in result
    assert not ReviewResult.from_dispatch(result, rerun_ahead=delivery < 4).rerun_scheduled
    assert [(check.status, check.conclusion) for check in checks] == [("completed", "failure")]


def test_a_partial_review_that_blocks_ends_when_the_store_is_away(review) -> None:
    """Nothing was kept, so another pass would start from zero and post the
    same findings: the published review ends the run, as before #2342."""
    class Away(Store):
        def load(self, keys):
            raise CohortStoreUnavailable("read")

    result, checks, _ = review(Away(), Model(down={"beta/b.py"}, severity="critical"))
    assert "rerun_scheduled" not in result and "resume_stalled" not in result
    assert [(check.status, check.conclusion) for check in checks] == [("completed", "failure")]


def test_a_check_that_cannot_go_back_to_pending_ends_the_run(review, monkeypatch) -> None:
    """The redelivery reads the pending check. Without it the published review
    is this job's answer, so no re-run may be promised."""
    monkeypatch.setattr(cr_dispatch, "_post_rerun_pending", lambda *_a, **_kw: False)
    result, _, reviews = review(Store(), Model(down={"beta/b.py"}, severity="critical"))
    assert [posted.event for posted in reviews] == ["COMMENT"]
    assert "rerun_scheduled" not in result


def test_a_store_that_fails_never_approves_a_partial_review(review) -> None:
    class Down(Store):
        def load(self, keys):
            raise CohortStoreUnavailable("read")

    model = Model(down={"beta/b.py"}, clean=FILES)
    _, _, reviews = review(Down(), model, delivery=4)
    assert set(model.asked) == set(FILES)
    assert "APPROVE" not in [posted.event for posted in reviews]


def test_a_forced_review_resumes_only_its_own_passes(review) -> None:
    store = Store()
    review(store, Model(clean=FILES))
    forced = {"forced": True, "forced_at": 5.0}
    first = Model(down={"beta/b.py"}, clean=FILES)
    review(store, first, **forced)
    assert set(first.asked) == set(FILES)
    second = Model(clean=FILES)
    review(store, second, delivery=2, **forced)
    assert second.asked == ["beta/b.py"]


def test_a_box_added_between_two_deliveries_costs_no_part_and_a_command_reads_it(review, monkeypatch) -> None:
    ticket = [_TICKET]
    monkeypatch.setattr(
        cr_dispatch, "_attach_linked_issue_context",
        lambda pr_context, **_kw: bool(pr_context.update(linked_issue_context=ticket[-1])) or True,
    )
    store = Store()
    review(store, Model(down={"beta/b.py"}, clean=FILES), queue_message_id="m1")
    ticket.append(f"{_TICKET}\n#5 criterion 2 [open]: It runs live.")
    second = Model(clean=FILES)
    review(store, second, delivery=2, queue_message_id="m1")
    assert second.asked == ["beta/b.py"]
    command = Model(clean=FILES)
    review(store, command, queue_message_id="m2")
    # The second pass read beta/b.py with the new box already.
    assert sorted(command.asked) == ["alpha/a.py", "gamma/c.py"]


def test_a_public_review_keeps_nothing(review) -> None:
    store = Store()
    review(store, Model(clean=FILES), repository={
        "id": 22, "name": "r", "owner": {"login": "o"}, "private": False,
    })
    assert store.rows == {}


PUBLIC = {"id": 22, "name": "r", "owner": {"login": "o"}, "private": False}


def test_a_public_review_too_large_for_one_pass_goes_on_in_the_next(review, monkeypatch) -> None:
    """A public pull request of eleven parts read the same ten on every pass
    and never got a verdict. Here three parts and a limit of two. The second
    part fails in the first pass, so the second pass owes that one alone."""
    monkeypatch.setenv("GRUG_REVIEW_MAX_COHORTS", "2")
    store = Store()
    result, _, reviews = review(store, Model(down={"beta/b.py"}, clean=FILES), repository=PUBLIC)
    assert result["rerun_scheduled"] == "true" and reviews == []

    model = Model(clean=FILES)
    result, _, reviews = review(store, model, delivery=2, repository=PUBLIC)
    assert model.asked == ["beta/b.py"] and result["result"] == "pass"
    assert [posted.event for posted in reviews] == ["APPROVE"]


def test_a_public_part_that_never_answers_is_never_approved(review, monkeypatch) -> None:
    """Going on is no shortcut: the verdict still needs every part."""
    monkeypatch.setenv("GRUG_REVIEW_MAX_COHORTS", "2")
    store = Store()
    for delivery in (1, 2):
        result, checks, reviews = review(
            store, Model(down={"beta/b.py"}, clean=FILES), delivery=delivery, repository=PUBLIC,
        )
    assert result["degraded_reason"] == "partial_review" and checks[-1].conclusion == "failure"
    assert "APPROVE" not in [posted.event for posted in reviews]


def test_a_public_review_that_fits_one_pass_is_read_anew(review) -> None:
    """A second look at a normal public change asks for every part again."""
    store = Store()
    review(store, Model(clean=FILES), repository=PUBLIC)
    again = Model(clean=FILES)
    review(store, again, repository=PUBLIC)
    assert sorted(again.asked) == sorted(FILES)


def test_a_public_part_answers_for_no_other_pull_request(review, monkeypatch) -> None:
    """Anybody can open a public pull request. The same files with the same
    lines under another number are read from the start."""
    monkeypatch.setenv("GRUG_REVIEW_MAX_COHORTS", "2")
    store = Store()
    review(store, Model(clean=FILES), repository=PUBLIC)
    other = Model(clean=FILES)
    review(store, other, repository=PUBLIC, pull_request={
        "number": 8, "head": {"sha": HEAD}, "base": {"sha": BASE},
        "title": "t", "body": "b", "user": {"login": "mallory"},
    })
    assert store.rows and sorted(other.asked) == sorted(FILES)
