"""What Grug writes in a review in a public repo names nothing private."""

import json
from datetime import datetime, timezone

import autofix
import github_app_auth
import github_checks_client as checks
import github_reviews_client as reviews
import http_pool
import httpx
import interactive
import learn_job
import operator_alert
import public_text
import pytest
from personas import board_client
from personas.code_reviewer import carry_forward, dispatch, living_review
from personas.guard import dep_watch, hygiene_watch
from personas.pulse import comment_nudge
from personas.sentinel import webhook_dispatch as sentinel
from personas.tpm import issue_dor, ticket_compliance_run as chief

HOST = "usr" + "-demo-gpu-box1"
SHA = "a" * 40
FENCE = "`" * 3


class _GitHub:
    """Answers every request of the pool and keeps what is written."""

    def __init__(self, private):
        self.private, self.asked, self.sent = private, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.asked.append(request.url.path)
            if self.private is None:
                return httpx.Response(500)
            if request.url.path.endswith("/comments"):
                return httpx.Response(200, json=[])
            return httpx.Response(200, json={"private": self.private})
        self.sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": 1})


@pytest.fixture
def github(monkeypatch):
    def build(private=False):
        said = _GitHub(private)
        client = httpx.Client(transport=httpx.MockTransport(said))
        for verb in ("get", "post", "put", "patch"):
            monkeypatch.setattr(httpx, verb, getattr(client, verb))
        public_text._known.clear()
        return said
    yield build
    http_pool.reset_clients_for_tests()
    public_text._known.clear()


def _review(text):
    reviews.post_review("tok", "o", "r", pull_number=7, result=reviews.ReviewResult(
        commit_id=SHA, event="COMMENT", body=text,
        comments=(reviews.InlineComment(path="a.py", line=3, body=text),)))


def _check(text):
    return checks.CheckRunResult(name="Grug - Elder", head_sha=SHA, status="completed", conclusion="success",
                                 title=text, summary=text, text=text)


def _hygiene(text, existing):
    hygiene_watch._write_report("tok", 1, "o", "r", [], existing, dead_ref_configured=True)


def _dependencies(text, existing=None):
    dep_watch.existing = existing
    assert dep_watch.run_dep_watch_for_install("tok", 1, [{"id": 1, "full_name": "o/r"}]) == (1, 0)


def _alert(text):
    operator_alert._write_issue(("o", "r"), "spark", 401, datetime(2026, 12, 6, tzinfo=timezone.utc), {"since": 0})


def _says(monkeypatch, text):
    """Put `text` where each report takes its words from."""
    monkeypatch.setattr(hygiene_watch, "_report_body", lambda *_a, **_k: text)
    monkeypatch.setattr(dep_watch, "_report_body", lambda *_a, **_k: text)
    monkeypatch.setattr(dep_watch, "existing", None, raising=False)
    monkeypatch.setattr(dep_watch, "_existing_report", lambda *_a: dep_watch.existing)
    monkeypatch.setattr(dep_watch, "get_repo_config", lambda *_a: {"dep_watch_enabled": True})
    monkeypatch.setattr(dep_watch, "claim_dep_watch_report", lambda *_a: True)
    monkeypatch.setattr(dep_watch, "_discover_manifests", lambda *_a: ["requirements.txt"])
    monkeypatch.setattr(dep_watch, "_fetch_manifest", lambda *_a: "sick==1.0\n")
    monkeypatch.setattr(dep_watch, "audit_deps", lambda *_a, **_k: {("sick", "1.0"): ["X-1"]})
    monkeypatch.setattr(issue_dor, "advisory_markdown", lambda *_a: text)
    monkeypatch.setattr(operator_alert, "_body", lambda *_a: text)
    monkeypatch.setattr(operator_alert, "_find_issue", lambda *_a: None)
    monkeypatch.setattr(operator_alert, "_repo_installation", lambda *_a: 1)
    monkeypatch.setattr("adapters.install_store.claim_operator_alert", lambda *_a: True)
    monkeypatch.setattr("adapters.install_store.backend_streak_is_over", lambda *_a: False)
    for where in (learn_job, github_app_auth):
        monkeypatch.setattr(where, "with_install_token_retry", lambda _i, fn, **_k: fn("tok"))


