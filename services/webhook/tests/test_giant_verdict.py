"""A pull request that changes a giant Python file keeps its whole verdict
(#2232): clean is approved, a fault is not, and the checks that did not parse
the file neither pass for clean nor hold the pull request back."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import source_parse
from llm_client import Backend, Finding, LlmReviewResponse
from personas import review_publish
from personas.code_reviewer import dispatch, engine_private
from personas.code_reviewer.dedup import parse_rule, rule_marker
from personas.code_reviewer.linked_issue import build_linked_issue_context

_GIANT = "svc/giant.py"
_BLOCK = "def step_{n}(value):\n    total = value + {n}\n    return total\n\n\n"
_CHANGED = 2  # `total = ...` in step_0


def _giant_source() -> str:
    count = source_parse.GIANT_SOURCE_CHARS // len(_BLOCK) + 2_000
    return "".join(_BLOCK.format(n=n) for n in range(count))


_SOURCE = _giant_source()
_GIANT_DIFF = f"""diff --git a/{_GIANT} b/{_GIANT}
--- a/{_GIANT}
+++ b/{_GIANT}
@@ -1,3 +1,3 @@
 def step_0(value):
-    total = value
+    total = value + 0
     return total
"""
_ORDINARY_DIFF = """diff --git a/svc/extra.py b/svc/extra.py
new file mode 100644
--- /dev/null
+++ b/svc/extra.py
@@ -0,0 +1,2 @@
+def nobody_calls_this(value):
+    return value
"""
_README_DIFF = """diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -3,1 +3,1 @@
-old words
+new words
"""
_ORDINARY = "def nobody_calls_this(value):\n    return value\n"


@pytest.fixture
def review(monkeypatch):
    """Run one blocking review with GitHub and the model replaced."""

    def run(diff=_GIANT_DIFF, *, action="opened", findings=(), threads=(), criterion=""):
        checks, reviews, replies = [], [], []

        def post(url, *, json=None, **_kw):
            if url.endswith("/replies"):
                replies.append((url, json["body"]))
            return MagicMock(spec=httpx.Response, status_code=201)

        def token(_install_id, fn):
            return fn("tok")

        def attach(context, **_kw):
            if criterion:
                context["linked_issue_context"] = build_linked_issue_context(
                    "Closes #5", fetch_issue=lambda _n: f"## Acceptance criteria\n\n- [ ] {criterion}\n",
                )
            return True

        response = MagicMock(spec=httpx.Response, status_code=200, text=diff)
        response.json.return_value = []
        monkeypatch.setattr(httpx, "get", lambda *a, **kw: response)
        monkeypatch.setattr(httpx, "post", post)
        monkeypatch.setattr(engine_private, "_sleep", lambda _seconds: None)
        monkeypatch.setattr(dispatch, "with_install_token_retry", token)
        monkeypatch.setattr(dispatch.carry_forward, "with_install_token_retry", token)
        monkeypatch.setattr(review_publish, "with_install_token_retry", token)
        files = {_GIANT: _SOURCE, "svc/extra.py": _ORDINARY}
        monkeypatch.setattr(
            dispatch, "fetch_file_contents",
            lambda _tok, _o, _r, paths, _ref, **_kw: {p: files[p] for p in paths if p in files},
        )
        monkeypatch.setattr(dispatch, "review_diff", lambda *a, **kw: LlmReviewResponse(
            kind="reviewed", findings=tuple(findings), backend_used=Backend.POOLSIDE,
        ))
        monkeypatch.setattr(dispatch, "_attach_linked_issue_context", attach)
        monkeypatch.setattr(
            dispatch, "_fetch_pr_title_and_body", lambda *a: ("Change the step", "Closes #5", []),
        )
        monkeypatch.setattr(dispatch, "_async_deep_decision", lambda **_kw: None)
        monkeypatch.setattr(
            dispatch, "post_check_run", lambda _t, _o, _r, result, **_kw: checks.append(result) or {},
        )
        monkeypatch.setattr(
            dispatch, "post_review", lambda *a, **kw: reviews.append(kw["result"]) or {},
        )
        monkeypatch.setattr(dispatch.carry_forward, "list_threads", lambda *a, **kw: list(threads))
        monkeypatch.setattr(dispatch, "resolve_fixed_threads", lambda *a, **kw: 0)
        dispatch.dispatch_code_review({
            "action": action, "installation": {"id": 11},
            "repository": {"id": 22, "name": "r", "owner": {"login": "o"}},
            "pull_request": {
                "number": 7, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40},
                "title": "Change the step", "body": "Closes #5", "user": {"login": "alice"},
            },
        }, blocking=True)
        return SimpleNamespace(
            conclusion=checks[-1].conclusion, title=checks[-1].title, summary=checks[-1].summary,
            event=reviews[-1].event if reviews else None,
            text="\n".join(c.body for r in reviews for c in r.comments),
            replies=replies,
            rules={parse_rule(c.body) for r in reviews for c in r.comments},
        )

    assert source_parse.is_giant(_SOURCE)
    return run


def _thread() -> dict:
    """The criteria check's own blocking thread from an earlier head."""
    message = 'No hunk in this diff can satisfy #5 criterion 1 "The step adds its number.".'
    return {
        "id": "T1", "isResolved": False, "isOutdated": False,
        "comments": {"totalCount": 1, "nodes": [{
            "id": "C1", "databaseId": 1, "isMinimized": False, "url": "https://example.test/t1",
            "author": {"login": "grug-tribe"}, "path": "README.md", "line": 3, "originalLine": 3,
            "originalCommit": {"oid": "c0ffee"},
            "body": f"🔥 high | _general_ | `intent-mismatch` | `README.md:3` | {message}\n\n"
                    + rule_marker("intent-mismatch"),
        }]},
    }


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_a_clean_change_to_a_giant_file_is_approved(review, action):
    verdict = review(action=action, criterion="The step adds its number.")
    assert (verdict.event, verdict.conclusion) == ("APPROVE", "success"), verdict.title
    assert f"complexity (`{_GIANT}` was not parsed" in verdict.summary
    assert f"criteria-coverage (`{_GIANT}` was not parsed" in verdict.summary


