"""A second pass whose answer stopped at the length limit is asked once more
(#1143). The first pass already gets a new try then; the second one published
`partial_review` and waited until somebody asked.

Seam: `review_reasoner_diff` with the model provider replaced at `httpx.post`.
"""
from __future__ import annotations

import json
import time

import httpx
import pytest

import llm_client as lc
import model_availability as availability
from llm_client import Hunk, review_reasoner_diff
from review_evidence import assemble_evidence


def _finding(line: int, severity: str = "low") -> dict:
    return {"path": "a.py", "line": line, "rule": "lost-error", "severity": severity,
            "message": f"The error on line {line} is lost."}


def _answer(*findings: dict, cut: bool = False) -> httpx.Response:
    return httpx.Response(200, json={
        "model": "served-model",
        "choices": [{
            "message": {"role": "assistant", "content": json.dumps({"findings": list(findings)})},
            "finish_reason": "length" if cut else "stop",
        }],
        "usage": {"prompt_tokens": 900, "completion_tokens": 400},
    })


@pytest.fixture
def second_pass(monkeypatch):
    """`second_pass(answers...)` -> (response, number of calls)."""
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.test:8080")
    monkeypatch.setenv("GRUG_CAVE_REASONER_MODEL", "model-a")

    def _run(*answers, cancel_event=None):
        left, calls = list(answers), []

        def post(url, **_kwargs):
            calls.append(url)
            return left.pop(0)

        monkeypatch.setattr(httpx, "post", post)
        hunks = [Hunk(path="a.py", body="@@ -1,3 +1,3 @@\n+one()\n+two()\n+three()")]
        out = review_reasoner_diff(
            assemble_evidence(hunks, pr_context={"repo": "o/r", "pr_number": 7, "repo_private": True}),
            installation_id=2, cancel_event=cancel_event,
        )
        return out, len(calls)
    return _run


def test_a_cut_off_second_pass_is_asked_once_more(second_pass) -> None:
    out, calls = second_pass(_answer(cut=True), _answer())
    assert calls == 2 and out.kind == "reviewed" and out.error == "" and out.findings == ()


def test_what_the_cut_off_answer_found_is_kept_once(second_pass) -> None:
    """Expected: line 1 from the first answer alone, line 2 from both, once."""
    out, _ = second_pass(_answer(_finding(1), _finding(2), cut=True), _answer(_finding(2), _finding(3)))
    assert sorted(f.line for f in out.findings) == [1, 2, 3] and out.error == ""


def test_a_second_pass_cut_off_twice_stays_partial(second_pass) -> None:
    """Never a clean review out of two unfinished ones, and never a third call."""
    out, calls = second_pass(_answer(_finding(1), cut=True), _answer(cut=True))
    assert calls == 2 and out.error.startswith("partial review:")
    assert [f.line for f in out.findings] == [1]


def test_a_failed_new_try_keeps_the_cut_off_answer(second_pass) -> None:
    out, _ = second_pass(_answer(_finding(1), cut=True), httpx.Response(500, text="down"))
    assert out.kind == "reviewed" and out.error.startswith("partial review:")
    assert [f.line for f in out.findings] == [1]


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_a_blocking_finding_is_a_verdict_and_is_not_asked_again(second_pass, severity) -> None:
    out, calls = second_pass(_answer(_finding(1, severity), cut=True))
    assert calls == 1 and out.error.startswith("partial review:")


def test_a_whole_answer_is_not_asked_again(second_pass) -> None:
    _, calls = second_pass(_answer(_finding(1)))
    assert calls == 1


def test_no_new_try_without_the_time_for_one(second_pass, monkeypatch) -> None:
    """A pass of 50 seconds: less than the 60 a call needs to be worth starting."""
    monkeypatch.setattr(lc, "_staged_review_budget_s", lambda: 50.0)
    now = time.monotonic()
    monkeypatch.setattr(lc.time, "monotonic", lambda: now)
    out, calls = second_pass(_answer(cut=True))
    assert calls == 1 and out.error.startswith("partial review:")


def test_a_new_try_waits_until_every_part_was_read(monkeypatch, second_pass) -> None:
    """Three parts, 330 seconds, 100 a call, the first answer cut off. All
    three are read. The 30 seconds left are too few for a new try, so none is
    made. With 460 seconds the first part is asked again, after the last."""
    monkeypatch.setenv("GRUG_REVIEW_COHORT_FILES", "1")
    files = ("a.py", "b.py", "c.py")

    def run(budget: float) -> tuple[list[str], str]:
        now, asked = [time.monotonic()], []
        monkeypatch.setattr(lc, "_staged_review_budget_s", lambda: budget)
        monkeypatch.setattr(lc.time, "monotonic", lambda: now[0])

        def post(_url, **kwargs):
            prompt = kwargs["json"]["messages"][1]["content"]
            asked.append(next(name for name in files if f"### {name}\n" in prompt))
            now[0] += 100
            return _answer(cut=len(asked) == 1)

        monkeypatch.setattr(httpx, "post", post)
        out = review_reasoner_diff(
            assemble_evidence(
                [Hunk(path=name, body="@@ -1 +1 @@\n+one()") for name in files],
                pr_context={"repo": "o/r", "pr_number": 7, "repo_private": True},
            ),
            installation_id=2,
        )
        return asked, out.error

    asked, error = run(330)
    assert sorted(asked) == list(files) and error.startswith("partial review:")
    asked, error = run(460)
    assert sorted(asked[:3]) == list(files) and asked[3:] == asked[:1] and error == ""
