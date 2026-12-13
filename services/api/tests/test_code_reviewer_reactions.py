"""Tests for personas/code_reviewer/reactions.py.

The reaction engine reads 👍/👎 reactions on Grug inline comments and
submits a `human_verdict` DD annotation (ground-truth for calibrating
the judge). Best-effort + deduped: only submits when the classification
changes from the last-recorded verdict. Mocks GH API + DD seam + the
persistence store; no real network or DDB."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import psycopg
import pytest

from personas.code_reviewer import reactions as cr_reactions


@pytest.fixture(autouse=True)
def graphql_post(monkeypatch):
    """Keep the existing REST fixtures offline and on the fallback path."""
    response = httpx.Response(
        200, request=httpx.Request("POST", "https://api.github.com/graphql"), json={"data": {}},
    )
    post = MagicMock(return_value=response)
    monkeypatch.setattr(cr_reactions.httpx, "post", post)
    return post


def _record(comment_id=1, last_verdict=None, span={"trace_id": "t", "span_id": "s"}):
    return {
        "comment_id": comment_id,
        "repo": "o/r",
        "pr_number": 7,
        "review_span_context": span,
        "finding_tags": {"rule_name": "null-deref", "file": "x.py", "line": "2"},
        "last_verdict": last_verdict,
    }


def _reactions_response(contents):
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=[{"content": c} for c in contents])
    return r


# --- classification ---

def test_classify_thumbs_down_is_false_positive():
    assert cr_reactions._classify_reactions([{"content": "-1"}]) == "false_positive"


def test_classify_thumbs_up_is_confirmed():
    assert cr_reactions._classify_reactions([{"content": "+1"}]) == "confirmed"


def test_classify_thumbs_down_wins_when_both_present():
    """A developer flagging a false positive is the higher-value
    correction — 👎 takes precedence over 👍 when both are present."""
    out = cr_reactions._classify_reactions([{"content": "+1"}, {"content": "-1"}])
    assert out == "false_positive"


def test_classify_no_thumbs_returns_none():
    """Other reactions (heart, rocket, eyes) carry no verdict signal."""
    assert cr_reactions._classify_reactions([{"content": "heart"}, {"content": "rocket"}]) is None


def test_classify_empty_returns_none():
    assert cr_reactions._classify_reactions([]) is None


# --- poll_and_annotate orchestration ---

@pytest.fixture(autouse=True)
def _no_commit_lookup(monkeypatch):
    monkeypatch.setattr(cr_reactions, "pr_commit_logins", lambda *a: frozenset())


@pytest.fixture
def _patch_store(monkeypatch):
    updates: list[dict] = []
    monkeypatch.setattr(
        cr_reactions, "update_comment_record_reaction",
        lambda **kw: updates.append(kw),
    )
    return updates


def _patch_annotate(monkeypatch):
    submitted: list[dict] = []
    monkeypatch.setattr(
        cr_reactions, "submit_reaction_annotation",
        lambda **kw: submitted.append(kw),
    )
    return submitted


def test_poll_and_annotate_submits_on_new_thumbs_down(monkeypatch, _patch_store):
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=5)], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 1
    assert submitted[0]["verdict"] == "false_positive"
    assert submitted[0]["review_span_context"] == {"trace_id": "t", "span_id": "s"}
    assert submitted[0]["tags"]["rule_name"] == "null-deref"
    # dedup baseline updated.
    assert _patch_store[0] == {"install_id": 1, "comment_id": 5, "verdict": "false_positive"}


def test_poll_and_annotate_dedups_unchanged_verdict(monkeypatch, _patch_store):
    """A comment already recorded as false_positive whose reaction is
    still 👎 must NOT re-submit — the dedup baseline matches."""
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=5, last_verdict="false_positive")],
            install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 0
    assert submitted == []
    assert _patch_store == []  # no baseline update either


def test_poll_and_annotate_resubmits_on_changed_verdict(monkeypatch, _patch_store):
    """Developer flips 👎 → 👍 (changed their mind): the new verdict
    differs from the baseline, so re-submit."""
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["+1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=5, last_verdict="false_positive")],
            install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 1
    assert submitted[0]["verdict"] == "confirmed"


def test_poll_and_annotate_skips_no_reaction(monkeypatch, _patch_store):
    """A comment with no 👍/👎 yet → no classification → no submit, no
    baseline update."""
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["heart"])):
        n = cr_reactions.poll_and_annotate(
            [_record()], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 0
    assert submitted == []


def test_poll_and_annotate_continues_batch_on_one_failure(monkeypatch, _patch_store):
    """One comment's reaction poll failing (GH 5xx) must not abort the
    whole batch — best-effort per-record."""
    submitted = _patch_annotate(monkeypatch)

    def staged(url, *a, **kw):
        if "/comments/1/" in url:
            raise httpx.ReadTimeout("hung")
        return _reactions_response(["-1"])

    with patch("httpx.get", side_effect=staged):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=1), _record(comment_id=2)],
            install_id=1, fetch_token=lambda: "tok",
        )
    # comment 1 failed; comment 2 still submitted.
    assert n == 1
    assert submitted[0]["tags"]["rule_name"] == "null-deref"


def test_poll_and_annotate_skips_record_without_span_context(monkeypatch, _patch_store):
    """A persisted record missing its review span (degraded review at
    publish time) can't attach an annotation — skip, don't crash."""
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(span=None)], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 0
    assert submitted == []


def test_poll_and_annotate_skips_malformed_repo_without_aborting(monkeypatch, _patch_store):
    """A persisted record whose `repo` lacks a '/' must skip (logged),
    not raise a TypeError that aborts the batch. The next record still
    processes."""
    submitted = _patch_annotate(monkeypatch)
    bad = _record(comment_id=1)
    bad["repo"] = "no-slash-here"
    good = _record(comment_id=2)
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [bad, good], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 1  # only the well-formed record submitted
    assert submitted[0]["verdict"] == "false_positive"


def test_poll_and_annotate_submit_failure_does_not_abort_batch(monkeypatch, _patch_store):
    """A DD-submit or DDB-baseline raise on one record must be caught +
    logged + skipped — the next record still processes (best-effort).
    The baseline is NOT advanced on failure, so the signal re-submits
    next cycle rather than being lost."""
    monkeypatch.setattr(
        cr_reactions, "submit_reaction_annotation",
        MagicMock(side_effect=[RuntimeError("DD intake 500"), None]),
    )
    updates: list[dict] = []
    monkeypatch.setattr(
        cr_reactions, "update_comment_record_reaction",
        lambda **kw: updates.append(kw),
    )
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=1), _record(comment_id=2)],
            install_id=1, fetch_token=lambda: "tok",
        )
    # record 1 submit raised → skipped, no baseline update; record 2 ok.
    assert n == 1
    assert [u["comment_id"] for u in updates] == [2]


def test_poll_and_annotate_baseline_write_failure_skips_count(monkeypatch):
    """submit succeeds but the baseline store write fails -> not counted as
    submitted-and-recorded; re-submits next cycle (at-least-once)."""
    monkeypatch.setattr(cr_reactions, "submit_reaction_annotation", lambda **kw: None)
    monkeypatch.setattr(
        cr_reactions, "update_comment_record_reaction",
        MagicMock(side_effect=OSError("store transport error")),
    )
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=1)], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 0  # baseline never advanced -> will retry next cycle


def test_poll_and_annotate_propagates_programmer_error(monkeypatch):
    """Programmer bugs (KeyError, TypeError) must propagate instead of being
    swallowed by the transport retry guard."""
    monkeypatch.setattr(cr_reactions, "submit_reaction_annotation", lambda **kw: None)
    monkeypatch.setattr(
        cr_reactions, "update_comment_record_reaction",
        MagicMock(side_effect=KeyError("bogus_key")),
    )
    with patch("httpx.get", return_value=_reactions_response(["-1"])), pytest.raises(KeyError):
        cr_reactions.poll_and_annotate(
            [_record(comment_id=1)], install_id=1, fetch_token=lambda: "tok",
        )


def _learning_record(comment_id=1):
    record = _record(comment_id=comment_id)
    record.update({
        "finding_text": "Optional value is dereferenced without a guard.",
        "head_sha": "abc123",
        "author_login": "pr-author",
        "trust_reactors": True,
    })
    record["finding_tags"]["severity"] = "high"
    return record


def _trusted_thumbs_up_response():
    response = _reactions_response(["+1"])
    response.json.return_value[0]["user"] = {"login": "alice"}
    return response


def _poll_two_learning_records(monkeypatch, *, put_ledger_row, update_baseline):
    """Poll two trusted records against a stubbed store and return the count."""
    from adapters import install_store

    monkeypatch.setattr(install_store, "put_ledger_row", put_ledger_row)
    monkeypatch.setattr(install_store, "list_ledger_rows", lambda repo: [])
    monkeypatch.setattr(install_store, "put_repo_practices", lambda repo, data: None)
    monkeypatch.setattr(install_store, "put_repo_exemplars", lambda repo, data: None)
    monkeypatch.setattr(cr_reactions, "_has_write_permission", lambda *args: True)
    monkeypatch.setattr(cr_reactions, "update_comment_record_reaction", update_baseline)
    _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_trusted_thumbs_up_response()):
        return cr_reactions.poll_and_annotate(
            [_learning_record(comment_id=1), _learning_record(comment_id=2)],
            install_id=1, fetch_token=lambda: "tok",
        )


def test_database_failure_on_learning_write_does_not_abort_batch(monkeypatch, caplog):
    """#1491: psycopg.OperationalError is not an OSError. A database failure
    on one record's learning write must leave the next record processed."""
    put_ledger_row = MagicMock(
        side_effect=[psycopg.OperationalError("connection lost"), None],
    )
    update_baseline = MagicMock()
    with caplog.at_level("WARNING"):
        n = _poll_two_learning_records(
            monkeypatch,
            put_ledger_row=put_ledger_row,
            update_baseline=update_baseline,
        )
    assert n == 1
    assert put_ledger_row.call_count == 2
    # Record 1 never reaches the baseline write, so the next cycle retries it.
    update_baseline.assert_called_once_with(
        install_id=1, comment_id=2, verdict="confirmed",
    )
    failures = [
        r for r in caplog.records if r.message == "reaction_submit_or_persist_failed"
    ]
    assert [r.comment_id for r in failures] == [1]
    assert failures[0].kind == "OperationalError"


