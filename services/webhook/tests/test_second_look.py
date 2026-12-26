"""An empty answer counts only when a second, different question is empty too.

The self-hosted model the Sparks serve answered "no findings" once to a real
fault (grug#2350), so its empty answer does not end the code-only security
pass alone. Short, truncated and unnamed answers stay refused in both looks.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import llm_client as lc
import pytest
import review_ladder
from llm_client import Hunk
from review_evidence import assemble_evidence

_MODEL = "sparks/served-now"
_FINDING = {"path": "a.yaml", "line": 1, "rule": "wide-grant", "severity": "high", "message": "Wider."}


def _reply(findings=(), *, model=_MODEL, tokens=900, finish="stop", changes=None) -> httpx.Response:
    body = {"findings": list(findings)}
    if changes is not None:
        body = {"changes": changes, **body}
    return httpx.Response(200, json={
        "choices": [{
            "message": {"content": json.dumps(body), "role": "assistant"}, "finish_reason": finish,
        }],
        "model": model,
        "usage": {"prompt_tokens": 30_000, "completion_tokens": tokens},
    })


_NOTHING = [{"line": 1, "now": "nothing"}]


@pytest.fixture(autouse=True)
def _sparks(monkeypatch):
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", "another-model")
    monkeypatch.setenv("GRUG_CAVE_SECOND_LOOK_MODELS", _MODEL)


def _review(*replies, code_only=True):
    """The Cave walk of one private chunk, and the request bodies it sent."""
    sent, queue = [], list(replies)

    def post(url, **kwargs):
        sent.append(kwargs["json"])
        # The last answer repeats, so a retried failure stays a failure.
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    context = {"repo": "o/r", "pr_number": 1, "repo_private": True, "engine_private": True}
    if code_only:
        context["code_only"] = True
    body = "@@ -1,1 +1,1 @@\n-verbs: [get]\n+verbs: ['*']\n" + "".join(f" line {n}\n" for n in range(2000))
    evidence = assemble_evidence([Hunk(path="a.yaml", body=body)], pr_context=context)
    with patch.object(httpx, "post", side_effect=post):
        resp = lc._review_cave_primary(evidence, 1, "caveman", None, "", review_ladder.ReviewWalk())
    return resp, sent


def test_two_empty_looks_finish_the_pass() -> None:
    resp, sent = _review(_reply(), _reply(changes=_NOTHING))

    assert (resp.kind, resp.error, resp.findings) == ("reviewed", "", ())
    assert resp.models_used == (_MODEL,)
    assert len(sent) == 2


def test_the_second_look_asks_another_question_about_the_same_change() -> None:
    _, (first, second) = _review(_reply(), _reply(changes=_NOTHING))

    asked = second["messages"][-1]["content"]
    assert asked == first["messages"][-1]["content"] + lc._SECOND_LOOK_QUESTION
    assert first["messages"][:-1] == second["messages"][:-1]
    schema = second["response_format"]["json_schema"]["schema"]
    assert list(schema["properties"]) == ["changes", "findings"]
    assert schema["required"] == ["changes", "findings"]
    assert "changes" not in first["response_format"]["json_schema"]["schema"]["properties"]


def test_a_finding_of_the_second_look_stands() -> None:
    resp, _ = _review(_reply(), _reply([_FINDING], changes=[{"line": 1, "now": "every verb"}]))

    assert (resp.kind, resp.error) == ("reviewed", "")
    assert [(f.line, f.severity) for f in resp.findings] == [(1, "high")]


def test_a_finding_of_the_first_look_needs_no_second() -> None:
    resp, sent = _review(_reply([_FINDING]))

    assert len(resp.findings) == 1
    assert len(sent) == 1


@pytest.mark.parametrize("second", [
    _reply(changes=_NOTHING, tokens=7),
    _reply(changes=_NOTHING, model=""),
    _reply(changes=_NOTHING, model="nvidia/spilled-model:free"),
    _reply(changes=_NOTHING, finish="length"),
    _reply(),
    _reply(changes=[]),
    _reply(changes=[{"line": 1, "now": " "}]),
    httpx.Response(200, json={"choices": [{"message": {"content": "no idea"}}], "model": _MODEL}),
    httpx.Response(500, text="broken"),
    httpx.ReadTimeout("slow"),
    httpx.ConnectError("gone"),
], ids=[
    "short", "unnamed", "other-model", "truncated", "no-statement", "empty-statement",
    "blank-statement", "garbled", "http-500", "timeout", "unreachable",
])
def test_a_second_look_that_proves_nothing_leaves_the_pass_unfinished(monkeypatch, second) -> None:
    monkeypatch.setattr(lc.time, "sleep", lambda _s: None)
    resp, sent = _review(_reply(), second)

    assert len(sent) >= 2
    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert review_ladder.unfinished_reason(resp) == "untrusted_empty"


@pytest.mark.parametrize("first", [
    _reply(tokens=7), _reply(model=""), _reply(model="nvidia/spilled-model:free"), _reply(finish="length"),
], ids=["short", "unnamed", "other-model", "truncated"])
def test_a_first_answer_refused_for_another_reason_gets_no_second_look(first) -> None:
    resp, sent = _review(first)

    assert resp.error
    assert len(sent) == 1


def test_only_the_code_only_pass_asks_twice() -> None:
    resp, sent = _review(_reply(), code_only=False)

    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert len(sent) == 1


def test_no_model_gets_a_second_look_unless_named(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_CAVE_SECOND_LOOK_MODELS")
    resp, sent = _review(_reply())

    assert resp.error.startswith(lc._LOW_CONFIDENCE_PREFIX)
    assert len(sent) == 1


@pytest.mark.parametrize(("second", "outcome", "count"), [
    (_reply(changes=_NOTHING), "empty", 0),
    (_reply([{**_FINDING, "message": "marker-in-answer"}], changes=_NOTHING), "findings", 1),
    (_reply(), "parse_failed", 0),
    (_reply(changes=_NOTHING, tokens=7), "short_answer", 0),
])
def test_both_outcomes_are_logged_without_text_from_the_answer(caplog, second, outcome, count) -> None:
    with caplog.at_level("INFO"):
        _review(_reply(), second)

    row = next(r for r in caplog.records if r.getMessage() == "two_looks")
    assert (row.first, row.second, row.findings) == ("empty", outcome, count)
    assert (row.first_model, row.second_model) == (_MODEL, _MODEL)
    assert "marker-in-answer" not in str(vars(row))