WRITERS = {
    "review": _review,
    "review body": lambda text: reviews.update_review_body("tok", "o", "r", pull_number=7, review_id=4, body=text),
    "new check": lambda text: checks.post_check_run("tok", "o", "r", _check(text)),
    "old check": lambda text: checks.patch_check_run("tok", "o", "r", 5, _check(text), summary_footer=text),
    "finding": lambda text: living_review._patch_comment("tok", "o", "r", 5, text),
    "reply": lambda text: carry_forward._post_thread_reply("tok", "o", "r", 7, 5, text),
    "board": lambda text: board_client.upsert_board_section(
        "tok", "o", "r", 7, key="elder", section=text, header=text, app_id=1),
    "board without a section": lambda text: dispatch._upsert_review_stack_comment("tok", "o", "r", 7, text),
    "chief without a board": lambda text: chief._upsert_comment("tok", "o", "r", 7, text),
    "command reply": lambda text: interactive._post_reply("tok", "o", "r", 7, text),
    "fix reply": lambda text: autofix._default_post_reply(lambda fn: fn("tok"), "o", "r", 7, text),
    "learned": lambda text: learn_job._post_learn_reply(1, "o", "r", 5, text),
    "reminder": lambda text: comment_nudge._post_nudge(
        httpx, "tok", "o", "r", {"root_id": 5, "root_body": text, "kind": "inline", "pr_number": 7}),
    "ticket advice": lambda text: issue_dor.run_issue_dor("tok", "o", "r", 7, text),
    "new hygiene report": lambda text: _hygiene(text, None),
    "old hygiene report": lambda text: _hygiene(text, 4),
    "new dependency report": lambda text: _dependencies(text),
    "old dependency report": lambda text: _dependencies(text, 4),
    "operator alert": lambda text: _alert(text),
    "flag": lambda text: sentinel._flag_once("tok", "o", "r", 7, text),
}
READS_FIRST = {"operator alert", "ticket advice", "board", "board without a section", "chief without a board", "flag"}


@pytest.fixture(autouse=True)
def no_board(monkeypatch, request):
    for module in (dispatch, chief, sentinel):
        monkeypatch.setattr(module, "get_app_id", lambda: "1")
    if "chief" in request.node.name:
        def down(*_a, **_k):
            raise httpx.ConnectError("down")
        monkeypatch.setattr(board_client, "upsert_board_section", down)



@pytest.mark.parametrize("private", [False, None])
@pytest.mark.parametrize("writer", WRITERS)
def test_a_private_name_is_not_written(github, monkeypatch, writer, private):
    _says(monkeypatch, f"the name {HOST} is gone")
    if writer in READS_FIRST and private is None:
        pytest.skip("it reads the pull request's comments first and writes nothing without them")
    said = github(private)
    WRITERS[writer](f"the name {HOST} is gone")
    assert said.sent and HOST not in json.dumps(said.sent)
    assert public_text.WITHHELD in json.dumps(said.sent) and "is gone" in json.dumps(said.sent)


@pytest.mark.parametrize("writer", WRITERS)
def test_a_private_repo_keeps_the_text(github, monkeypatch, writer):
    _says(monkeypatch, f"the name {HOST} is gone")
    said = github(private=True)
    WRITERS[writer](f"the name {HOST} is gone")
    assert HOST in json.dumps(said.sent)


@pytest.mark.parametrize("writer", [name for name in WRITERS if name not in READS_FIRST])
def test_a_text_without_a_hit_asks_nothing(github, monkeypatch, writer):
    said = github()
    text = "rename this, see #12 and o/r#4 <!-- grug:rule=high-complexity -->"
    _says(monkeypatch, text)
    WRITERS[writer](text)
    assert said.asked == []
    assert "see #12 and o/r#4 <!-- grug:rule=high-complexity -->" in json.dumps(said.sent)


def test_a_repo_is_asked_about_once(github):
    said = github()
    for _ in range(3):
        _review(f"the name {HOST} is gone")
    assert said.asked == ["/repos/o/r"]


def test_a_failed_look_is_not_remembered(github):
    said = github(private=None)
    _review(f"the name {HOST} is gone")
    said.private = True
    _review(f"the name {HOST} is gone")
    assert HOST not in json.dumps(said.sent[0]) and HOST in json.dumps(said.sent[1])


def test_a_suggestion_with_a_private_name_goes_whole(github):
    # One click writes a suggestion into the code. A neutral word must not land there.
    said = github()
    good = f"{FENCE}suggestion\nport = 5\n{FENCE}"
    _review(f"take it out\n\n{FENCE}suggestion\nhost = '{HOST}'\n{FENCE}\n\nand\n\n{good}\nend")
    (comment,) = said.sent[0]["comments"]
    assert comment["body"] == f"take it out\n\n{public_text.NO_SUGGESTION}\n\nand\n\n{good}\nend"


def test_a_long_review_still_fits(github):
    said = github()
    tickets = " ".join(f"x{n}" + "y#1" for n in range(4000))
    text = (tickets + " " + "z" * reviews._MAX_BODY_CHARS)[:reviews._MAX_BODY_CHARS]
    reviews.post_review("tok", "o", "r", pull_number=7,
                        result=reviews.ReviewResult(commit_id=SHA, event="COMMENT", body=text, comments=()))
    assert len(said.sent[0]["body"]) <= reviews._MAX_BODY_CHARS