def test_database_failure_on_baseline_write_does_not_abort_batch(monkeypatch, caplog):
    """#1491: same boundary for the baseline write. Record 1 stays uncounted
    and unadvanced; record 2 still advances."""
    update_baseline = MagicMock(
        side_effect=[psycopg.OperationalError("connection lost"), None],
    )
    with caplog.at_level("WARNING"):
        n = _poll_two_learning_records(
            monkeypatch,
            put_ledger_row=MagicMock(),
            update_baseline=update_baseline,
        )
    assert n == 1
    assert [c.kwargs["comment_id"] for c in update_baseline.call_args_list] == [1, 2]
    failures = [
        r for r in caplog.records if r.message == "reaction_submit_or_persist_failed"
    ]
    assert [r.comment_id for r in failures] == [1]
    assert failures[0].kind == "OperationalError"


@pytest.mark.parametrize("error", [KeyError("bogus_key"), TypeError("bad row")])
def test_programmer_error_on_learning_write_propagates(monkeypatch, error):
    """#1491: the database catch stays narrow, so a bug still fails the poll."""
    update_baseline = MagicMock()
    with pytest.raises(type(error)):
        _poll_two_learning_records(
            monkeypatch,
            put_ledger_row=MagicMock(side_effect=error),
            update_baseline=update_baseline,
        )
    update_baseline.assert_not_called()