def test_the_same_change_with_a_fault_is_not_approved(review):
    verdict = review(findings=[Finding(
        path=_GIANT, line=_CHANGED, severity="high", rule="null-deref",
        message="`value` may be None here, and the addition raises.",
    )])
    assert (verdict.event, verdict.conclusion) == ("REQUEST_CHANGES", "failure")


def test_an_ordinary_file_beside_it_is_judged_as_before(review):
    """Its dead function and the criterion nothing in the diff meets are both
    reported, at the medium severity those rules have for every pull request."""
    verdict = review(
        _GIANT_DIFF + _ORDINARY_DIFF, criterion="`svc/limits.py` sets `MAX_STEPS` to 9.",
    )
    assert {"dead-code", "partial-delivery"} <= verdict.rules


def test_an_earlier_criteria_thread_clears_and_says_nobody_judged_it(review):
    """An earlier head could not meet the criterion; this one changes code in
    the giant file. "Not judged" is no failure of the rule: it reads the file
    like a C++ one, whose changed lines count, so the old thread holds nothing
    back. The thread says that nobody judged it, once."""
    thread = _thread()
    verdict = review(action="synchronize", threads=[thread], criterion="The step adds its number.")
    assert (verdict.event, verdict.conclusion) == ("APPROVE", "success"), verdict.title
    (url, reply), = verdict.replies
    assert url.endswith("/repos/o/r/pulls/7/comments/1/replies")
    assert "cleared WITHOUT JUDGING: `svc/giant.py` changed and is too large" in reply

    thread["comments"]["nodes"].append({"id": "C2", "author": {"login": "grug-tribe"}, "body": reply})
    again = review(action="synchronize", threads=[thread], criterion="The step adds its number.")
    assert again.event == "APPROVE" and again.replies == []


def test_the_thread_stays_when_only_an_ordinary_file_that_cannot_meet_it_changed(review):
    verdict = review(
        _README_DIFF, action="synchronize", threads=[_thread()],
        criterion="The step adds its number.",
    )
    assert (verdict.event, verdict.conclusion) == ("REQUEST_CHANGES", "failure")
    assert verdict.replies == []


def test_a_fault_elsewhere_blocks_although_the_old_thread_cleared(review):
    verdict = review(
        _GIANT_DIFF + _ORDINARY_DIFF, action="synchronize", threads=[_thread()],
        criterion="The step adds its number.",
        findings=[Finding(
            path="svc/extra.py", line=2, severity="high", rule="null-deref",
            message="`value` may be None here.",
        )],
    )
    assert (verdict.event, verdict.conclusion) == ("REQUEST_CHANGES", "failure")
