"""One review thread per finding, however many lines it is reported on (#2307).

Expected values come from the ticket: one review posted one `missing-timeout`
finding 37 times, on the 37 lines in `REPORTED`, and none of those lines holds
the call its message quotes.
"""
from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, patch

import httpx
import pytest

from llm_client import Backend, Finding as LlmFinding, LlmReviewResponse
from personas import review_publish
from personas.code_reviewer import (
    carry_forward, dedup, dispatch as cr_dispatch, living_review, publish_retry,
    thread_resolver,
)
from personas.code_reviewer.markings import build_review_result
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

PATH = "scripts/versions.py"
RULE = "missing-timeout"
CALL_LINE = 60
LAST_LINE = 430
# The 37 lines of the live review.
REPORTED = (
    219, 224, 228, 234, 239, 244, 253, 257, 266, 271, 276, 280, 286, 292, 298,
    304, 310, 316, 322, 327, 332, 338, 344, 349, 355, 361, 367, 373, 379, 385,
    391, 397, 403, 409, 414, 420, 426,
)
MESSAGE = (
    "`_http_json` calls `urllib.request.urlopen(req)` with no `timeout=`, so a "
    "dead peer can hold the caller forever. Pass an explicit `timeout`."
)


def _source(**lines: str) -> list[str]:
    """A 430-line file; `L60="..."` sets line 60."""
    out = [f"value_{n} = {n}" for n in range(1, LAST_LINE + 1)]
    out[CALL_LINE - 1] = "    with urllib.request.urlopen(req) as response:"
    for name, text in lines.items():
        out[int(name[1:]) - 1] = text
    return out


def _diff(source: list[str]) -> str:
    """The file as one added hunk, so every line is a changed line."""
    return (
        f"diff --git a/{PATH} b/{PATH}\n--- /dev/null\n+++ b/{PATH}\n"
        f"@@ -0,0 +1,{len(source)} @@\n" + "\n".join(f"+{t}" for t in source) + "\n"
    )


def _finding(line: int, *, message=MESSAGE, severity="medium", rule=RULE, **kw) -> Finding:
    return Finding(file=PATH, line=line, severity=severity, rule_name=rule,
                   message=message, suggestion=None, **kw)


def _repeated(**kw) -> tuple[Finding, ...]:
    return tuple(_finding(n, **kw) for n in REPORTED)


def _review(findings, *, source=None, event="COMMENT", **kw):
    source = source if source is not None else _source()
    return build_review_result(
        CodeReviewEvaluation(findings=tuple(findings), conclusion="success"),
        head_sha="abc123", event=event, diff_text=_diff(source),
        file_contents={PATH: "\n".join(source) + "\n"}, **kw,
    )


def _visible(body: str) -> str:
    """What a reader sees: no hidden comments."""
    return re.sub(r"<!--.*?-->", "", body, flags=re.S)


def _rest(comment, *, line=None, original_line=None) -> dict:
    """The posted comment as GitHub's REST listing returns it."""
    return {"path": comment.path, "side": "RIGHT", "body": comment.body,
            "line": line, "original_line": original_line or comment.line}


def _thread(comment, *, line=None, outdated=False, resolved_by=None) -> dict:
    """The posted comment as the GraphQL thread listing returns it."""
    return {
        "id": "T1", "isResolved": bool(resolved_by), "isOutdated": outdated,
        "resolvedBy": {"login": resolved_by, "__typename": "User"} if resolved_by else None,
        "comments": {"totalCount": 1, "nodes": [{
            "id": "C1", "databaseId": 1, "isMinimized": False,
            "url": "https://example.test/t1", "body": comment.body,
            "path": comment.path, "line": None if outdated else (line or comment.line),
            "originalLine": comment.line, "author": {"login": "grug-tribe"},
            "originalCommit": {"oid": "c0ffee"},
        }]},
    }


# --- one thread per finding -------------------------------------------------

def test_one_finding_on_37_lines_posts_one_thread_naming_every_line():
    """#2307 box 1."""
    result, _ = _review(_repeated())
    assert len(result.comments) == 1
    named = {int(n) for n in re.findall(r"\d+", _visible(result.comments[0].body))}
    assert set(REPORTED) <= named


def test_the_thread_sits_on_the_changed_line_holding_the_quoted_call():
    """#2307 box 2: the call is on line 60, outside the group."""
    result, _ = _review(_repeated())
    assert [c.line for c in result.comments] == [CALL_LINE]


def test_a_group_line_holding_the_quoted_call_wins_over_another_changed_line():
    source = _source(L257="    data = urllib.request.urlopen(req)")
    result, _ = _review(_repeated(), source=source)
    assert [c.line for c in result.comments] == [257]


def test_a_group_with_no_quoted_code_in_the_diff_sits_on_its_first_line():
    result, _ = _review(reversed(_repeated(message="A dead peer holds the caller.")))
    assert [c.line for c in result.comments] == [REPORTED[0]]


def test_a_bare_name_does_not_outrank_the_quoted_call():
    """`timeout` is the argument the message says is missing: a group line
    that happens to hold the word is not the place the message names."""
    result, _ = _review(_repeated(), source=_source(L224="timeout = 5"))
    assert [c.line for c in result.comments] == [CALL_LINE]