def test_poll_and_annotate_logs_mixed_signal(monkeypatch, _patch_store, caplog):
    """A comment with both 👍 and 👎 (developer disagreement) logs
    reaction_mixed_signal so contested verdicts are filterable in DD."""
    _patch_annotate(monkeypatch)
    with caplog.at_level("INFO"):
        with patch("httpx.get", return_value=_reactions_response(["+1", "-1"])):
            cr_reactions.poll_and_annotate(
                [_record(comment_id=5)], install_id=1, fetch_token=lambda: "tok",
            )
    assert any("reaction_mixed_signal" in r.message for r in caplog.records)


def test_poll_comment_reactions_non_list_body_returns_empty(monkeypatch):
    """GitHub returning a dict error body (not a list) → []  — never
    hand a dict to _classify_reactions, which would iterate its keys
    and silently misclassify."""
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value={"message": "Not Found"})
    with patch("httpx.get", return_value=r):
        out = cr_reactions.poll_comment_reactions("tok", "o", "r", 1)
    assert out == []


def test_poll_and_annotate_first_poll_with_no_last_verdict_submits(monkeypatch, _patch_store):
    """First poll of a freshly-persisted record (no `last_verdict` key
    at all — NotRequired absent) must submit: None != verdict."""
    submitted = _patch_annotate(monkeypatch)
    rec = _record(comment_id=5)
    del rec["last_verdict"]  # NotRequired — absent on a fresh row
    with patch("httpx.get", return_value=_reactions_response(["+1"])):
        n = cr_reactions.poll_and_annotate(
            [rec], install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 1
    assert submitted[0]["verdict"] == "confirmed"


def test_poll_and_annotate_flip_confirmed_to_false_positive(monkeypatch, _patch_store):
    """The 👍→👎 flip direction (developer reconsiders, decides it WAS a
    real issue's inverse — a false positive after all). Mirror of the
    👎→👍 test so both flip directions exercise the resubmit branch."""
    submitted = _patch_annotate(monkeypatch)
    with patch("httpx.get", return_value=_reactions_response(["-1"])):
        n = cr_reactions.poll_and_annotate(
            [_record(comment_id=5, last_verdict="confirmed")],
            install_id=1, fetch_token=lambda: "tok",
        )
    assert n == 1
    assert submitted[0]["verdict"] == "false_positive"


def test_poll_comment_reactions_uses_reactions_endpoint(monkeypatch):
    """Confirm the GH reactions REST path + preview Accept header."""
    captured = {}

    def capture(url, *, params, headers, timeout):
        captured["url"] = url
        captured["headers"] = headers
        return _reactions_response(["+1"])

    with patch("httpx.get", side_effect=capture):
        out = cr_reactions.poll_comment_reactions("tok", "o", "r", 99)
    assert captured["url"] == (
        "https://api.github.com/repos/o/r/pulls/comments/99/reactions"
    )
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert out == [{"content": "+1"}]


def test_poll_comment_reactions_requests_max_page_size(monkeypatch):
    """per_page=100 so a 👎 past the default 30-per-page boundary on a
    heavily-reacted comment isn't silently dropped (would misclassify
    as confirmed and poison the calibration set)."""
    captured = {}

    def capture(url, *, params, headers, timeout):
        captured["params"] = params
        return _reactions_response(["+1"])

    with patch("httpx.get", side_effect=capture):
        cr_reactions.poll_comment_reactions("tok", "o", "r", 99)
    assert captured["params"]["per_page"] == 100


def test_classify_finds_thumbs_down_among_many_reactions():
    """A 👎 mixed into a large reaction list (e.g. 40 hearts + 1 👎)
    must still classify false_positive — the set-membership check
    doesn't depend on position, but lock it so a future refactor to
    'first N' slicing can't reintroduce the miss."""
    reactions = [{"content": "heart"}] * 40 + [{"content": "-1"}]
    assert cr_reactions._classify_reactions(reactions) == "false_positive"