def test_a_quoted_name_matches_whole_words_only():
    """`open()` is not `urlopen(...)`."""
    source = _source(L300="handle = open(path)")
    found = [_finding(n, message="`open()` is never closed.") for n in (219, 224)]
    result, _ = _review(found, source=source)
    assert [c.line for c in result.comments] == [300]


def test_a_finding_reported_once_keeps_its_own_line_and_body():
    result, posted = _review([_finding(219)])
    assert [c.line for c in result.comments] == [219]
    assert "grug-lines" not in result.comments[0].body
    assert posted == (_finding(219),)


def test_different_messages_of_one_rule_post_two_threads():
    """#2307 box 3."""
    other = "`subprocess.run(cmd)` has no `timeout=`."
    result, _ = _review([_finding(219), _finding(224, message=other), _finding(228)])
    assert len(result.comments) == 2


def test_messages_that_differ_only_in_line_numbers_are_one_finding():
    """The ticket: a message is the same after its line numbers are removed."""
    found = [
        _finding(n, message=f"The read at line {n} (`{PATH}:{n}`) has no limit.")
        for n in (219, 224, 228)
    ]
    result, _ = _review(found)
    assert len(result.comments) == 1


@pytest.mark.parametrize("one,two", [
    ("The peer at example.com:8080 is never closed.",
     "The peer at example.com:9090 is never closed."),
    ("Retries 3 times.", "Retries 5 times."),
])
def test_a_number_that_is_not_a_line_number_keeps_two_threads(one, two):
    result, _ = _review([_finding(219, message=one), _finding(224, message=two)])
    assert len(result.comments) == 2


def test_another_file_or_rule_is_another_thread():
    result, _ = _review([_finding(219), _finding(224, rule="resource-leak")])
    assert len(result.comments) == 2


def test_the_comment_cap_counts_threads_not_lines():
    """60 repeats leave room for a different finding under the cap of 50."""
    found = [_finding(n, severity="high") for n in range(200, 260)]
    found.append(_finding(300, message="Something else.", severity="low"))
    result, _ = _review(found)
    assert len(result.comments) == 2


# --- re-reviews ---------------------------------------------------------------

def _keys(comment, **kw) -> frozenset[str]:
    return frozenset(dedup.prior_keys_from_comments([_rest(comment, **kw)]))


def test_a_re_review_posts_nothing_for_lines_the_thread_lists():
    """#2307 box 4."""
    [comment] = _review(_repeated())[0].comments
    again, posted = _review(_repeated(), prior_keys=_keys(comment, line=comment.line))
    assert again is None and posted == ()


def test_a_re_review_still_posts_a_line_the_thread_does_not_list():
    [comment] = _review(_repeated())[0].comments
    again, _ = _review([_finding(100)], prior_keys=_keys(comment, line=comment.line))
    assert [c.line for c in again.comments] == [100]


def test_listed_lines_move_with_the_thread():
    """Four lines inserted above everything: GitHub moves the anchor, and the
    listed lines move by the same amount."""
    [comment] = _review(_repeated())[0].comments
    keys = _keys(comment, line=comment.line + 4)
    assert dedup.finding_key(PATH, 219 + 4, RULE) in keys
    assert dedup.finding_key(PATH, 219, RULE) not in keys


def test_an_outdated_thread_suppresses_none_of_its_lines():
    """#1897: a thread whose anchor changed never hides a new report."""
    [comment] = _review(_repeated())[0].comments
    assert _keys(comment, line=None) == frozenset()


def test_a_lines_marker_quoted_in_a_message_lists_nothing():
    body = f"text <!-- grug-lines:5,6 -->\n\n{dedup.rule_marker(RULE)}"
    assert dedup.listed_lines(body) == ()


def test_an_open_thread_is_not_carried_when_a_listed_line_is_raised_again():
    [comment] = _review(_repeated(severity="high"))[0].comments
    thread = _thread(comment)
    assert carry_forward.select_carried([thread], (_finding(REPORTED[-1]),)) == ()
    assert len(carry_forward.select_carried([thread], ())) == 1


def test_a_changed_anchor_does_not_close_a_thread_with_a_listed_line_raised_again():
    [comment] = _review(_repeated())[0].comments
    thread = _thread(comment, outdated=True)
    raised = (_finding(REPORTED[-1]),)
    assert thread_resolver.select_fixed_threads([thread], raised, head_sha="new")[0] == []
    assert thread_resolver.select_fixed_threads([thread], (), head_sha="new")[0] == ["T1"]


def test_a_listed_line_raised_again_is_not_marked_addressed():
    [comment] = _review(_repeated())[0].comments
    thread = _thread(comment, outdated=True)

    def states(*findings):
        review = living_review.ReviewEvidence(head_sha="feedface", findings=findings)
        return [t.target.state for t in living_review.plan([thread], {}, review)]

    assert states(_finding(REPORTED[-1])) == []
    assert states() == ["addressed"]


def test_a_maintainer_resolve_covers_every_listed_line():
    """One resolve answers the thread, so no listed line may still block."""
    [comment] = _review(_repeated(severity="high"))[0].comments
    kept = carry_forward.filter_findings_against_resolved_threads(
        _repeated(severity="high"), 1, "o", "r", 7, pr_author="author",
        threads=[_thread(comment, resolved_by="maintainer")],
    )
    assert kept == ()


# --- verdict, counts and capture ------------------------------------------------

def test_the_thread_carries_the_highest_severity_and_the_review_counts_every_finding():
    found = [_finding(219, severity="low"), _finding(224, severity="high"),
             _finding(228, severity="medium")]
    result, _ = _review(found, event="REQUEST_CHANGES", posts_verdict=True)
    [comment] = result.comments
    # The thread moved off all three lines; the count must not lose them.
    assert comment.line == CALL_LINE
    assert carry_forward.parse_severity(comment.body) == "high"
    assert "3 finding(s)" in result.body
    assert "does not post inline again" not in result.body


def _captured_ids(monkeypatch, result, posted) -> tuple[dict, list]:
    """(comment id per finding line, stored records); ids count up from 900
    in posting order."""
    records = []
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("t"))
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: records.append(kw))
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: [
        {"id": 900 + i, "path": c.path, "body": c.body}
        for i, c in enumerate(result.comments)
    ])
    ids = cr_dispatch._capture_review_comments(
        installation_id=1, owner="o", repo_name="r", pull_number=7, review_id="5",
        findings=posted, review_span_context=None, head_sha="abc123",
        author_login="author", failure_log="failed",
    )
    return ids, records


def test_every_grouped_line_maps_to_the_one_comment(monkeypatch):
    """The Hunt Board links each finding to its thread by its own line."""
    ids, records = _captured_ids(monkeypatch, *_review(_repeated()))
    assert len(records) == 1
    assert {n: ids.get((PATH, RULE, n)) for n in REPORTED} == dict.fromkeys(REPORTED, 900)


def test_a_thread_moved_onto_a_line_does_not_take_that_lines_own_comment(monkeypatch):
    """A different finding of the same rule on line 60 is posted first, as
    comment 900; the group's thread, comment 901, also sits on line 60."""
    own = _finding(CALL_LINE, message="The response is never closed.")
    result, posted = _review([own, *_repeated()])
    assert [c.line for c in result.comments] == [CALL_LINE, CALL_LINE]
    ids, _ = _captured_ids(monkeypatch, result, posted)
    assert ids[(PATH, RULE, CALL_LINE)] == 900
    assert ids[(PATH, RULE, REPORTED[0])] == 901


def test_a_queued_publication_keeps_the_grouped_lines():
    result, posted = _review(_repeated())
    pending = publish_retry.PendingPublication(
        key="k", installation_id=1, owner="o", repo_name="r", pull_number=7,
        head_sha="abc123", result=result, findings=posted, review_span_context=None,
        author_login="author", stack_body=None, stack_create_if_absent=False,
    )
    stored = json.loads(json.dumps(pending.to_record()))
    [finding] = publish_retry.PendingPublication.from_record(stored).findings
    assert finding.reported_lines == REPORTED


def test_a_blocking_finding_in_a_group_fails_the_check_with_the_full_count(monkeypatch):
    """#2307 box 5, through the real dispatch: three findings, one thread."""
    source = _source()
    llm = LlmReviewResponse(
        kind="reviewed", backend_used=Backend.POOLSIDE,
        findings=tuple(
            LlmFinding(path=PATH, line=n, rule=RULE, severity=sev,  # type: ignore[arg-type]
                       message=MESSAGE)
            for n, sev in ((219, "low"), (224, "high"), (228, "medium"))
        ),
    )
    checks, reviews = [], []
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    for module in (cr_dispatch, review_publish):
        monkeypatch.setattr(module, "with_install_token_retry", lambda i, fn: fn("t"))
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: llm)
    monkeypatch.setattr(cr_dispatch, "post_check_run",
                        lambda tok, o, r, res, **kw: checks.append(res) or {})
    monkeypatch.setattr(cr_dispatch, "post_review",
                        lambda *a, **kw: reviews.append(kw["result"]) or {})
    monkeypatch.setattr(cr_dispatch.carry_forward, "list_threads", lambda *a, **kw: [])

    def get(url, **kw):
        r = MagicMock(spec=httpx.Response)
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.text = _diff(source)
        r.json = MagicMock(return_value=[])
        return r

    payload = {
        "action": "opened", "installation": {"id": 11},
        "repository": {"id": 22, "name": "r", "owner": {"login": "o"}},
        "pull_request": {
            "number": 7, "head": {"sha": "abc123"}, "base": {"sha": "base"},
            "title": "Add versions", "body": "Reads versions.", "user": {"login": "author"},
        },
    }
    with patch("httpx.get", side_effect=get):
        cr_dispatch.dispatch_code_review(payload, blocking=True)

    assert checks[-1].conclusion == "failure"
    # All three findings are counted; the one high finding is the blocker.
    assert "1 blocking, 3 total" in checks[-1].title
    [review] = reviews
    assert len(review.comments) == 1
